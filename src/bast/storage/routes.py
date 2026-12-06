"""The routes that serve local disks' signed links: `GET` (and `HEAD`) and `PUT` on
`/storage/{disk}/{path}`.

They run outside the action pipeline: no authentication, no organization header, no session. The
link's signature is the authority (`bast.storage.links`), checked before anything about the file
is looked at, so a bad, expired, tampered or other-path link (or an unknown disk, or a path
`clean_path` refuses) gets one fixed 403 whether or not the file exists, with no path or disk in it.
The refusals are byte-identical; their timing is not (an unknown disk is refused before any
signature is computed), which tells a prober only whether a disk name is served. Every response
of these routes, refusals and errors included, sends `X-Content-Type-Options: nosniff` and
`Cache-Control: private, no-store`: a method other than GET, HEAD or PUT is a 405 with `Allow`, and
a file that cannot be opened for reading or writing (an OSError) is a fixed 500 naming no path. An
upload whose OSError is not one of the 409 cases below is that 500. Its content goes to a temp file
first, so a failure while writing leaves the previous file untouched and no temp file behind; a
failure in the final rename of the content type's sidecar can leave the new content with the
previous content type (see `bast.storage.local`).
A download that fails after its response has started (an OSError while
streaming the body) cannot become a 500: the headers are already sent, so the connection just ends
short of the `Content-Length`.

Downloads open the file once (its size is taken from that handle, so a put replacing it meanwhile
cannot make the length and the body disagree), stream it, and always send
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and
`Cache-Control: private, no-store`; every type but `application/pdf` (which a browser's PDF viewer
could not show) also gets `Content-Security-Policy: sandbox; default-src 'none'`. The `Content-Type` sent is normalised from the stored one
(`response_content_type`): the lowercased `type/subtype`, plus a `charset` for `text/*`; a stored
type that does not parse cleanly is sent as `application/octet-stream`. Only an allowlist of types that cannot run script on the app's
origin is served inline (PNG, JPEG, GIF, WebP and AVIF images, PDF, plain text, audio and video);
every other type, a missing one included, is sent as an attachment, and so is every download
whose link names a `filename` (RFC 6266: an ASCII `filename` and a UTF-8 `filename*`). Range
requests are not supported.

Uploads stream the request body into the disk: a `Content-Type` other than the signed one is a
400, and a body over the signed `max_bytes` (by `Content-Length`, or counted while streaming) is
a 413 that stores nothing and leaves any previous file in place. A folder in the way (the path
is a folder, or under a file) is a 409, and so is a second upload to a path while one is still in
flight in this process (it touches nothing, so the first completes as if it were alone; each
worker process keeps its own list). The body must have arrived by the link's expiry: an upload
still sending then is a 408 that stores nothing and frees the path for a new link.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Mapping
from typing import Final

from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from bast.body_limit import allow_body
from bast.errors import TooLarge
from bast.rest import error_body, json_response
from bast.storage.headers import attachment, response_content_type, served_inline
from bast.storage.local import LocalDisk

PATH: Final = "/storage/{disk}/{path:path}"
_ALLOWED: Final = ("GET", "HEAD", "PUT")
_EVERY_METHOD: Final = ("GET", "HEAD", "PUT", "POST", "DELETE", "PATCH", "OPTIONS", "TRACE", "CONNECT")
_ALWAYS: Final = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"}

_GET_PARAMS: Final = frozenset({"expires", "signature", "filename"})
_PUT_PARAMS: Final = frozenset({"expires", "signature", "content_type", "max_bytes"})
_DIGITS: Final = re.compile(r"[0-9]{1,15}")
_EXPIRES: Final = re.compile(r"[1-9][0-9]{0,14}")  # one spelling per value: no leading zeros


def storage_routes(disks: Mapping[str, LocalDisk]) -> list[Route]:
    """The routes serving `disks` (local disks by name). A name not in `disks` gets the same 403 as a bad link."""
    served = dict(disks)
    uploading: set[tuple[str, str]] = set()  # (disk, path) of every upload in flight in this process

    async def endpoint(request: Request) -> Response:
        response = await _serve(served, uploading, request)
        response.headers.update(_ALWAYS)  # every answer, refusals and errors included
        return response

    # Every method reaches `_serve`, so a 405 carries the same headers as every other answer.
    return [Route(PATH, endpoint, methods=list(_EVERY_METHOD))]


def _forbidden() -> Response:
    return json_response(error_body("forbidden", "This link is invalid or has expired"), 403)


def _error(status: int, code: str, message: str) -> Response:
    return json_response(error_body(code, message), status)


def _params(request: Request, allowed: frozenset[str]) -> dict[str, str] | None:
    """The link's parameters, or None when one is given more than once."""
    params: dict[str, str] = {}
    for name, value in request.query_params.multi_items():
        if name not in allowed:
            continue
        if name in params:
            return None
        params[name] = value
    return params


