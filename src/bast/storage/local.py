"""The local disk: files in a directory, for development and tests.

Layout under `root`: a file at storage path `a/b.txt` is `root/files/a/b.txt`; its content type,
when given, is the sidecar `root/meta/<sha256 hex of the storage path>.json`. Every user path is
joined under `files/`, so no spelling of a path (any case, any Unicode look-alike, `meta/x`, `..`)
can reach `meta/`, and a long final segment never overflows the file-name limit in the sidecar. The
suffix `.bast-tmp` (in-flight writes) is the only reserved name: `clean_path` refuses it for every disk.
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
import time
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Final
from urllib.parse import quote, urlencode

from bast.errors import ConfigurationError
from bast.storage.base import (
    DEFAULT_LINK_LIFETIME,
    FileChanged,
    FileInfo,
    StoredFile,
    UploadLink,
    check_content_type,
    check_filename,
    check_link_lifetime,
    check_max_bytes,
    file_changed,
    type_tag,
)
from bast.storage.links import sign_link, verify_link
from bast.storage.paths import RESERVED_SUFFIX, clean_copy, clean_path

FILES_DIR = "files"
META_DIR = "meta"
TEMP_SUFFIX = RESERVED_SUFFIX
MIN_KEY_BYTES: Final = 32
COPY_CHUNK: Final = 1024 * 1024


OPEN_TRIES: Final = 20
"""How often a file is opened again, while it keeps being replaced. Two is a lot in practice."""


def _create_temp(directory: Path) -> tuple[int, Path]:
    """A new empty temp file in `directory`, created `0o666` so the kernel applies the umask."""
    while True:
        temp = directory / f".{secrets.token_hex(8)}{TEMP_SUFFIX}"
        try:
            return os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666), temp
        except FileExistsError:
            continue


def _identity(stat: os.stat_result) -> str:
    """Which file `stat` describes. A put always makes a new file, so a replacement has another inode
    or a later modification time, even with the same bytes."""
    return f"{stat.st_ino:x}-{stat.st_size:x}-{stat.st_mtime_ns:x}"


class OpenFile:
    """A local file opened for a download (`LocalDisk.open_download`): `info`, then `chunks()` once;
    `close()` releases the handle (`chunks()` closes it when it ends)."""

    def __init__(self, info: FileInfo, handle: IO[bytes], read: Callable[[], Awaitable[bytes]]) -> None:
        self.info = info
        self._handle = handle
        self._read = read

    async def chunks(self) -> AsyncIterator[bytes]:
        try:
            while chunk := await self._read():
                yield chunk
        finally:
            self.close()

    def is_at(self, target: Path) -> bool:
        """Whether `target` is another name of the open file (a hard link, or another case of its name
        on a filesystem that ignores case). A symlink to it is not: replacing that leaves the file."""
        try:
            return os.path.samestat(os.fstat(self._handle.fileno()), target.lstat())
        except FileNotFoundError:
            return False

    def close(self) -> None:
        self._handle.close()


class LocalDisk:
    """Files under `root`, with links served by Bast itself at `{url}/storage/{name}/{path}`.

    `signing_key` signs those links (`bast.storage.links.storage_key()` derives it from APP_KEY); without
    one the disk still stores files, but `download_link`/`upload_link` raise ConfigurationError and
    the routes refuse every link (`verify_keys` alone never makes a disk accept links). Links are also
    accepted when signed with any of `verify_keys` (the staged and previous keys during a rotation). `clock` (Unix seconds) sets and checks link expiry.
    """

    def __init__(
        self,
        name: str,
        root: Path,
        *,
        url: str,
        signing_key: bytes | None,
        verify_keys: Sequence[bytes] = (),
        clock: Callable[[], float] = time.time,
    ) -> None:
        if signing_key is not None and len(signing_key) < MIN_KEY_BYTES:
            raise ValueError(f"a link-signing key must be at least {MIN_KEY_BYTES} bytes")
        if any(len(key) < MIN_KEY_BYTES for key in verify_keys):
            raise ValueError(f"a link-verification key must be at least {MIN_KEY_BYTES} bytes")
        self.name = name
        self._root = Path(root)
        self._base_url = url.rstrip("/")
        self._key = signing_key  # signs local links; never shown in repr
        self._verify_keys = tuple(verify_keys)  # also accepted when verifying; never shown in repr
        self._clock = clock

    def __repr__(self) -> str:
        return f"LocalDisk(name={self.name!r}, root={str(self._root)!r})"

    # -- paths ---------------------------------------------------------------------------------

    @staticmethod
    def _check(path: str) -> str:
        return clean_path(path)  # which also refuses the TEMP_SUFFIX of in-flight writes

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
        except FileChanged:  # names the storage path already
            raise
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

    async def copy(
        self, source: str, target: str, *, version: str | None = None, content_type: str | None = None
    ) -> StoredFile:
        """See `Disk.copy`. The source is opened once, so a put that replaces it meanwhile changes
        nothing, and the copy is written as `put` writes: whole, or not at all."""
        origin, destination = clean_copy(source, target)
        if content_type is not None:
            check_content_type(content_type)
        opened = await self.open_download(origin, chunk_size=COPY_CHUNK, version=version)
        try:
            if await self._io(destination, opened.is_at, await asyncio.to_thread(self._file, destination)):
                raise ValueError("a file cannot be copied onto itself: source and target are the same file")
            kept = opened.info.content_type if content_type is None else content_type
            return await self.put(destination, opened.chunks(), content_type=kept)
        finally:
            opened.close()

    async def read(self, path: str, *, version: str | None = None) -> bytes:
        cleaned = self._check(path)
        return await self._io(cleaned, self._read, cleaned, version)

    async def stream(
        self, path: str, *, chunk_size: int = 65536, version: str | None = None
    ) -> AsyncIterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        cleaned = self._check(path)
        if version is None:
            handle = await self._io(cleaned, lambda: self._open_read(self._existing(cleaned)))
        else:
            handle, _ = await self._io(cleaned, self._open, cleaned, version)
        try:
            while chunk := await self._io(cleaned, handle.read, chunk_size):
                yield chunk
        finally:
            handle.close()

    async def open_download(
        self, path: str, *, chunk_size: int = 65536, version: str | None = None
    ) -> "OpenFile":
        """The file opened once for a download: its size from that open handle (`fstat`), its
        content type, and its chunks. A put that replaces the file meanwhile changes neither: the
        handle keeps the file that was opened. `FileNotFoundError` when there is none, `FileChanged`
        when it is not the one `version` names."""
        cleaned = self._check(path)
        handle, info = await self._io(cleaned, self._open, cleaned, version)
        return OpenFile(info, handle, lambda: self._io(cleaned, handle.read, chunk_size))

    async def exists(self, path: str) -> bool:
        cleaned = self._check(path)
        return await self._io(cleaned, lambda: self._file(cleaned).is_file())

    async def size(self, path: str) -> int:
        cleaned = self._check(path)
        target = await self._io(cleaned, self._existing, cleaned)
        return (await self._io(cleaned, target.stat)).st_size

    async def info(self, path: str) -> FileInfo:
        cleaned = self._check(path)

        def look() -> FileInfo:
            handle, info = self._open(cleaned, None)
            handle.close()
            return info

        return await self._io(cleaned, look)

    async def delete(self, path: str) -> None:
        cleaned = self._check(path)
        await self._io(cleaned, self._delete, cleaned)

    async def download_link(
        self, path: str, *, expires_in: timedelta = DEFAULT_LINK_LIFETIME, filename: str | None = None
    ) -> str:
        cleaned = self._check(path)
        check_link_lifetime(expires_in)
        if filename is not None:
            check_filename(filename)
        extra = {"filename": filename} if filename is not None else {}
        expires = self._expires(expires_in)
        return self._link_url("GET", cleaned, expires, extra)

    async def upload_link(
        self,
        path: str,
        *,
        expires_in: timedelta = DEFAULT_LINK_LIFETIME,
        content_type: str,
        max_bytes: int,
        size: int | None = None,
    ) -> UploadLink:
        cleaned = self._check(path)
        check_link_lifetime(expires_in)
        check_content_type(content_type)
        check_max_bytes(max_bytes, size)
        expires = self._expires(expires_in)
        url = self._link_url("PUT", cleaned, expires, {"content_type": content_type, "max_bytes": str(max_bytes)})
        return UploadLink(
            url=url,
            method="PUT",
            headers={"Content-Type": content_type},
            fields={},
            expires_at=datetime.fromtimestamp(expires, tz=UTC),
        )

    def link_is_valid(
        self, method: str, path: str, *, expires: int, signature: str, extra: Mapping[str, str]
    ) -> str | None:
        """The cleaned path when `signature` is this disk's unexpired signature for `method` on
        `path` with `extra`; else None (a refused path, no key, a wrong signature or an expired
        link all look the same)."""
        if self._key is None:
            return None
        try:
            cleaned = self._check(path)
        except ValueError:
            return None
        valid = False
        for key in (self._key, *self._verify_keys):  # every key is tried: no early exit on the first match
            matched = verify_link(
                key, signature, method=method, disk=self.name, path=cleaned, expires=expires, extra=extra
            )
            valid = valid or matched
        if not valid or self._clock() >= expires:
            return None
        return cleaned

    def seconds_left(self, expires: int) -> float:
        """Seconds until the Unix time `expires`, by this disk's link clock (negative once past)."""
        return expires - self._clock()

    def _expires(self, expires_in: timedelta) -> int:
        return int(self._clock() + expires_in.total_seconds())

    def _link_url(self, method: str, cleaned: str, expires: int, extra: Mapping[str, str]) -> str:
        if self._key is None:
            raise ConfigurationError(
                f"the links of disk {self.name!r} need APP_KEY (at least {MIN_KEY_BYTES} bytes) to sign them: "
                "run `panther generate:key`, or set it in the environment or .env"
            )
        signature = sign_link(self._key, method=method, disk=self.name, path=cleaned, expires=expires, extra=extra)
        query = urlencode({"expires": str(expires), **extra, "signature": signature})
        return f"{self._base_url}/storage/{quote(self.name, safe='')}/{quote(cleaned, safe='/')}?{query}"

    async def close(self) -> None:
        return None

    # -- blocking helpers, run off the event loop ------------------------------------------------

    def _existing(self, cleaned: str) -> Path:
        target = self._file(cleaned)
        if not target.is_file():
            raise FileNotFoundError(cleaned)
        return target

    def _open(self, cleaned: str, version: str | None) -> tuple[IO[bytes], FileInfo]:
        """The file, open for reading, and what `info` says of it: `FileChanged` when it is not the
        one `version` names. The size and the version are those of the open handle. The content type is
        in a file of its own, so when the path holds another file once the type has been read, the type
        may be that one's, and the new file is opened instead. A put moves the bytes into place before
        the type: in between, the new bytes still have the old type."""
        for _ in range(OPEN_TRIES):
            target = self._existing(cleaned)
            handle = self._open_read(target)
            try:
                stat = os.fstat(handle.fileno())
                content_type = self._read_content_type(self._meta(cleaned))
                if not os.path.samestat(self._existing(cleaned).stat(), stat):
                    handle.close()
                    continue
                current = f"{_identity(stat)}-{type_tag(content_type)}"
                if version is not None and current != version:
                    raise file_changed(cleaned)
            except BaseException:
                handle.close()
                raise
            return handle, FileInfo(
                disk=self.name, path=cleaned, size=stat.st_size, content_type=content_type, version=current
            )
        raise file_changed(cleaned)

    def _read(self, cleaned: str, version: str | None) -> bytes:
        if version is None:
            return self._existing(cleaned).read_bytes()
        handle, _ = self._open(cleaned, version)
        with handle:
            return handle.read()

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
