"""The disk test suite: subclass `DiskContract` (implementing `make_disk`) to prove a disk behaves
like the built-ins.

Needs only pytest and pytest-asyncio; the tests are `async def` methods, marked for asyncio so
they run in strict mode too::

    class TestMyDisk(DiskContract):
        def make_disk(self) -> Disk:
            return MyDisk("test", bucket=fresh_bucket())

`make_disk` is called once per test and must return a disk over empty, isolated storage.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest

from bast.storage.disk import Disk, StoredFile

_TRAVERSAL_PATHS = (
    "../escape.txt",
    "a/../../escape.txt",
    "/etc/passwd",
    "a\\b.txt",
    "a\x00b.txt",
    "a//b.txt",
    "./a.txt",
    "%2e%2e/escape.txt",
    "a%2fb.txt",
    "",
)


async def _chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part
        await asyncio.sleep(0)


class DiskContract:
    """Base class of the suite. Implement `make_disk`; the inherited tests do the rest."""

    pytestmark = pytest.mark.asyncio

    def make_disk(self) -> Disk:
        """A disk over empty, isolated storage."""
        raise NotImplementedError

    async def test_put_then_read_round_trips(self) -> None:
        disk = self.make_disk()
        try:
            stored = await disk.put("docs/hello.txt", b"hello")
            assert stored == StoredFile(disk=disk.name, path="docs/hello.txt", size=5, content_type=None)
            assert await disk.read("docs/hello.txt") == b"hello"
        finally:
            await disk.close()

    async def test_binary_content_is_kept_exactly(self) -> None:
        disk = self.make_disk()
        data = bytes(range(256)) * 10
        try:
            await disk.put("bin/all-bytes", data)
            assert await disk.read("bin/all-bytes") == data
        finally:
            await disk.close()

    async def test_empty_file(self) -> None:
        disk = self.make_disk()
        try:
            stored = await disk.put("empty", b"")
            assert stored.size == 0
            assert await disk.read("empty") == b""
            assert await disk.size("empty") == 0
            assert await disk.exists("empty")
            assert b"".join([chunk async for chunk in disk.stream("empty")]) == b""
        finally:
            await disk.close()

    async def test_put_accepts_an_async_iterable(self) -> None:
        disk = self.make_disk()
        try:
            stored = await disk.put("parts.txt", _chunks(b"one ", b"", b"two ", b"three"))
            assert stored.size == len(b"one two three")
            assert await disk.read("parts.txt") == b"one two three"
        finally:
            await disk.close()

    async def test_large_streamed_put_and_stream(self) -> None:
        disk = self.make_disk()
        block = bytes(range(256)) * 256  # 64 KiB
        blocks = 80  # 5 MiB
        expected_size = len(block) * blocks

        async def source() -> AsyncIterator[bytes]:
            for _ in range(blocks):
                yield block

        try:
            stored = await disk.put("big.bin", source())
            assert stored.size == expected_size
            assert await disk.size("big.bin") == expected_size
            received = 0
            chunk_count = 0
            async for chunk in disk.stream("big.bin", chunk_size=100_000):
                assert 0 < len(chunk) <= 100_000
                received += len(chunk)
                chunk_count += 1
            assert received == expected_size
            assert chunk_count > 1
            assert await disk.read("big.bin") == block * blocks
        finally:
            await disk.close()

    async def test_stream_yields_the_content_in_order(self) -> None:
        disk = self.make_disk()
        data = bytes(range(256)) * 40
        try:
            await disk.put("s.bin", data)
            assert b"".join([chunk async for chunk in disk.stream("s.bin", chunk_size=1000)]) == data
        finally:
            await disk.close()

    async def test_overwrite_replaces_the_content(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("o.txt", b"first version, longer")
            stored = await disk.put("o.txt", b"second")
            assert stored.size == 6
            assert await disk.read("o.txt") == b"second"
            assert await disk.size("o.txt") == 6
        finally:
            await disk.close()

    async def test_content_type_is_kept(self) -> None:
        disk = self.make_disk()
        try:
            stored = await disk.put("c.json", b"{}", content_type="application/json")
            assert stored.content_type == "application/json"
            assert await disk.read("c.json") == b"{}"
        finally:
            await disk.close()

    async def test_exists_size_and_delete(self) -> None:
        disk = self.make_disk()
        try:
            assert not await disk.exists("e.txt")
            await disk.put("e.txt", b"12345")
            assert await disk.exists("e.txt")
            assert await disk.size("e.txt") == 5
            await disk.delete("e.txt")
            assert not await disk.exists("e.txt")
        finally:
            await disk.close()

    async def test_delete_of_a_missing_file_is_not_an_error(self) -> None:
        disk = self.make_disk()
        try:
            await disk.delete("never/existed.txt")
            await disk.put("twice.txt", b"x")
            await disk.delete("twice.txt")
            await disk.delete("twice.txt")
        finally:
            await disk.close()

    async def test_missing_file_raises_file_not_found(self) -> None:
        disk = self.make_disk()
        try:
            with pytest.raises(FileNotFoundError):
                await disk.read("missing.txt")
            with pytest.raises(FileNotFoundError):
                await disk.size("missing.txt")
            with pytest.raises(FileNotFoundError):
                async for _ in disk.stream("missing.txt"):
                    pass
        finally:
            await disk.close()

    async def test_a_path_that_is_a_prefix_of_files_is_not_a_file(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("folder/inner.txt", b"x")
            assert not await disk.exists("folder")
            with pytest.raises(FileNotFoundError):
                await disk.read("folder")
        finally:
            await disk.close()

    async def test_every_operation_refuses_traversal_paths(self) -> None:
        disk = self.make_disk()
        try:
            for bad in _TRAVERSAL_PATHS:
                with pytest.raises(ValueError):
                    await disk.put(bad, b"x")
                with pytest.raises(ValueError):
                    await disk.read(bad)
                with pytest.raises(ValueError):
                    async for _ in disk.stream(bad):
                        pass
                with pytest.raises(ValueError):
                    await disk.exists(bad)
                with pytest.raises(ValueError):
                    await disk.size(bad)
                with pytest.raises(ValueError):
                    await disk.delete(bad)
                with pytest.raises(ValueError):
                    await disk.download_link(bad)
                with pytest.raises(ValueError):
                    await disk.upload_link(bad, content_type="text/plain", max_bytes=10)
        finally:
            await disk.close()

    async def test_a_refused_path_writes_nothing(self) -> None:
        disk = self.make_disk()
        try:
            with pytest.raises(ValueError):
                await disk.put("../escape.txt", b"x")
            assert not await disk.exists("escape.txt")
        finally:
            await disk.close()

    async def test_download_link_lifetime_is_bounded(self) -> None:
        disk = self.make_disk()
        try:
            with pytest.raises(ValueError):
                await disk.download_link("a.txt", expires_in=timedelta(days=7, seconds=1))
            with pytest.raises(ValueError):
                await disk.download_link("a.txt", expires_in=timedelta(days=30))
            with pytest.raises(ValueError):
                await disk.download_link("a.txt", expires_in=timedelta(0))
            with pytest.raises(ValueError):
                await disk.download_link("a.txt", expires_in=timedelta(seconds=-1))
        finally:
            await disk.close()

    async def test_upload_link_lifetime_and_limit_are_bounded(self) -> None:
        disk = self.make_disk()
        try:
            with pytest.raises(ValueError):
                await disk.upload_link(
                    "a.txt", expires_in=timedelta(days=7, seconds=1), content_type="text/plain", max_bytes=10
                )
            with pytest.raises(ValueError):
                await disk.upload_link("a.txt", expires_in=timedelta(0), content_type="text/plain", max_bytes=10)
            with pytest.raises(ValueError):
                await disk.upload_link("a.txt", content_type="text/plain", max_bytes=0)
        finally:
            await disk.close()

    async def test_concurrent_puts_to_different_paths(self) -> None:
        disk = self.make_disk()
        try:
            await asyncio.gather(*(disk.put(f"many/{i}.txt", f"body {i}".encode()) for i in range(10)))
            for i in range(10):
                assert await disk.read(f"many/{i}.txt") == f"body {i}".encode()
        finally:
            await disk.close()

    async def test_close_is_idempotent(self) -> None:
        disk = self.make_disk()
        await disk.close()
        await disk.close()
