"""The routes that serve local disks' signed links: `GET` (and `HEAD`) and `PUT` on
`/storage/{disk}/{path}`.

They run outside the action pipeline: no authentication, no organization header, no session. The
link's signature is the authority (`bast.storage.links`), checked before anything about the file
is looked at, so a bad, expired, tampered or other-path link (or an unknown disk, or a path
`clean_path` refuses) gets one fixed 403 whether or not the file exists, with no path or disk in it.
The refusals are byte-identical; their timing is not (an unknown disk is refused before any
signature is computed), which tells a prober only whether a disk name is served.

Downloads stream the file and always send `X-Content-Type-Options: nosniff` and
`Referrer-Policy: no-referrer`. The `Content-Type` sent is normalised from the stored one
(`response_content_type`): the lowercased `type/subtype`, plus a `charset` for `text/*`; a stored
type that does not parse cleanly is sent as `application/octet-stream`. Only an allowlist of types that cannot run script on the app's
origin is served inline (PNG, JPEG, GIF, WebP and AVIF images, PDF, plain text, audio and video);
every other type, a missing one included, is sent as an attachment, and so is every download
whose link names a `filename` (RFC 6266: an ASCII `filename` and a UTF-8 `filename*`). Range
requests are not supported.

Uploads stream the request body into the disk: a `Content-Type` other than the signed one is a
400, and a body over the signed `max_bytes` (by `Content-Length`, or counted while streaming) is
a 413 that stores nothing and leaves any previous file in place. A folder in the way (the path
is a folder, or under a file) is a 409.
"""

import re
from collections.abc import AsyncIterator, Mapping
from typing import Final
from urllib.parse import quote

from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from bast.rest import error_body, json_response
from bast.storage.disk import check_content_type
from bast.storage.local import LocalDisk

PATH: Final = "/storage/{disk}/{path:path}"

INLINE_TYPES: Final = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "application/pdf", "text/plain"}
)
"""Media types served inline (besides every `audio/*` and `video/*`); everything else is an attachment."""
_INLINE_FAMILIES: Final = ("audio/", "video/")

_GET_PARAMS: Final = frozenset({"expires", "signature", "filename"})
_PUT_PARAMS: Final = frozenset({"expires", "signature", "content_type", "max_bytes"})
_DIGITS: Final = re.compile(r"[0-9]{1,15}")
_EXPIRES: Final = re.compile(r"[1-9][0-9]{0,14}")  # one spelling per value: no leading zeros
_OCTET_STREAM: Final = "application/octet-stream"
CHARSETS: Final = frozenset({"utf-8", "us-ascii", "iso-8859-1", "utf-16", "utf-16le", "utf-16be"})
"""The charsets a `text/*` download is sent with; any other is dropped (no UTF-7 style tricks)."""
_FALLBACK_UNSAFE: Final = re.compile(r"[^A-Za-z0-9 !#$&'()+,.=@^_`{}~\[\]-]")


def storage_routes(disks: Mapping[str, LocalDisk]) -> list[Route]:
    """The routes serving `disks` (local disks by name). A name not in `disks` gets the same 403 as a bad link."""
    served = dict(disks)

    async def endpoint(request: Request) -> Response:
        return await _serve(served, request)

    return [Route(PATH, endpoint, methods=["GET", "PUT"])]  # Starlette adds HEAD to GET


def response_content_type(stored: str | None) -> str:
    """The `Content-Type` a download is sent with: the stored type's lowercased `type/subtype`,
    plus its `charset` for `text/*` when it is one of `CHARSETS`; `application/octet-stream` when there is none or it does not
    parse cleanly (`check_content_type`)."""
    if stored is None:
        return _OCTET_STREAM
    try:
        check_content_type(stored)
    except ValueError:
        return _OCTET_STREAM
    essence, *parameters = (part.strip() for part in stored.split(";"))
    essence = essence.lower()
    if essence.startswith("text/"):
        for parameter in parameters:
            name, value = parameter.split("=", 1)
            if name.lower() == "charset" and value.lower() in CHARSETS:
                return f"{essence}; charset={value.lower()}"
    return essence


def served_inline(content_type: str) -> bool:
    """Whether a download sent as `content_type` (a `response_content_type` value) may be shown in
    the browser rather than saved."""
    essence = content_type.split(";", 1)[0]
    return essence in INLINE_TYPES or essence.startswith(_INLINE_FAMILIES)


def attachment(filename: str) -> str:
    """A `Content-Disposition: attachment` value for `filename` (RFC 6266 / RFC 8187)."""
    fallback = _FALLBACK_UNSAFE.sub("_", filename)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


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


async def _serve(disks: Mapping[str, LocalDisk], request: Request) -> Response:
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
        return await _upload(disk, cleaned, request, content_type=params["content_type"], max_bytes=params["max_bytes"])
    return await _download(disk, cleaned, request, filename=params.get("filename"))


async def _download(disk: LocalDisk, cleaned: str, request: Request, *, filename: str | None) -> Response:
    try:
        info = await disk.info(cleaned)
    except (FileNotFoundError, ValueError):
        return _error(404, "not_found", "Not found")
    content_type = response_content_type(info.content_type)
    headers = {
        "Content-Type": content_type,
        "Content-Length": str(info.size),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    if filename is not None:
        headers["Content-Disposition"] = attachment(filename)
    elif not served_inline(content_type):
        headers["Content-Disposition"] = attachment(cleaned.rsplit("/", 1)[-1])
    if request.method == "HEAD":
        return Response(headers=headers)
    return StreamingResponse(disk.stream(cleaned), headers=headers)


class _TooLarge(Exception):
    pass


async def _upload(disk: LocalDisk, cleaned: str, request: Request, *, content_type: str, max_bytes: str) -> Response:
    limit = int(max_bytes)  # signed by this app, so a positive integer
    if request.headers.get("content-type") != content_type:
        return _error(400, "bad_request", "The upload's Content-Type must be the one the link was made for")
    declared = request.headers.get("content-length", "")
    if _DIGITS.fullmatch(declared) and int(declared) > limit:
        return _too_large(limit)

    async def body() -> AsyncIterator[bytes]:
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > limit:
                raise _TooLarge
            if chunk:
                yield chunk

    try:
        await disk.put(cleaned, body(), content_type=content_type)
    except _TooLarge:
        return _too_large(limit)
    except ValueError:  # the path resolves outside the disk (a symlink)
        return _forbidden()
    except (IsADirectoryError, NotADirectoryError, FileExistsError):  # a folder, or a file where a folder must be
        return _error(409, "conflict", "Another file or folder is in the way of this upload")
    except ClientDisconnect:
        return _error(400, "bad_request", "The upload ended before its body was complete")
    return Response(status_code=200)


def _too_large(limit: int) -> Response:
    return _error(413, "too_large", f"The upload is larger than this link allows ({limit} bytes)")
