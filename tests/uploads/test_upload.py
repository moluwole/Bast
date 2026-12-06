"""The `Upload` object a handler receives: reading, streaming and saving, from a spool or a disk."""

import inspect
from collections.abc import Iterator
from pathlib import Path
from tempfile import SpooledTemporaryFile

import pytest
from pydantic import SecretStr

from bast import hooks
from bast._context import context, system
from bast.errors import InvalidInput
from bast.settings import Settings, configure_settings
from bast.storage import Upload as StorageUpload
from bast.storage.disks import Disks, build_disks
from bast.storage.links import storage_key
from bast.uploads import Upload
from bast.uploads.upload import SpooledPart

ACTOR = system("test")
CHANGED = "The upload changed after it was checked"


@pytest.fixture
def disks(tmp_path: Path) -> Iterator[Disks]:
    settings = Settings(storage_root=str(tmp_path / "store"), app_url="http://testserver", app_key=SecretStr("a" * 32))
    configure_settings(settings)
    built = build_disks(settings, None, key=storage_key())
    hooks.install(hooks.Hooks(features=frozenset({"organizations", "storage"}), storage=built))
    yield built


_spools: list[SpooledTemporaryFile[bytes]] = []


@pytest.fixture(autouse=True)
def close_spools() -> Iterator[None]:
    yield
    while _spools:
        _spools.pop().close()


def spooled(data: bytes, *, filename: str | None = "a.csv", max_size: int = 1024) -> SpooledPart:
    spool: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(max_size=max_size)
    spool.write(data)
    spool.seek(0)
    _spools.append(spool)
    return SpooledPart(filename=filename, content_type="text/csv", size=len(data), file=spool)


async def collect(upload: Upload, chunk_size: int = 65536) -> bytes:
    return b"".join([chunk async for chunk in upload.stream(chunk_size)])


def test_storage_reexports_upload() -> None:
    assert StorageUpload is Upload


@pytest.mark.parametrize("max_size", [1024, 2])  # in memory, and rolled over to a temp file
async def test_spool_read_stream_save(disks: Disks, max_size: int) -> None:
    data = b"a,b\n1,2\n"
    upload = Upload._from_spool(spooled(data, max_size=max_size))  # pyright: ignore[reportPrivateUsage]
    assert (upload.filename, upload.content_type, upload.size) == ("a.csv", "text/csv", len(data))
    assert upload.stored is None
    assert await upload.read() == data
    assert await collect(upload, 3) == data
    assert [len(chunk) async for chunk in upload.stream(3)] == [3, 3, 2]
    assert await upload.read() == data  # repeatable
    async with context(actor=ACTOR, org=1):
        stored = await upload.save("imports/a.csv")
    assert (stored.disk, stored.path, stored.size, stored.content_type) == ("local", "imports/a.csv", len(data), "text/csv")
    assert await disks.get().read("org-1/imports/a.csv") == data  # in the context's organization view
    assert upload.stored == ("local", "org-1/imports/a.csv")
    assert await upload.read() == data


async def test_spool_save_to_a_named_disk_uses_the_context_view(disks: Disks) -> None:
    upload = Upload._from_spool(spooled(b"xyz"))  # pyright: ignore[reportPrivateUsage]
    async with context(actor=ACTOR, org=2):
        await upload.save("b.csv", disk="local")
    assert await disks.get().read("org-2/b.csv") == b"xyz"
    assert upload.stored == ("local", "org-2/b.csv")


async def test_disk_upload_reads(disks: Disks) -> None:
    raw = disks.get()
    await raw.put("org-1/uploads/a.csv", b"hello", content_type="text/csv")
    upload = Upload._from_disk(  # pyright: ignore[reportPrivateUsage]
        raw, "org-1/uploads/a.csv", view=raw.for_organization(1), content_type="text/csv", size=5
    )
    assert (upload.filename, upload.content_type, upload.size) == (None, "text/csv", 5)
    assert upload.stored == ("local", "org-1/uploads/a.csv")
    assert await upload.read() == b"hello"
    assert await collect(upload, 2) == b"hello"
    async with context(actor=ACTOR, org=1):
        stored = await upload.save("kept/a.csv")
    assert (stored.path, stored.size) == ("kept/a.csv", 5)
    assert await raw.read("org-1/kept/a.csv") == b"hello"
    assert await raw.read("org-1/uploads/a.csv") == b"hello"  # the original stays
    assert upload.stored == ("local", "org-1/kept/a.csv")
    await raw.delete("org-1/uploads/a.csv")  # the app may delete the original after saving
    assert await upload.read() == b"hello"


