"""The disk test suite: subclass `DiskContract` (implementing `make_disk`) to prove a disk behaves
like the built-ins.

Needs only pytest and pytest-asyncio; the tests are `async def` methods, marked for asyncio so
they run in strict mode too::

    class TestMyDisk(DiskContract):
        def make_disk(self) -> Disk:
            return MyDisk("test", bucket=fresh_bucket())

`make_disk` is called once per test and must return a disk over empty, isolated storage. Every
`upload_link` call passes `size=` (the exact file size), so a disk that needs it (an S3 disk with
`presigned_post=False`) runs the suite too.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest

from bast.storage.base import Disk, FileChanged, FileInfo, StoredFile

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
            info = await disk.info("c.json")
            assert (info.disk, info.path, info.size) == (disk.name, "c.json", 2)
            assert info.content_type == "application/json"
            await disk.put("c.json", b"{}")
            assert (await disk.info("c.json")).content_type is None
        finally:
            await disk.close()

    async def test_info_of_a_missing_file_raises_file_not_found(self) -> None:
        disk = self.make_disk()
        try:
            with pytest.raises(FileNotFoundError):
                await disk.info("missing.txt")
            with pytest.raises(ValueError):
                await disk.info("../x")
        finally:
            await disk.close()

    async def test_content_type_must_be_a_valid_media_type(self) -> None:
        disk = self.make_disk()
        try:
            for bad in ("", "text", "text/", "/plain", "text/pl ain", "text/plain\r\nX: y", "text/plain\x00",
                        "text/plain; a=\x85b", "text/plain; a=\u2028b", "text/plain; a=\u00e9",
                        "image/png;,text/html", "video/mp4; x=1, text/html", "text/plain;a=b,text/html",
                        "text/html,image/png", 'text/plain; a="b"', 'text/plain; a="b,text/html"', "text/plain; a",
                        "text/plain; =b", "text/plain; a=", "text/plain; a=b c", "text/plain;", "text/plain; a=b;",
                        "text/plain; a=(b)", "text/plain; a/b=c", "text/plain; a=b@c"):
                with pytest.raises(ValueError):
                    await disk.put("bad.txt", b"x", content_type=bad)
                with pytest.raises(ValueError):
                    await disk.upload_link("bad.txt", content_type=bad, max_bytes=10, size=1)
            assert not await disk.exists("bad.txt")
            for good in ("text/plain; charset=utf-8", "text/plain;charset=utf-8", "multipart/mixed; boundary=a-b_c.d",
                         "application/vnd.api+json", "text/plain; a=b; c=d", "image/svg+xml"):
                await disk.put("ok.txt", b"x", content_type=good)
        finally:
            await disk.close()

    async def test_a_failed_streamed_put_keeps_the_old_content(self) -> None:
        disk = self.make_disk()

        async def failing() -> AsyncIterator[bytes]:
            yield b"partial data"
            raise RuntimeError("source broke")

        try:
            await disk.put("doc.txt", b"original", content_type="text/plain")
            with pytest.raises(RuntimeError, match="source broke"):
                await disk.put("doc.txt", failing(), content_type="application/json")
            assert await disk.read("doc.txt") == b"original"
            assert (await disk.info("doc.txt")).content_type == "text/plain"
            with pytest.raises(RuntimeError):
                await disk.put("new.txt", failing())
            assert not await disk.exists("new.txt")
        finally:
            await disk.close()

    async def test_content_types_coexist_for_paths_that_look_alike(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("a", b"1", content_type="text/plain")
            await disk.put("a.json/b", b"2", content_type="application/json")
            assert (await disk.info("a")).content_type == "text/plain"
            assert (await disk.info("a.json/b")).content_type == "application/json"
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
                    await disk.copy(bad, "target.txt")
                with pytest.raises(ValueError):
                    await disk.copy("source.txt", bad)
                with pytest.raises(ValueError):
                    await disk.download_link(bad)
                with pytest.raises(ValueError):
                    await disk.upload_link(bad, content_type="text/plain", max_bytes=10, size=1)
        finally:
            await disk.close()

    async def test_the_temp_suffix_is_reserved_on_every_disk(self) -> None:
        disk = self.make_disk()
        try:
            for reserved in ("a.bast-tmp", "dir/.0123abcd.bast-tmp"):
                with pytest.raises(ValueError, match="bast-tmp"):
                    await disk.put(reserved, b"x")
                with pytest.raises(ValueError, match="bast-tmp"):
                    await disk.download_link(reserved)
            await disk.put("a.bast-tmp.txt", b"x")  # only the suffix is reserved
        finally:
            await disk.close()

    async def test_stream_refuses_a_bad_path_when_iterated_not_when_called(self) -> None:
        disk = self.make_disk()
        try:
            stream = disk.stream("../escape.txt")  # an async generator: nothing runs yet
            with pytest.raises(ValueError):
                await stream.__anext__()
            missing = disk.stream("missing.txt")
            with pytest.raises(FileNotFoundError):
                await missing.__anext__()
        finally:
            await disk.close()

    async def test_upload_links_never_take_a_key_template(self) -> None:
        """`${filename}` would turn an S3 POST policy's exact key into a prefix: refused everywhere."""
        disk = self.make_disk()
        try:
            for template in ("${filename}", "a/${filename}", "a/$x", "a/{b}"):
                with pytest.raises(ValueError):
                    await disk.upload_link(template, content_type="text/plain", max_bytes=10, size=1)
                with pytest.raises(ValueError):
                    await disk.put(template, b"x")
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
                    "a.txt", expires_in=timedelta(days=7, seconds=1), content_type="text/plain", max_bytes=10, size=1
                )
            with pytest.raises(ValueError):
                await disk.upload_link("a.txt", expires_in=timedelta(0), content_type="text/plain", max_bytes=10, size=1)
            with pytest.raises(ValueError):
                await disk.upload_link("a.txt", content_type="text/plain", max_bytes=0, size=1)
        finally:
            await disk.close()

    async def test_upload_max_bytes_is_the_ceiling_of_every_upload_link(self) -> None:
        from bast.settings import get_settings

        ceiling = get_settings().upload_max_bytes
        disk = self.make_disk()
        try:
            await disk.upload_link("ceiling.txt", content_type="text/plain", max_bytes=ceiling, size=1)
            with pytest.raises(ValueError, match="UPLOAD_MAX_BYTES"):
                await disk.upload_link("ceiling.txt", content_type="text/plain", max_bytes=ceiling + 1, size=1)
            with pytest.raises(ValueError, match="UPLOAD_MAX_BYTES"):
                await disk.upload_link("ceiling.txt", content_type="text/plain", max_bytes=0, size=1)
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

    async def test_info_gives_a_version_that_stays_until_the_file_is_replaced(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("v.txt", b"first", content_type="text/plain")
            info = await disk.info("v.txt")
            assert isinstance(info, FileInfo)
            assert isinstance(info.version, str) and info.version
            assert (await disk.info("v.txt")).version == info.version
            await disk.put("v.txt", b"other", content_type="text/plain")  # the same size
            assert (await disk.info("v.txt")).version != info.version
        finally:
            await disk.close()

    async def test_copy_keeps_the_content_the_type_and_the_source(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("in/a.csv", b"id,name", content_type="text/csv")
            copied = await disk.copy("in/a.csv", "kept/b.csv")
            assert copied == StoredFile(disk=disk.name, path="kept/b.csv", size=7, content_type="text/csv")
            assert await disk.read("kept/b.csv") == b"id,name"
            info = await disk.info("kept/b.csv")
            assert (info.size, info.content_type) == (7, "text/csv")
            assert await disk.read("in/a.csv") == b"id,name"
        finally:
            await disk.close()

    async def test_copy_of_an_empty_file_and_of_one_without_a_type(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("empty", b"")
            assert await disk.copy("empty", "empty-2") == StoredFile(
                disk=disk.name, path="empty-2", size=0, content_type=None
            )
            assert await disk.read("empty-2") == b""
            assert (await disk.info("empty-2")).content_type is None
        finally:
            await disk.close()

    async def test_copy_of_a_large_file(self) -> None:
        disk = self.make_disk()
        block = bytes(range(256)) * 4096  # 1 MiB

        async def source() -> AsyncIterator[bytes]:
            for _ in range(20):
                yield block

        try:
            await disk.put("big.bin", source())
            checked = await disk.info("big.bin")
            assert (await disk.copy("big.bin", "big-2.bin", version=checked.version)).size == 20 * len(block)
            assert await disk.read("big-2.bin") == block * 20
        finally:
            await disk.close()

    async def test_copy_can_set_the_content_type(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("a", b"%PDF", content_type="application/octet-stream")
            assert (await disk.copy("a", "a.pdf", content_type="application/pdf")).content_type == "application/pdf"
            assert (await disk.info("a.pdf")).content_type == "application/pdf"
            assert (await disk.info("a")).content_type == "application/octet-stream"
            with pytest.raises(ValueError):
                await disk.copy("a", "b.pdf", content_type="text/html,image/png")
            assert not await disk.exists("b.pdf")
        finally:
            await disk.close()

    async def test_copy_replaces_a_file_at_the_target(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("new.txt", b"new")
            await disk.put("old.txt", b"old and longer", content_type="text/plain")
            await disk.copy("new.txt", "old.txt")
            assert await disk.read("old.txt") == b"new"
            assert (await disk.info("old.txt")).content_type is None
        finally:
            await disk.close()

    async def test_copy_of_a_missing_file_raises_and_keeps_the_target(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("kept.txt", b"kept")
            with pytest.raises(FileNotFoundError, match="missing.txt"):
                await disk.copy("missing.txt", "kept.txt")
            with pytest.raises(FileNotFoundError):
                await disk.copy("missing.txt", "kept.txt", version="anything")
            assert await disk.read("kept.txt") == b"kept"
        finally:
            await disk.close()

    async def test_copy_onto_itself_is_refused(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("a.txt", b"x")
            with pytest.raises(ValueError, match="same path"):
                await disk.copy("a.txt", "a.txt")
        finally:
            await disk.close()

    async def test_a_version_pins_read_stream_and_copy_to_one_file(self) -> None:
        disk = self.make_disk()
        try:
            await disk.put("in.txt", b"good", content_type="text/plain")
            await disk.put("kept.txt", b"kept")
            version = (await disk.info("in.txt")).version
            assert await disk.read("in.txt", version=version) == b"good"
            assert b"".join([chunk async for chunk in disk.stream("in.txt", version=version)]) == b"good"
            await disk.copy("in.txt", "first.txt", version=version)
            assert await disk.read("first.txt") == b"good"

            await disk.put("in.txt", b"evil", content_type="text/plain")  # the same size and type
            with pytest.raises(FileChanged, match="in.txt"):
                await disk.read("in.txt", version=version)
            with pytest.raises(FileChanged, match="in.txt"):
                async for _ in disk.stream("in.txt", version=version):
                    raise AssertionError("a changed file gave out bytes")
            with pytest.raises(FileChanged, match="in.txt"):
                await disk.copy("in.txt", "kept.txt", version=version)
            with pytest.raises(FileChanged):
                await disk.copy("in.txt", "new.txt", version="")  # an empty version pins nothing that exists
            assert await disk.read("kept.txt") == b"kept"
            assert not await disk.exists("new.txt")
        finally:
            await disk.close()
