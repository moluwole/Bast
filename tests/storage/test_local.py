import asyncio
import errno
import hashlib
import os
import stat
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import IO

import pytest

from bast.storage.base import Disk, FileChanged, FileInfo
from bast.storage.local import LocalDisk, OpenFile
from bast.storage.testing import DiskContract

KEY = b"k" * 32
BASE = "http://localhost:8000"


class TestLocalDisk(DiskContract):
    @pytest.fixture(autouse=True)
    def _root(self, tmp_path: Path) -> None:
        self.root = tmp_path / "disk"

    def make_disk(self) -> Disk:
        return LocalDisk("local", self.root, url=BASE, signing_key=KEY)


def _disk(tmp_path: Path) -> LocalDisk:
    return LocalDisk("local", tmp_path / "root", url=BASE, signing_key=KEY)


def _files_under(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def _sidecar(root: Path, path: str) -> Path:
    return root / "meta" / (hashlib.sha256(path.encode()).hexdigest() + ".json")


async def test_local_put_stores_the_file_under_files(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("a/b.txt", b"hi", content_type="text/plain")
    assert (tmp_path / "root" / "files" / "a" / "b.txt").read_bytes() == b"hi"
    assert _sidecar(tmp_path / "root", "a/b.txt").is_file()


async def test_local_atomic_write_leaves_no_partial_file_when_the_source_fails(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("doc.txt", b"original")

    async def failing() -> AsyncIterator[bytes]:
        yield b"partial data"
        raise RuntimeError("source broke")

    with pytest.raises(RuntimeError, match="source broke"):
        await disk.put("doc.txt", failing(), content_type="text/plain")

    assert await disk.read("doc.txt") == b"original"
    assert _files_under(tmp_path / "root") == ["files/doc.txt"]


async def test_local_atomic_write_leaves_nothing_when_a_new_file_fails(tmp_path: Path) -> None:
    disk = _disk(tmp_path)

    async def failing() -> AsyncIterator[bytes]:
        yield b"partial data"
        raise RuntimeError("source broke")

    with pytest.raises(RuntimeError):
        await disk.put("new/file.txt", failing(), content_type="text/plain")
    assert _files_under(tmp_path / "root") == []


async def test_local_reader_never_sees_a_partial_file_during_overwrite(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    old = b"o" * 1_000_000
    new = b"n" * 1_000_000
    await disk.put("f.bin", old)
    gate = asyncio.Event()

    async def slow() -> AsyncIterator[bytes]:
        yield new[:500_000]
        gate.set()
        await asyncio.sleep(0.05)
        yield new[500_000:]

    writer = asyncio.create_task(disk.put("f.bin", slow()))
    await gate.wait()
    assert await disk.read("f.bin") == old
    await writer
    assert await disk.read("f.bin") == new


async def test_local_symlink_escape_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    root = tmp_path / "root"
    (root / "files").mkdir(parents=True)
    os.symlink(outside, root / "files" / "link")
    os.symlink(outside / "secret.txt", root / "files" / "file-link")
    os.symlink(root / "meta", root / "files" / "meta-link")  # into the sidecar directory
    disk = LocalDisk("local", root, url=BASE, signing_key=KEY)

    for operation in (
        lambda: disk.read("link/secret.txt"),
        lambda: disk.read("file-link"),
        lambda: disk.exists("link/secret.txt"),
        lambda: disk.size("file-link"),
        lambda: disk.info("file-link"),
        lambda: disk.put("link/new.txt", b"x"),
        lambda: disk.put("file-link", b"overwrite"),
        lambda: disk.put("meta-link/forged.json", b"x"),
        lambda: disk.delete("link/secret.txt"),
        lambda: disk.delete("file-link"),
    ):
        with pytest.raises(ValueError):
            await operation()
    with pytest.raises(ValueError):
        async for _ in disk.stream("link/secret.txt"):
            pass

    assert (outside / "secret.txt").read_bytes() == b"secret"
    assert not (outside / "new.txt").exists()


async def test_local_symlink_inside_the_files_directory_is_allowed(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "files" / "real").mkdir(parents=True)
    os.symlink(root / "files" / "real", root / "files" / "alias")
    disk = LocalDisk("local", root, url=BASE, signing_key=KEY)
    await disk.put("alias/x.txt", b"ok")
    assert await disk.read("real/x.txt") == b"ok"


@pytest.mark.parametrize(
    "spelling",
    [
        ".BAST-META/doc.txt.json",
        ".Bast-Meta/doc.txt.json",
        ".baſt-meta/doc.txt.json",
        ".bast-meta/doc.txt.json",
        "meta/x",
        "meta/" + hashlib.sha256(b"doc.txt").hexdigest() + ".json",
        "../meta/x",
        "../meta/" + hashlib.sha256(b"doc.txt").hexdigest() + ".json",
    ],
)
async def test_local_no_spelling_reaches_a_sidecar(tmp_path: Path, spelling: str) -> None:
    root = tmp_path / "root"
    disk = _disk(tmp_path)
    await disk.put("doc.txt", b"body", content_type="text/plain")
    sidecar_before = _sidecar(root, "doc.txt").read_bytes()

    for attempt in (
        lambda: disk.read(spelling),
        lambda: disk.info(spelling),
        lambda: disk.put(spelling, b'{"content_type": "text/html"}', content_type="text/evil"),
        lambda: disk.delete(spelling),
    ):
        try:
            await attempt()
        except (ValueError, FileNotFoundError):
            pass

    assert _sidecar(root, "doc.txt").read_bytes() == sidecar_before
    assert (await disk.info("doc.txt")).content_type == "text/plain"
    assert await disk.read("doc.txt") == b"body"


async def test_local_temp_file_suffix_is_reserved(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    with pytest.raises(ValueError):
        await disk.put("dir/.x.bast-tmp", b"x")


async def test_local_a_252_byte_final_segment_stores_with_its_content_type(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    path = "dir/" + "x" * 252
    stored = await disk.put(path, b"data", content_type="text/plain")
    assert stored.content_type == "text/plain"
    assert (await disk.info(path)).content_type == "text/plain"
    await disk.delete(path)
    assert not await disk.exists(path)
    assert _files_under(tmp_path / "root") == []


async def test_local_look_alike_paths_with_content_types_coexist_in_either_order(tmp_path: Path) -> None:
    for first, second in ((("a", "a.json/b")), ("a.json/b", "a")):
        disk = LocalDisk("local", tmp_path / f"root-{first[0]}", url=BASE, signing_key=KEY)
        await disk.put(first, b"1", content_type="text/plain")
        await disk.put(second, b"2", content_type="application/json")
        assert (await disk.info(first)).content_type == "text/plain"
        assert (await disk.info(second)).content_type == "application/json"


async def test_local_delete_never_raises_for_missing_or_directory_paths(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.delete("missing")
    await disk.delete("a/b/c")
    await disk.put("folder/x", b"1")
    await disk.delete("folder")  # a directory is not a file: nothing to delete
    assert await disk.read("folder/x") == b"1"


async def test_local_overwrite_without_content_type_drops_the_old_one(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("t.txt", b"a", content_type="text/plain")
    stored = await disk.put("t.txt", b"b")
    assert stored.content_type is None
    assert not _sidecar(tmp_path / "root", "t.txt").exists()


async def test_local_delete_removes_the_sidecar(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("t.txt", b"a", content_type="text/plain")
    await disk.delete("t.txt")
    assert _files_under(tmp_path / "root") == []


async def test_local_stored_files_and_sidecars_follow_the_umask(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    previous = os.umask(0o027)
    try:
        await disk.put("m.txt", b"x", content_type="text/plain")
    finally:
        os.umask(previous)
    assert stat.S_IMODE((tmp_path / "root" / "files" / "m.txt").stat().st_mode) == 0o640
    assert stat.S_IMODE(_sidecar(tmp_path / "root", "m.txt").stat().st_mode) == 0o640


async def test_local_never_touches_the_process_umask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(mask: int) -> int:
        raise AssertionError("os.umask must not be called")

    monkeypatch.setattr(os, "umask", forbidden)
    disk = _disk(tmp_path)
    await disk.put("m.txt", b"x", content_type="text/plain")
    await disk.delete("m.txt")


async def test_local_a_file_vanishing_mid_read_names_only_the_storage_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = _disk(tmp_path)
    await disk.put("a", b"data")
    original = disk._existing  # pyright: ignore[reportPrivateUsage]

    def racing(cleaned: str) -> Path:
        target = original(cleaned)
        target.unlink()  # a concurrent delete between the check and the use
        return target

    monkeypatch.setattr(disk, "_existing", racing)
    root = str(tmp_path)

    for operation in (lambda: disk.read("a"), lambda: disk.size("a"), lambda: disk.info("a")):
        await disk.put("a", b"data")
        with pytest.raises(FileNotFoundError) as info:
            await operation()
        assert root not in str(info.value)
        assert root not in repr(info.value)
        assert info.value.__context__ is None

    await disk.put("a", b"data")
    with pytest.raises(FileNotFoundError) as info:
        async for _ in disk.stream("a"):
            pass
    assert root not in str(info.value)
    assert info.value.__context__ is None


async def test_local_os_errors_name_only_the_storage_path(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("afile", b"x")
    await disk.put("folder/inner", b"x")
    root = str(tmp_path)

    for operation in (
        lambda: disk.put("afile/child", b"x"),  # parent is a file
        lambda: disk.put("folder", b"x"),  # path is a directory
    ):
        with pytest.raises(OSError) as info:
            await operation()
        assert root not in str(info.value)
        assert root not in repr(info.value)
        assert info.value.__context__ is None
        assert info.value.__cause__ is None


def test_local_disk_repr_does_not_show_the_key(tmp_path: Path) -> None:
    assert "kkkk" not in repr(_disk(tmp_path))


async def test_local_the_same_bytes_put_again_are_a_new_version(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("a.txt", b"same")
    version = (await disk.info("a.txt")).version
    await disk.put("b.txt", b"same")  # holds the inode a deleted file could give back
    await disk.put("a.txt", b"same")
    assert (await disk.info("a.txt")).version != version
    with pytest.raises(FileChanged) as caught:
        await disk.copy("a.txt", "kept.txt", version=version)
    assert str(tmp_path) not in str(caught.value)


async def test_local_a_copy_that_fails_to_land_keeps_the_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    disk = _disk(tmp_path)
    await disk.put("in.txt", b"new", content_type="text/plain")
    await disk.put("kept.txt", b"kept")
    before = _files_under(tmp_path / "root")

    def refuse(*_: object) -> None:
        raise OSError(errno.ENOSPC, "full", str(tmp_path))

    monkeypatch.setattr(LocalDisk, "_commit", staticmethod(refuse))
    for target in ("kept.txt", "new.txt"):
        with pytest.raises(OSError) as caught:
            await disk.copy("in.txt", target)
        assert str(tmp_path) not in str(caught.value)
    assert await disk.read("kept.txt") == b"kept"
    assert _files_under(tmp_path / "root") == before


async def test_local_a_cancelled_copy_leaves_nothing_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    disk = _disk(tmp_path)
    await disk.put("in.bin", b"x" * (3 * 1024 * 1024))
    before = _files_under(tmp_path / "root")
    writing = asyncio.Event()
    real = OpenFile.chunks

    async def stalled(self: OpenFile) -> AsyncIterator[bytes]:
        async for chunk in real(self):
            yield chunk
            writing.set()
            await asyncio.sleep(60)

    monkeypatch.setattr(OpenFile, "chunks", stalled)
    task = asyncio.create_task(disk.copy("in.bin", "out.bin"))
    await asyncio.wait_for(writing.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _files_under(tmp_path / "root") == before


async def test_local_a_put_during_a_copy_does_not_mix_two_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    disk = _disk(tmp_path)
    size = 3 * 1024 * 1024
    await disk.put("in.bin", b"a" * size)
    version = (await disk.info("in.bin")).version
    real = OpenFile.chunks

    async def replaced(self: OpenFile) -> AsyncIterator[bytes]:
        async for chunk in real(self):
            yield chunk
            await disk.put("in.bin", b"b" * size)

    monkeypatch.setattr(OpenFile, "chunks", replaced)
    await disk.copy("in.bin", "out.bin", version=version)
    assert await disk.read("out.bin") == b"a" * size


async def test_local_a_copy_onto_a_folder_is_an_oserror_and_leaves_no_temp_file(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("in.txt", b"x")
    await disk.put("folder/inner.txt", b"y")
    before = _files_under(tmp_path / "root")
    with pytest.raises(OSError):
        await disk.copy("in.txt", "folder")
    assert _files_under(tmp_path / "root") == before


async def _checked(disk: LocalDisk, tmp_path: Path) -> tuple[str, Path]:
    """`in.pdf` stored and checked: its version, and where it is."""
    await disk.put("in.pdf", b"checked", content_type="application/pdf")
    return (await disk.info("in.pdf")).version, tmp_path / "root" / "files" / "in.pdf"


async def test_local_a_new_type_for_the_same_bytes_is_a_new_version(tmp_path: Path) -> None:
    """What `info()` sees between a put's two renames: the new bytes with the old type."""
    disk = _disk(tmp_path)
    version, _ = await _checked(disk, tmp_path)
    _sidecar(tmp_path / "root", "in.pdf").write_text('{"content_type": "text/html"}')
    with pytest.raises(FileChanged):
        await disk.copy("in.pdf", "kept.pdf", version=version)


@pytest.mark.parametrize("pinned", [True, False])
async def test_local_a_copy_never_takes_the_type_of_a_file_put_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: bool
) -> None:
    disk = _disk(tmp_path)
    version, _ = await _checked(disk, tmp_path)
    await disk.put("page", b"replace", content_type="text/html")
    real = LocalDisk._read_content_type
    swaps = 0

    def swapped(meta: Path) -> str | None:  # the file is replaced after it was opened, before its type is read
        nonlocal swaps
        swaps += 1
        if swaps == 1:
            root = tmp_path / "root"
            os.replace(root / "files" / "page", root / "files" / "in.pdf")
            os.replace(_sidecar(root, "page"), _sidecar(root, "in.pdf"))
        return real(meta)

    monkeypatch.setattr(LocalDisk, "_read_content_type", staticmethod(swapped))
    if pinned:
        with pytest.raises(FileChanged):
            await disk.copy("in.pdf", "kept.pdf", version=version)
        assert not await disk.exists("kept.pdf")
    else:
        await disk.copy("in.pdf", "kept.pdf")
        assert (await disk.read("kept.pdf"), (await disk.info("kept.pdf")).content_type) == (b"replace", "text/html")


@pytest.mark.parametrize("call", ["read", "stream", "copy"])
async def test_local_the_version_is_checked_on_the_bytes_given_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    disk = _disk(tmp_path)
    version, path = await _checked(disk, tmp_path)
    (tmp_path / "evil").write_bytes(b"swapped")
    real = LocalDisk._open

    def swapped(self: LocalDisk, cleaned: str, version: str | None) -> tuple[IO[bytes], FileInfo]:
        opened = real(self, cleaned, version)
        if (tmp_path / "evil").exists():
            os.replace(tmp_path / "evil", path)  # right after the check
        return opened

    monkeypatch.setattr(LocalDisk, "_open", swapped)
    if call == "read":
        got = await disk.read("in.pdf", version=version)
    elif call == "stream":
        got = b"".join([chunk async for chunk in disk.stream("in.pdf", version=version)])
    else:
        await disk.copy("in.pdf", "kept.pdf", version=version)
        got = (tmp_path / "root" / "files" / "kept.pdf").read_bytes()
    assert got == b"checked"


@pytest.mark.parametrize("part", ["inode", "size", "time"])
async def test_local_each_part_of_a_version_counts(tmp_path: Path, part: str) -> None:
    disk = _disk(tmp_path)
    version, path = await _checked(disk, tmp_path)
    before = path.stat()
    if part == "inode":
        (tmp_path / "other").write_bytes(b"checked")
        os.replace(tmp_path / "other", path)
    elif part == "size":
        with path.open("ab") as handle:
            handle.write(b"+")
    changed = before.st_mtime_ns + (1_000_000_000 if part == "time" else 0)
    os.utime(path, ns=(before.st_atime_ns, changed))
    assert (await disk.info("in.pdf")).version != version


async def test_local_a_refused_or_failed_copy_closes_the_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    disk = _disk(tmp_path)
    await _checked(disk, tmp_path)
    opened: list[IO[bytes]] = []
    real = LocalDisk._open_read

    def recorded(target: Path) -> IO[bytes]:
        opened.append(real(target))
        return opened[-1]

    monkeypatch.setattr(LocalDisk, "_open_read", staticmethod(recorded))
    with pytest.raises(FileChanged):
        await disk.read("in.pdf", version="old")
    with pytest.raises(FileChanged):
        await disk.copy("in.pdf", "b.pdf", version="old")

    def refuse(*_: object) -> None:
        raise OSError(errno.EACCES, "no")

    monkeypatch.setattr(LocalDisk, "_open_temp", staticmethod(refuse))
    with pytest.raises(OSError):
        await disk.copy("in.pdf", "b.pdf")
    assert len(opened) == 3 and all(handle.closed for handle in opened)


async def test_local_cancelling_a_slow_read_does_not_block_the_loop(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("warm", b"x")
    pipe = tmp_path / "root" / "files" / "slow"
    os.mkfifo(pipe)

    def slow(self: LocalDisk, cleaned: str) -> Path:
        return pipe

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(LocalDisk, "_existing", slow)
        task = asyncio.create_task(disk.read("slow"))
        writer = await asyncio.to_thread(pipe.open, "wb")
        release = asyncio.get_running_loop().run_in_executor(None, lambda: (time.sleep(1), writer.close()))
        await asyncio.sleep(0.1)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < 0.7
        await release


async def test_local_a_copy_onto_another_name_of_the_same_file_is_refused(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    _, path = await _checked(disk, tmp_path)
    os.link(path, path.with_name("other.pdf"))
    names = ["other.pdf"]
    if path.with_name("IN.pdf").exists():  # a case-insensitive filesystem
        names.append("IN.pdf")
    for name in names:
        with pytest.raises(ValueError, match="same file"):
            await disk.copy("in.pdf", name)
    assert await disk.read("in.pdf") == b"checked"


async def test_local_a_file_written_in_place_can_still_be_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Something outside Bast appends to it: the same file, so there is nothing to open again."""
    disk = _disk(tmp_path)
    _, path = await _checked(disk, tmp_path)
    real = LocalDisk._read_content_type
    looks = 0

    def appended(meta: Path) -> str | None:
        nonlocal looks
        looks += 1
        if looks < 50:
            with path.open("ab") as handle:
                handle.write(b"+")
        return real(meta)

    monkeypatch.setattr(LocalDisk, "_read_content_type", staticmethod(appended))
    assert (await disk.info("in.pdf")).size == len(b"checked")
    assert looks == 1


async def test_local_a_file_replaced_at_every_look_is_file_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = _disk(tmp_path)
    _, path = await _checked(disk, tmp_path)
    opened: list[IO[bytes]] = []
    real_open, real_type = LocalDisk._open_read, LocalDisk._read_content_type

    def recorded(target: Path) -> IO[bytes]:
        opened.append(real_open(target))
        return opened[-1]

    def replaced(meta: Path) -> str | None:
        if len(opened) < 200:  # so that a disk without a limit fails instead of hanging
            (tmp_path / "next").write_bytes(b"next")
            os.replace(tmp_path / "next", path)
        return real_type(meta)

    monkeypatch.setattr(LocalDisk, "_open_read", staticmethod(recorded))
    monkeypatch.setattr(LocalDisk, "_read_content_type", staticmethod(replaced))
    with pytest.raises(FileChanged) as caught:
        await disk.info("in.pdf")
    assert caught.value.filename == "in.pdf"
    assert len(opened) < 200 and all(handle.closed for handle in opened)
