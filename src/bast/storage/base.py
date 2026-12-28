"""The public disk interface: where uploads, report files and expiring links live.

A disk stores files under relative paths (see `bast.storage.paths.clean_path` for what a path may
be). `LocalDisk` keeps them in a directory for development; other disks (S3-compatible) implement
the same `Disk` protocol, and `bast.storage.testing.DiskContract` proves a disk does.
"""

import errno
import hashlib
import re
from collections.abc import AsyncIterable, AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Literal, Protocol

DEFAULT_LINK_LIFETIME = timedelta(minutes=15)
MAX_LINK_LIFETIME = timedelta(days=7)  # S3's own maximum for presigned URLs


@dataclass(frozen=True)
class StoredFile:
    """A file a disk now holds."""

    disk: str
    path: str
    size: int
    content_type: str | None


@dataclass(frozen=True)
class FileInfo(StoredFile):
    """What `info()` says of a stored file: a `StoredFile` with the `version` of the file there now."""

    version: str
    """An opaque string naming this one file, its content type included: compare it, store it, pass
    it back. Give it to `read`, `stream` or `copy` to get this file, or `FileChanged` once it has been
    replaced. An S3 disk builds it from the ETag and a time in whole seconds, so it can miss a
    replacement made to look the same in the same second (see "What a version can miss on S3" in the
    guide to files)."""


class FileChanged(OSError):
    """The file at a path is not the one the caller's `version` names: it was replaced after `info()`
    was called, or (with no version) again and again while it was being copied. Nothing was given out
    or written. `filename` is the storage path. Trying again with the same version cannot succeed:
    call `info()` again, and check the new file."""


def type_tag(content_type: str | None) -> str:
    """A content type as a short part of a version."""
    # surrogatepass: a type stored by another tool can hold bytes that are not UTF-8
    return hashlib.sha256((content_type or "").encode(errors="surrogatepass")).hexdigest()[:16]


def file_changed(path: str) -> FileChanged:
    """The `FileChanged` a disk raises for `path`."""
    return FileChanged(errno.ESTALE, "The file changed after it was checked", path)


@dataclass(frozen=True)
class UploadLink:
    """Where and how a client uploads one file directly to the disk, until `expires_at`.

    `PUT`: send the file as the request body to `url`, with `headers`. `POST` (an S3 presigned
    POST): send a `multipart/form-data` form to `url` with every one of `fields`, then the file as
    the last part (named `file`); `headers` is empty. `fields` is empty for `PUT`.

    Its repr shows only `method` and `expires_at`: the URL, the form fields and the reference are
    bearer secrets, kept out of a log line or an error tracker's captured locals."""

    url: str = field(repr=False)
    method: Literal["PUT", "POST"]
    headers: Mapping[str, str] = field(repr=False)
    fields: dict[str, str] = field(repr=False)
    expires_at: datetime
    reference: str | None = field(default=None, repr=False)
    """A signed reference an action can accept for the uploaded file; set only by a `DiskView`
    called in a context whose organization is the view's, whose actor is not anonymous, and with a
    usable APP_KEY (see `bast.uploads.references`), else None."""


