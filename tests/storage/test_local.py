import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bast.storage.disk import Disk
from bast.storage.local import LocalDisk
from bast.storage.testing import DiskContract

KEY = b"k" * 32
BASE = "http://localhost:8000"


class TestLocalDisk(DiskContract):
    @pytest.fixture(autouse=True)
    def _root(self, tmp_path: Path) -> None:
        self.root = tmp_path / "disk"

    def make_disk(self) -> Disk:
        return LocalDisk("local", self.root, base_url=BASE, key=KEY)


def _disk(tmp_path: Path) -> LocalDisk:
    return LocalDisk("local", tmp_path / "root", base_url=BASE, key=KEY)


def _files_under(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


async def test_local_put_stores_the_file_under_the_root(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("a/b.txt", b"hi")
    assert (tmp_path / "root" / "a" / "b.txt").read_bytes() == b"hi"


async def test_local_atomic_write_leaves_no_partial_file_when_the_source_fails(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("doc.txt", b"original")

    async def failing() -> AsyncIterator[bytes]:
        yield b"partial data"
        raise RuntimeError("source broke")

    with pytest.raises(RuntimeError, match="source broke"):
        await disk.put("doc.txt", failing(), content_type="text/plain")

    assert await disk.read("doc.txt") == b"original"
    # no temp files and no new sidecar for the failed write
    names = _files_under(tmp_path / "root")
    assert names == ["doc.txt"]


async def test_local_atomic_write_leaves_nothing_when_a_new_file_fails(tmp_path: Path) -> None:
    disk = _disk(tmp_path)

    async def failing() -> AsyncIterator[bytes]:
        yield b"partial data"
        raise RuntimeError("source broke")

    with pytest.raises(RuntimeError):
        await disk.put("new/file.txt", failing())
    assert not await disk.exists("new/file.txt")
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
    assert await disk.read("f.bin") == old  # mid-write: still the old, complete content
    await writer
    assert await disk.read("f.bin") == new


async def test_local_symlink_escape_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    root = tmp_path / "root"
    root.mkdir()
    os.symlink(outside, root / "link")  # directory symlink out of the root
    os.symlink(outside / "secret.txt", root / "file-link")  # file symlink out of the root
    disk = LocalDisk("local", root, base_url=BASE, key=KEY)

    for operation in (
        lambda: disk.read("link/secret.txt"),
        lambda: disk.read("file-link"),
        lambda: disk.exists("link/secret.txt"),
        lambda: disk.size("file-link"),
        lambda: disk.put("link/new.txt", b"x"),
        lambda: disk.put("file-link", b"overwrite"),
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


async def test_local_symlink_inside_the_root_is_allowed(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "real").mkdir(parents=True)
    os.symlink(root / "real", root / "alias")
    disk = LocalDisk("local", root, base_url=BASE, key=KEY)
    await disk.put("alias/x.txt", b"ok")
    assert await disk.read("real/x.txt") == b"ok"


async def test_local_sidecar_cannot_be_read_as_a_stored_file(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("doc.txt", b"body", content_type="text/plain")
    for reserved in (".bast-meta/doc.txt.json", ".bast-meta", ".bast-meta/anything"):
        with pytest.raises(ValueError):
            await disk.read(reserved)
        with pytest.raises(ValueError):
            await disk.put(reserved, b"forged")
        with pytest.raises(ValueError):
            await disk.delete(reserved)
        with pytest.raises(ValueError):
            await disk.exists(reserved)


async def test_local_temp_file_suffix_is_reserved(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    with pytest.raises(ValueError):
        await disk.put("dir/.x.bast-tmp", b"x")


async def test_local_sidecar_never_collides_with_a_user_path(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("a", b"1", content_type="text/plain")
    await disk.put("a.json", b"2", content_type="application/json")
    await disk.put("a.bast-meta", b"3")
    assert await disk.read("a") == b"1"
    assert await disk.read("a.json") == b"2"
    assert await disk.read("a.bast-meta") == b"3"


async def test_local_overwrite_without_content_type_drops_the_old_one(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("t.txt", b"a", content_type="text/plain")
    stored = await disk.put("t.txt", b"b")
    assert stored.content_type is None
    assert not (tmp_path / "root" / ".bast-meta" / "t.txt.json").exists()


async def test_local_delete_removes_the_sidecar(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    await disk.put("t.txt", b"a", content_type="text/plain")
    await disk.delete("t.txt")
    assert _files_under(tmp_path / "root") == []


async def test_local_links_are_not_available_until_signed_links_exist(tmp_path: Path) -> None:
    disk = _disk(tmp_path)
    with pytest.raises(NotImplementedError):
        await disk.download_link("a.txt")
    with pytest.raises(NotImplementedError):
        await disk.upload_link("a.txt", content_type="text/plain", max_bytes=10)


def test_local_disk_repr_does_not_show_the_key(tmp_path: Path) -> None:
    assert "kkkk" not in repr(_disk(tmp_path))
