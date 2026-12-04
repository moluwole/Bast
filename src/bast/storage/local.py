"""The local disk: files in a directory, for development and tests.

Layout under `root`: a file at storage path `a/b.txt` is `root/a/b.txt`; its content type, when
given, is the sidecar `root/.bast-meta/a/b.txt.json`. The sidecars live in their own directory, and
the name `.bast-meta` is reserved as the first path segment (and, with the `.bast-tmp` suffix used
by in-flight writes, refused anywhere), so a user path can neither collide with a sidecar nor read
or forge one.

Writes are atomic: the data goes to a temp file in the destination directory and `os.replace`
moves it into place, so a reader sees the old file or the new one, and a failed put leaves
nothing behind. Every path is checked, after resolving symlinks, to be inside `root`; links that
point outside are refused. (The check and the use are two steps: a process that can write inside
`root` can race them, so `root` must not be writable by anything you do not trust.)
"""

import asyncio
import contextlib
import json
import os
import tempfile
from collections.abc import AsyncIterable, AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import IO

from bast.storage.disk import DEFAULT_LINK_LIFETIME, StoredFile, UploadLink, check_link_lifetime
from bast.storage.paths import clean_path

META_DIR = ".bast-meta"
TEMP_SUFFIX = ".bast-tmp"


class LocalDisk:
    def __init__(self, name: str, root: Path, *, base_url: str, key: bytes) -> None:
        self.name = name
        self._root = Path(root)
        self._base_url = base_url
        self._key = key  # signs local links (Task 2); never shown in repr

    def __repr__(self) -> str:
        return f"LocalDisk(name={self.name!r}, root={str(self._root)!r})"

    # -- paths ---------------------------------------------------------------------------------

    def _check(self, path: str) -> str:
        cleaned = clean_path(path)
        segments = cleaned.split("/")
        if segments[0] == META_DIR:
            raise ValueError(f"the name {META_DIR!r} is reserved")
        if segments[-1].endswith(TEMP_SUFFIX):
            raise ValueError(f"a storage path cannot end with {TEMP_SUFFIX!r}")
        return cleaned

    def _inside(self, candidate: Path) -> Path:
        """`candidate` if, with symlinks resolved, it is within the root; `ValueError` otherwise."""
        root = self._root.resolve()
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError("a storage path resolves outside the disk root")
        return resolved

    def _file(self, cleaned: str) -> Path:
        target = self._root / cleaned
        resolved = self._inside(target)
        if resolved.is_relative_to(self._root.resolve() / META_DIR):
            raise ValueError(f"the name {META_DIR!r} is reserved")
        return target

    def _meta(self, cleaned: str) -> Path:
        meta = self._root / META_DIR / (cleaned + ".json")
        self._inside(meta)
        return meta

    # -- operations ----------------------------------------------------------------------------

    async def put(
        self, path: str, data: bytes | AsyncIterable[bytes], *, content_type: str | None = None
    ) -> StoredFile:
        cleaned = self._check(path)
        target = await asyncio.to_thread(self._file, cleaned)
        meta = await asyncio.to_thread(self._meta, cleaned)
        temp_paths: list[Path] = []
        handle: IO[bytes] | None = None
        try:
            handle, content_temp = await asyncio.to_thread(self._open_temp, target)
            temp_paths.append(content_temp)
            size = 0
            if isinstance(data, bytes | bytearray | memoryview):
                size = await asyncio.to_thread(handle.write, data)
            else:
                async for chunk in data:
                    size += await asyncio.to_thread(handle.write, chunk)
            await asyncio.to_thread(handle.close)
            handle = None
            meta_temp = await asyncio.to_thread(self._write_meta_temp, meta, content_type)
            if meta_temp is not None:
                temp_paths.append(meta_temp)
            await asyncio.to_thread(self._commit, content_temp, target, meta_temp, meta)
        finally:
            if handle is not None:
                handle.close()
            for temp in temp_paths:
                with contextlib.suppress(FileNotFoundError):
                    temp.unlink()
        return StoredFile(disk=self.name, path=cleaned, size=size, content_type=content_type)

    async def read(self, path: str) -> bytes:
        target = await asyncio.to_thread(self._existing, self._check(path))
        return await asyncio.to_thread(target.read_bytes)

    async def stream(self, path: str, *, chunk_size: int = 65536) -> AsyncIterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        target = await asyncio.to_thread(self._existing, self._check(path))
        handle = await asyncio.to_thread(self._open_read, target)
        try:
            while chunk := await asyncio.to_thread(handle.read, chunk_size):
                yield chunk
        finally:
            handle.close()

    async def exists(self, path: str) -> bool:
        cleaned = self._check(path)
        return await asyncio.to_thread(lambda: self._file(cleaned).is_file())

    async def size(self, path: str) -> int:
        target = await asyncio.to_thread(self._existing, self._check(path))
        return (await asyncio.to_thread(target.stat)).st_size

    async def delete(self, path: str) -> None:
        cleaned = self._check(path)
        await asyncio.to_thread(self._delete, cleaned)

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
        descriptor, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".", suffix=TEMP_SUFFIX)
        return os.fdopen(descriptor, "wb"), Path(temp_name)

    @staticmethod
    def _write_meta_temp(meta: Path, content_type: str | None) -> Path | None:
        if content_type is None:
            return None
        meta.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(dir=meta.parent, prefix=".", suffix=TEMP_SUFFIX)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"content_type": content_type}, handle)
        return Path(temp_name)

    @staticmethod
    def _commit(content_temp: Path, target: Path, meta_temp: Path | None, meta: Path) -> None:
        os.replace(content_temp, target)
        if meta_temp is not None:
            os.replace(meta_temp, meta)
        else:
            with contextlib.suppress(FileNotFoundError):
                meta.unlink()

    def _delete(self, cleaned: str) -> None:
        target = self._file(cleaned)
        meta = self._meta(cleaned)
        if target.is_file() or target.is_symlink():
            with contextlib.suppress(FileNotFoundError):
                target.unlink()
        with contextlib.suppress(FileNotFoundError):
            meta.unlink()
