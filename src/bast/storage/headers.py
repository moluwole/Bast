"""The response-header rules for serving a stored file safely: which types may be shown inline, the
normalised `Content-Type`, and the RFC 6266 `Content-Disposition` for a download filename. Shared by
the local disk's routes and the S3 disk's presigned links; imports no web framework or disk.
"""

import re
from typing import Final
from urllib.parse import quote

from bast.storage.base import check_content_type

INLINE_TYPES: Final = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "application/pdf", "text/plain"}
)
"""Media types served inline (besides every `audio/*` and `video/*`); everything else is an attachment."""
_INLINE_FAMILIES: Final = ("audio/", "video/")

_OCTET_STREAM: Final = "application/octet-stream"
CHARSETS: Final = frozenset({"utf-8", "us-ascii", "iso-8859-1", "utf-16", "utf-16le", "utf-16be"})
"""The charsets a `text/*` download is sent with; any other is dropped (no UTF-7 style tricks)."""
_FALLBACK_UNSAFE: Final = re.compile(r"[^A-Za-z0-9 !#$&'()+,.=@^_`{}~\[\]-]")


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
