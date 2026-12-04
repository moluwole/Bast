"""The local disk: files in a directory, for development and tests.

Layout under `root`: a file at storage path `a/b.txt` is `root/files/a/b.txt`; its content type,
when given, is the sidecar `root/meta/<sha256 hex of the storage path>.json`. Every user path is
joined under `files/`, so no spelling of a path (any case, any Unicode look-alike, `meta/x`, `..`)
can reach `meta/`, and a long final segment never overflows the file-name limit in the sidecar. The
suffix `.bast-tmp` (in-flight writes) is the only reserved name, refused at the end of any path.
Every path is also checked, after resolving symlinks, to stay inside `files/`.

Guarantees and limits:
- Writes are atomic for concurrent readers: data goes to a temp file in the destination directory
  and `os.replace` moves it into place, so a reader sees the old file or the new one, and a failed
  put leaves nothing behind. They are not crash-durable (no fsync): after a power loss a put that
  returned may be lost.
- A put renames the content first and the sidecar second. Process death between the two renames
  leaves the new content with the previous content type (or none) until the next put to the path.
  Cancelling a put (task cancellation) while a blocking step runs in its thread (`_open_temp`,
  `_write_meta_temp`, or the final `_commit` rename) cannot stop that step: it finishes, and the
  put's cleanup then removes the temp files it knows about. A temp file created by a step the
  cancelled put never learned of (`_open_temp`, `_write_meta_temp`) stays behind as an unreferenced
  `.<random>.bast-tmp` file, and a cancel inside `_commit` can leave the new content with the
  previous sidecar. These leftovers are harmless; a later put to the path repairs the sidecar.
- Aliases share files but not sidecars: on a case-insensitive filesystem `DOC.txt` and `doc.txt`,
  and an in-root symlink and its target, are one file, but each spelling has its own sidecar, so
  use one spelling per file.
- Stored files and sidecars are created `0o666` and the kernel applies the process umask; the
  umask is never read or changed by this module.
- The containment check and the use are two steps: a process that can write inside `root` can race
  them, so `root` must not be writable by anything you do not trust.
- OS errors raised here name only the storage path, never the server's absolute path.
"""

import asyncio
import contextlib
import errno
import hashlib
import json
import os
import secrets
from collections.abc import AsyncIterable, AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from typing import IO

from bast.storage.disk import (
    DEFAULT_LINK_LIFETIME,
    StoredFile,
    UploadLink,
    check_content_type,
    check_link_lifetime,
)
from bast.storage.paths import clean_path

FILES_DIR = "files"
META_DIR = "meta"
TEMP_SUFFIX = ".bast-tmp"


def _create_temp(directory: Path) -> tuple[int, Path]:
    """A new empty temp file in `directory`, created `0o666` so the kernel applies the umask."""
    while True:
        temp = directory / f".{secrets.token_hex(8)}{TEMP_SUFFIX}"
        try:
            return os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666), temp
        except FileExistsError:
            continue


