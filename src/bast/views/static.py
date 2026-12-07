"""Static files for the `views` feature: the app's `static/` directory, served at `STATIC_URL`.

`static("css/app.css")` in a template gives the file's URL. Outside `DEBUG` that URL carries the first 12 hex
digits of the file's sha256 (`/static/css/app.3f2a1b9c0d4e.css`) and is served with `Cache-Control: public,
max-age=31536000, immutable`: a changed file gets a new name, so browsers and CDNs may keep a name forever. In
`DEBUG` the URL is the plain name, served `no-cache` with an `ETag`, so an edited file shows on the next reload.
A plain name is served `no-cache` outside `DEBUG` too.

The names and hashes (the manifest) are read once at start-up, outside `DEBUG`; a file added later is not served
until the app restarts. In `DEBUG` the directory is read per request.

Refused with 404, never served: a path with a `.` or `..` segment, a segment starting with `.` (hidden files and
directories), an empty segment, a backslash or a NUL, and a path that, once symbolic links are resolved, is not a
regular file inside the directory (a link pointing out of it). Every answer carries `X-Content-Type-Options:
nosniff`.

In production, put the proxy or a CDN in front of `STATIC_URL`, and serve user files through `storage` links.
"""

import hashlib
import logging
import mimetypes
import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Final

from starlette.requests import Request
from starlette.responses import FileResponse, Response

logger = logging.getLogger("bast.views")

HASH_CHARS: Final = 12
IMMUTABLE: Final = "public, max-age=31536000, immutable"
REVALIDATE: Final = "no-cache"
_CHUNK: Final = 1 << 16


def safe_parts(path: str) -> tuple[str, ...] | None:
    """The segments of a requested static path, or None when it must be refused (see the module docstring)."""
    if not path or "\\" in path or "\x00" in path:
        return None
    parts = tuple(path.split("/"))
    for part in parts:
        if not part or part.startswith("."):
            return None  # empty, `.`, `..` and every hidden name start with "." or are empty
    return parts


def hashed_name(relative: str, digest: str) -> str:
    """`css/app.css` with digest `3f2a...` -> `css/app.3f2a1b9c0d4e.css` (a name with no suffix gets it last)."""
    pure = PurePosixPath(relative)
    stem, suffix = pure.stem, pure.suffix
    name = f"{stem}.{digest[:HASH_CHARS]}{suffix}"
    parent = pure.parent.as_posix()
    return name if parent == "." else f"{parent}/{name}"


def _digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(_CHUNK):
            hasher.update(chunk)
    return hasher.hexdigest()


@dataclass
class StaticFiles:
    """The static directory, its manifest and how its files are served."""

    directory: Path | None
    """The resolved directory; None when it does not exist (nothing is served)."""
    url_prefix: str
    debug: bool
    by_name: dict[str, str] = field(default_factory=lambda: {})
    """Plain relative name -> hashed relative name."""
    by_hash: dict[str, str] = field(default_factory=lambda: {})
    """Hashed relative name -> plain relative name."""
    found: dict[str, tuple[Path, str]] = field(default_factory=lambda: {})
    """Plain relative name -> (resolved path, media type), outside `debug`: worked out once, not per request."""

    @classmethod
    def load(cls, directory: Path, url_prefix: str, *, debug: bool) -> "StaticFiles":
        """The static files under `directory` (resolved now); the manifest is read now, outside `debug`."""
        root = directory.resolve() if directory.is_dir() else None
        files = cls(root, url_prefix, debug)
        if root is not None and not debug:
            for relative in files._walk():
                hashed = hashed_name(relative, _digest(root / relative))
                files.by_name[relative] = hashed
                files.by_hash[hashed] = relative
                resolved = files._resolve(relative)
                if resolved is not None:
                    files.found[relative] = (resolved, _media_type(resolved))
        return files

    def _walk(self) -> list[str]:
        """Every servable file's relative name (no hidden segment, inside the directory once resolved)."""
        assert self.directory is not None
        names: list[str] = []
        for top, dirs, filenames in os.walk(self.directory, followlinks=False):
            dirs[:] = sorted(name for name in dirs if not name.startswith("."))
            for filename in sorted(filenames):
                if filename.startswith("."):
                    continue
                relative = (Path(top) / filename).relative_to(self.directory).as_posix()
                if self._resolve(relative) is not None:
                    names.append(relative)
        return names

    def _resolve(self, relative: str) -> Path | None:
        """The file `relative` names, if it is a regular file inside the directory once links are resolved."""
        if self.directory is None or safe_parts(relative) is None:
            return None
        try:
            resolved = (self.directory / relative).resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if not resolved.is_relative_to(self.directory) or not resolved.is_file():
            return None
        if any(part.startswith(".") for part in resolved.relative_to(self.directory).parts):
            return None  # a link inside the directory to a hidden file is still a hidden file
        return resolved

    def url(self, path: str) -> str:
        """The URL of the static file `path` (relative to the static directory): hashed outside `debug`."""
        relative = path.lstrip("/")
        if not self.debug:
            hashed = self.by_name.get(relative)
            if hashed is not None:
                return f"{self.url_prefix}/{hashed}"
            logger.warning("static(%r): no such file in the static directory; its URL is not hashed", path)
        return f"{self.url_prefix}/{relative}"

    async def serve(self, request: Request) -> Response:
        """Answer a GET or HEAD for a static file (the route's `path` parameter)."""
        requested: str = request.path_params.get("path", "")
        if safe_parts(requested) is None:
            return _not_found()
        cache = REVALIDATE
        relative = requested
        if not self.debug:
            plain = self.by_hash.get(requested)
            if plain is not None:
                relative, cache = plain, IMMUTABLE
            elif requested not in self.by_name:
                return _not_found()
        if self.debug:
            resolved = self._resolve(relative)
            if resolved is None:
                return _not_found()
            media_type = _media_type(resolved)
        else:
            known = self.found.get(relative)
            if known is None:
                return _not_found()
            resolved, media_type = known
        try:
            stat = resolved.stat()  # a file removed since start-up is a 404; its ETag follows its current contents
        except OSError:
            return _not_found()
        headers = {"Cache-Control": cache, "X-Content-Type-Options": "nosniff"}
        response = FileResponse(resolved, media_type=media_type, headers=headers, stat_result=stat)
        etag = response.headers.get("etag")
        if etag is not None and etag in _if_none_match(request):
            return Response(status_code=304, headers={"ETag": etag, **headers})
        return response


def _media_type(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _if_none_match(request: Request) -> set[str]:
    value = request.headers.get("if-none-match", "")
    return {tag.strip().removeprefix("W/") for tag in value.split(",") if tag.strip()}


def _not_found() -> Response:
    return Response("Not found", status_code=404, media_type="text/plain", headers={"X-Content-Type-Options": "nosniff"})