async def test_disk_upload_save_stays_in_its_organization(disks: Disks) -> None:
    # A referenced upload is copied within the view it was resolved in, whatever the current context.
    raw = disks.get()
    await raw.put("org-1/uploads/a.csv", b"hello", content_type="text/csv")
    upload = Upload._from_disk(  # pyright: ignore[reportPrivateUsage]
        raw, "org-1/uploads/a.csv", view=raw.for_organization(1), content_type="text/csv", size=5
    )
    await upload.save("kept.csv")
    assert await raw.read("org-1/kept.csv") == b"hello"


async def test_overwritten_bigger_raises(disks: Disks) -> None:
    raw = disks.get()
    await raw.put("org-1/a.csv", b"12345", content_type="text/csv")
    upload = Upload._from_disk(  # pyright: ignore[reportPrivateUsage]
        raw, "org-1/a.csv", view=raw.for_organization(1), content_type="text/csv", size=5
    )
    await raw.put("org-1/a.csv", b"1234567890", content_type="text/csv")
    with pytest.raises(InvalidInput) as caught:
        await upload.read()
    assert caught.value.message == CHANGED
    with pytest.raises(InvalidInput) as caught:
        await collect(upload, 3)
    assert caught.value.message == CHANGED
    with pytest.raises(InvalidInput):
        await upload.save("copy.csv")
    assert not await raw.exists("org-1/copy.csv")  # a failed put leaves nothing


async def test_overwritten_same_size_or_smaller_reads(disks: Disks) -> None:
    raw = disks.get()
    await raw.put("org-1/a.csv", b"12345", content_type="text/csv")
    upload = Upload._from_disk(  # pyright: ignore[reportPrivateUsage]
        raw, "org-1/a.csv", view=raw.for_organization(1), content_type="text/csv", size=5
    )
    await raw.put("org-1/a.csv", b"abc", content_type="text/csv")
    assert await upload.read() == b"abc"


@pytest.mark.parametrize("filename", ["../../x", "a\\b", "n" * 300])
async def test_filename_never_used_as_path(disks: Disks, tmp_path: Path, filename: str) -> None:
    assert inspect.signature(Upload.save).parameters["path"].default is inspect.Parameter.empty
    upload = Upload._from_spool(spooled(b"data", filename=filename))  # pyright: ignore[reportPrivateUsage]
    assert upload.filename == filename  # kept verbatim
    with pytest.raises(TypeError):
        await upload.save()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]
    async with context(actor=ACTOR, org=1):
        await upload.save("safe.csv")
    assert upload.filename == filename
    store = tmp_path / "store"
    files = store / "files"  # where LocalDisk keeps file bodies
    assert sorted(p.relative_to(files).as_posix() for p in files.rglob("*") if p.is_file()) == ["org-1/safe.csv"]
    # Nothing anywhere else: every file under tmp_path is the disk's own (bodies and their metadata).
    outside = [p for p in tmp_path.rglob("*") if p.is_file() and not p.is_relative_to(store)]
    assert outside == []
    assert {p.relative_to(store).parts[0] for p in store.rglob("*") if p.is_file()} <= {"files", "meta"}
    assert not (tmp_path.parent / "x").exists()


async def test_spool_reads_from_the_stored_copy_after_save(disks: Disks) -> None:
    part = spooled(b"hello")
    upload = Upload._from_spool(part)  # pyright: ignore[reportPrivateUsage]
    async with context(actor=ACTOR, org=1):
        await upload.save("kept.csv")
    part.file.close()  # the door closes the spool when the request ends
    assert await upload.read() == b"hello"
    assert await collect(upload, 2) == b"hello"
    assert upload.stored == ("local", "org-1/kept.csv")


async def test_audit_form_has_no_bytes_or_token(disks: Disks) -> None:
    secret = b"TOPSECRETBYTES"
    part = spooled(secret, filename="r.csv")
    upload = Upload._from_spool(part)  # pyright: ignore[reportPrivateUsage]
    form = upload.audit_form()
    assert form == {"upload": {"filename": "r.csv", "size": len(secret), "content_type": "text/csv"}}
    raw = disks.get()
    await raw.put("org-1/u/r.csv", secret, content_type="text/csv")
    on_disk = Upload._from_disk(  # pyright: ignore[reportPrivateUsage]
        raw, "org-1/u/r.csv", view=raw.for_organization(1), content_type="text/csv", size=len(secret)
    )
    assert on_disk.audit_form() == {
        "upload": {"disk": "local", "path": "org-1/u/r.csv", "filename": None, "size": len(secret), "content_type": "text/csv"}
    }
    for shown in (repr(upload), repr(form), repr(on_disk), repr(on_disk.audit_form())):
        assert "TOPSECRET" not in shown
        assert "SpooledTemporaryFile" not in shown and "tmp" not in shown.lower()
    assert repr(upload) == "Upload(filename='r.csv', content_type='text/csv', size=14)"