class LocalDisk:
    def __init__(self, name: str, root: Path, *, base_url: str, key: bytes) -> None:
        self.name = name
        self._root = Path(root)
        self._base_url = base_url
        self._key = key  # signs local links (Task 2); never shown in repr

    def __repr__(self) -> str:
        return f"LocalDisk(name={self.name!r}, root={str(self._root)!r})"

    # -- paths ---------------------------------------------------------------------------------

    @staticmethod
    def _check(path: str) -> str:
        cleaned = clean_path(path)
        if cleaned.rsplit("/", 1)[-1].endswith(TEMP_SUFFIX):
            raise ValueError(f"a storage path cannot end with {TEMP_SUFFIX!r}")
        return cleaned

    def _file(self, cleaned: str) -> Path:
        """The file's location; `ValueError` when, with symlinks resolved, it is outside `files/`."""
        target = self._root / FILES_DIR / cleaned
        if not target.resolve().is_relative_to((self._root / FILES_DIR).resolve()):
            raise ValueError("a storage path resolves outside the disk")
        return target

    def _meta(self, cleaned: str) -> Path:
        return self._root / META_DIR / (hashlib.sha256(cleaned.encode("utf-8")).hexdigest() + ".json")

    async def _io[T](self, cleaned: str, function: Callable[..., T], *args: object) -> T:
        """Run blocking `function` off the loop; an OSError is re-raised naming only `cleaned`."""
        failure: OSError | None = None
        try:
            return await asyncio.to_thread(function, *args)
        except FileNotFoundError:
            failure = FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), cleaned)
        except OSError as error:
            failure = OSError(error.errno, os.strerror(error.errno) if error.errno else "I/O error", cleaned)
        raise failure

    # -- operations ----------------------------------------------------------------------------

    async def put(
        self, path: str, data: bytes | AsyncIterable[bytes], *, content_type: str | None = None
    ) -> StoredFile:
        cleaned = self._check(path)
        if content_type is not None:
            check_content_type(content_type)
        target = await asyncio.to_thread(self._file, cleaned)
        meta = self._meta(cleaned)
        temp_paths: list[Path] = []
        handle: IO[bytes] | None = None
        try:
            handle, content_temp = await self._io(cleaned, self._open_temp, target)
            temp_paths.append(content_temp)
            size = 0
            if isinstance(data, bytes | bytearray | memoryview):
                size = await asyncio.to_thread(handle.write, data)
            else:
                async for chunk in data:
                    size += await asyncio.to_thread(handle.write, chunk)
            await asyncio.to_thread(handle.close)
            handle = None
            meta_temp = await self._io(cleaned, self._write_meta_temp, meta, content_type)
            if meta_temp is not None:
                temp_paths.append(meta_temp)
            await self._io(cleaned, self._commit, content_temp, target, meta_temp, meta)
        finally:
            if handle is not None:
                handle.close()
            for temp in temp_paths:
                with contextlib.suppress(FileNotFoundError):
                    temp.unlink()
        return StoredFile(disk=self.name, path=cleaned, size=size, content_type=content_type)

    async def read(self, path: str) -> bytes:
        cleaned = self._check(path)
        target = await self._io(cleaned, self._existing, cleaned)
        return await self._io(cleaned, target.read_bytes)

    async def stream(self, path: str, *, chunk_size: int = 65536) -> AsyncIterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        cleaned = self._check(path)
        target = await self._io(cleaned, self._existing, cleaned)
        handle = await self._io(cleaned, self._open_read, target)
        try:
            while chunk := await self._io(cleaned, handle.read, chunk_size):
                yield chunk
        finally:
            handle.close()

    async def exists(self, path: str) -> bool:
        cleaned = self._check(path)
        return await self._io(cleaned, lambda: self._file(cleaned).is_file())

    async def size(self, path: str) -> int:
        cleaned = self._check(path)
        target = await self._io(cleaned, self._existing, cleaned)
        return (await self._io(cleaned, target.stat)).st_size

    async def info(self, path: str) -> StoredFile:
        cleaned = self._check(path)
        target = await self._io(cleaned, self._existing, cleaned)
        size = (await self._io(cleaned, target.stat)).st_size
        content_type = await self._io(cleaned, self._read_content_type, self._meta(cleaned))
        return StoredFile(disk=self.name, path=cleaned, size=size, content_type=content_type)

    async def delete(self, path: str) -> None:
        cleaned = self._check(path)
        await self._io(cleaned, self._delete, cleaned)

    async def download_link(
        self, path: str, *, expires_in: timedelta = DEFAULT_LINK_LIFETIME, filename: str | None = None
    ) -> str:
        self._check(path)
        check_link_lifetime(expires_in)
        raise NotImplementedError("signed local links arrive with the storage routes")

    async def upload_link(
        self,
        path: str,
        *,
        expires_in: timedelta = DEFAULT_LINK_LIFETIME,
        content_type: str,
        max_bytes: int,
    ) -> UploadLink:
        self._check(path)
        check_link_lifetime(expires_in)
        check_content_type(content_type)
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        raise NotImplementedError("signed local links arrive with the storage routes")

    async def close(self) -> None:
        return None

    # -- blocking helpers, run off the event loop ------------------------------------------------

    def _existing(self, cleaned: str) -> Path:
        target = self._file(cleaned)
        if not target.is_file():
            raise FileNotFoundError(cleaned)
        return target

    @staticmethod
    def _open_read(target: Path) -> IO[bytes]:
        return target.open("rb")

    @staticmethod
    def _open_temp(target: Path) -> tuple[IO[bytes], Path]:
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp = _create_temp(target.parent)
        return os.fdopen(descriptor, "wb"), temp

    @staticmethod
    def _write_meta_temp(meta: Path, content_type: str | None) -> Path | None:
        if content_type is None:
            return None
        meta.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp = _create_temp(meta.parent)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"content_type": content_type}, handle)
        return temp

    @staticmethod
    def _commit(content_temp: Path, target: Path, meta_temp: Path | None, meta: Path) -> None:
        os.replace(content_temp, target)
        if meta_temp is not None:
            os.replace(meta_temp, meta)
        else:
            with contextlib.suppress(FileNotFoundError):
                meta.unlink()

    @staticmethod
    def _read_content_type(meta: Path) -> str | None:
        try:
            value = json.loads(meta.read_text(encoding="utf-8")).get("content_type")
        except (FileNotFoundError, ValueError, AttributeError):
            return None
        return value if isinstance(value, str) else None

    def _delete(self, cleaned: str) -> None:
        target = self._file(cleaned)
        if target.is_file() or target.is_symlink():
            with contextlib.suppress(FileNotFoundError):
                target.unlink()
            with contextlib.suppress(FileNotFoundError):
                self._meta(cleaned).unlink()