class Disk(Protocol):
    """Where files live: store, read, stream and delete them by relative path, and make expiring
    download and upload links. `LocalDisk` and the S3 disk implement it; `disk()` returns one.
    """

    name: str

    async def put(
        self, path: str, data: bytes | AsyncIterable[bytes], *, content_type: str | None = None
    ) -> StoredFile:
        """Store `data` at `path`, replacing any file there. A failed put leaves no partial file."""
        ...

    async def copy(
        self, source: str, target: str, *, version: str | None = None, content_type: str | None = None
    ) -> StoredFile:
        """Copy the file at `source` to `target` on this disk, replacing any file there, and return the
        copy; `source` stays. An S3 disk copies inside the bucket: the bytes never reach the app.

        With `version` (from `info`), that file (see `FileInfo.version`): `FileChanged` when `source`
        holds another one by now. Without it, the file the copy finds there, never the bytes of two. The
        copy has the source's content type, or `content_type`, and nothing else an uploader stored
        with the file. `FileNotFoundError` when there is no source; `ValueError` when both paths are
        the same file. A copy that fails leaves the target as it was."""
        ...

    async def read(self, path: str, *, version: str | None = None) -> bytes:
        """The whole file; `FileNotFoundError` when there is none. With `version` (from `info`),
        that file, or `FileChanged`."""
        ...

    def stream(self, path: str, *, chunk_size: int = 65536, version: str | None = None) -> AsyncIterator[bytes]:
        """The file in chunks of at most `chunk_size` bytes; `FileNotFoundError` when there is none.
        With `version` (from `info`), that file, or `FileChanged` before the first chunk."""
        ...

    async def exists(self, path: str) -> bool:
        """True if a file is stored at `path`."""
        ...

    async def size(self, path: str) -> int:
        """The file's size in bytes; `FileNotFoundError` when there is none."""
        ...

    async def info(self, path: str) -> FileInfo:
        """The file's size, content type and version; `FileNotFoundError` when there is none."""
        ...

    async def delete(self, path: str) -> None:
        """Remove the file. A missing file is not an error."""
        ...

    async def download_link(
        self, path: str, *, expires_in: timedelta = DEFAULT_LINK_LIFETIME, filename: str | None = None
    ) -> str:
        """A URL that downloads the file until it expires. `ValueError` unless 0 < `expires_in` <= 7 days."""
        ...

    async def upload_link(
        self,
        path: str,
        *,
        expires_in: timedelta = DEFAULT_LINK_LIFETIME,
        content_type: str,
        max_bytes: int,
        size: int | None = None,
    ) -> UploadLink:
        """A one-file upload link. `ValueError` unless 0 < `expires_in` <= 7 days,
        0 < `max_bytes` <= `UPLOAD_MAX_BYTES` and, when given, 0 < `size` <= `max_bytes`
        (`check_max_bytes`). `size`, the file's exact size, is required by an S3 disk with
        `presigned_post=False` (it signs it); other disks check it and otherwise go by `max_bytes`."""
        ...

    async def close(self) -> None:
        """Release connections. Safe to call more than once."""
        ...


def check_link_lifetime(expires_in: timedelta) -> None:
    """Refuse a link lifetime that is not positive or exceeds `MAX_LINK_LIFETIME` (`ValueError`)."""
    if expires_in <= timedelta(0):
        raise ValueError("a link must expire in the future")
    if expires_in > MAX_LINK_LIFETIME:
        raise ValueError("a link can last at most 7 days")


def check_max_bytes(max_bytes: int, size: int | None = None) -> None:
    """Refuse (`ValueError`) an upload size limit that is not from 1 to `UPLOAD_MAX_BYTES`, the
    ceiling every upload link is held to whatever the disk, and a `size` not from 1 to `max_bytes`."""
    from bast.settings import get_settings

    ceiling = get_settings().upload_max_bytes
    if type(max_bytes) is not int or not 0 < max_bytes <= ceiling:
        raise ValueError(f"max_bytes must be from 1 to UPLOAD_MAX_BYTES ({ceiling} bytes)")
    if size is not None and (type(size) is not int or not 0 < size <= max_bytes):
        raise ValueError("size must be from 1 to max_bytes")


def check_filename(filename: str) -> None:
    """Refuse (`ValueError`) a download filename that is empty or not valid UTF-8."""
    if not filename:
        raise ValueError("filename cannot be empty")
    try:
        filename.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("filename must be valid UTF-8") from None


TOKEN: Final = r"[A-Za-z0-9!#$%&'*+.^_`|~-]+"
"""An RFC 7230/7231 token: what a type, subtype, parameter name and parameter value may be made of."""
MAX_CONTENT_TYPE_LENGTH: Final = 255
_MEDIA_TYPE = re.compile(rf"{TOKEN}/{TOKEN}(?:[ \t]*;[ \t]*{TOKEN}={TOKEN})*")


def check_content_type(content_type: str) -> None:
    """Refuse (`ValueError`) anything but `type/subtype`, optionally followed by `; name=value`
    parameters, every part an RFC 7231 token. So no comma (a list a browser reads its own way), no
    quote, no space inside a part, and no control or non-ASCII character (no header injection
    through a stored or signed content type), and at most `MAX_CONTENT_TYPE_LENGTH` characters."""
    if len(content_type) > MAX_CONTENT_TYPE_LENGTH or not _MEDIA_TYPE.fullmatch(content_type):
        raise ValueError(
            "content_type must look like 'type/subtype' or 'type/subtype; name=value', "
            f"at most {MAX_CONTENT_TYPE_LENGTH} characters"
        )