async def _serve(disks: Mapping[str, LocalDisk], uploading: set[tuple[str, str]], request: Request) -> Response:
    if request.method not in _ALLOWED:
        response = _error(405, "method_not_allowed", "This link takes GET, HEAD or PUT")
        response.headers["Allow"] = ", ".join(_ALLOWED)
        return response
    try:
        return await _serve_link(disks, uploading, request)
    except OSError:  # unreadable or unwritable (permissions, a failing disk): no path or errno shown
        return _error(500, "internal_error", "The file could not be read or written")


async def _serve_link(disks: Mapping[str, LocalDisk], uploading: set[tuple[str, str]], request: Request) -> Response:
    upload = request.method == "PUT"
    params = _params(request, _PUT_PARAMS if upload else _GET_PARAMS)
    disk = disks.get(request.path_params["disk"])
    if disk is None or params is None:
        return _forbidden()
    expires = params.pop("expires", "")
    signature = params.pop("signature", "")
    if not _EXPIRES.fullmatch(expires):
        return _forbidden()
    cleaned = disk.link_is_valid(
        "PUT" if upload else "GET",
        request.path_params["path"],
        expires=int(expires),
        signature=signature,
        extra=params,
    )
    if cleaned is None:
        return _forbidden()
    if upload:
        busy = (disk.name, cleaned)
        if busy in uploading:
            return _error(409, "conflict", "Another upload to this path is in progress")
        uploading.add(busy)
        try:
            return await _upload(
                disk, cleaned, request, content_type=params["content_type"], max_bytes=params["max_bytes"],
                deadline=int(expires),
            )
        finally:
            uploading.discard(busy)
    return await _download(disk, cleaned, request, filename=params.get("filename"))


async def _download(disk: LocalDisk, cleaned: str, request: Request, *, filename: str | None) -> Response:
    try:
        opened = await disk.open_download(cleaned)
    except (FileNotFoundError, ValueError):
        return _error(404, "not_found", "Not found")
    content_type = response_content_type(opened.info.content_type)
    headers = {
        "Content-Type": content_type,
        "Content-Length": str(opened.info.size),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "private, no-store",
    }
    if content_type != "application/pdf":  # a sandboxed document cannot show the browser's PDF viewer
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
    if filename is not None:
        headers["Content-Disposition"] = attachment(filename)
    elif not served_inline(content_type):
        headers["Content-Disposition"] = attachment(cleaned.rsplit("/", 1)[-1])
    if request.method == "HEAD":
        opened.close()
        return Response(headers=headers)
    return StreamingResponse(opened.chunks(), headers=headers, background=BackgroundTask(opened.close))


class _TooLarge(Exception):
    pass


class _TooSlow(Exception):
    pass


async def _upload(
    disk: LocalDisk, cleaned: str, request: Request, *, content_type: str, max_bytes: str, deadline: int
) -> Response:
    limit = int(max_bytes)  # signed by this app, so a positive integer, at most UPLOAD_MAX_BYTES
    try:  # the app's body cap (`bast.body_limit`) lets this link take its own size
        allow_body(request.scope, limit)
    except ValueError:  # signed when UPLOAD_MAX_BYTES was larger than it is now
        return _too_large(limit)
    if request.headers.get("content-type") != content_type:
        return _error(400, "bad_request", "The upload's Content-Type must be the one the link was made for")
    declared = request.headers.get("content-length", "")
    if _DIGITS.fullmatch(declared) and int(declared) > limit:
        return _too_large(limit)

    async def body() -> AsyncIterator[bytes]:
        received = 0
        chunks = aiter(request.stream())
        while True:
            try:  # the body must arrive before the link expires
                async with asyncio.timeout(max(disk.seconds_left(deadline), 0)):
                    chunk = await anext(chunks)
            except StopAsyncIteration:
                return
            except TimeoutError:
                raise _TooSlow from None
            received += len(chunk)
            if received > limit:
                raise _TooLarge
            if chunk:
                yield chunk

    try:
        await disk.put(cleaned, body(), content_type=content_type)
    except (_TooLarge, TooLarge):  # TooLarge: the app's body cap, set to this link's limit, counted first
        return _too_large(limit)
    except _TooSlow:
        return _error(408, "request_timeout", "The upload did not finish before its link expired")
    except ValueError:  # the path resolves outside the disk (a symlink)
        return _forbidden()
    except (IsADirectoryError, NotADirectoryError, FileExistsError):  # a folder, or a file where a folder must be
        return _error(409, "conflict", "Another file or folder is in the way of this upload")
    except ClientDisconnect:
        return _error(400, "bad_request", "The upload ended before its body was complete")
    return Response(status_code=200)


def _too_large(limit: int) -> Response:
    return _error(413, "too_large", f"The upload is larger than this link allows ({limit} bytes)")
