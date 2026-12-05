"""Signing for links a disk serves itself (the local disk): HMAC-SHA256, compared in constant time.

A signature covers the HTTP method, the disk's name, the cleaned storage path, the expiry (Unix
seconds) and the link's extra parameters (`filename` for a download; `content_type` and `max_bytes`
for an upload), encoded together as one JSON array, so no field can be shifted into another and a
link for one path, method or disk is invalid for any other. It is base64url without padding.

The key is derived from APP_KEY with the label "bast.storage" (`storage_key`). Links are signed with
that key only; during a rotation they are also verified against the keys derived from APP_KEY_NEXT and
APP_KEY_PREVIOUS (`storage_keys`), so outstanding links stay valid until the old key is dropped. Signatures are never logged or put in an error.
"""

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Final

KEY_LABEL: Final = b"bast.storage"
_VERSION: Final = "bast.storage.v1"


def storage_key() -> bytes | None:
    """The link-signing key derived from APP_KEY; None without an APP_KEY of at least 32 bytes."""
    from bast.keys import derived_key

    return derived_key(KEY_LABEL)


def storage_keys() -> tuple[bytes, ...]:
    """Every key a link may be verified with, current first (see `bast.keys.candidate_keys`); empty
    without a usable APP_KEY. Sign with `storage_key()` only."""
    from bast.keys import candidate_keys

    return candidate_keys(KEY_LABEL)


def _message(method: str, disk: str, path: str, expires: int, extra: Mapping[str, str]) -> bytes:
    fields = [_VERSION, method, disk, path, expires, sorted(extra.items())]
    return json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass")


def sign_link(key: bytes, *, method: str, disk: str, path: str, expires: int, extra: Mapping[str, str]) -> str:
    """The signature for a link (see the module docstring)."""
    digest = hmac.new(key, _message(method, disk, path, expires, extra), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def verify_link(
    key: bytes, signature: str, *, method: str, disk: str, path: str, expires: int, extra: Mapping[str, str]
) -> bool:
    """Whether `signature` is the signature for these fields, compared in constant time. Expiry is the
    caller's check."""
    expected = sign_link(key, method=method, disk=disk, path=path, expires=expires, extra=extra)
    try:
        given = signature.encode("ascii")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(expected.encode("ascii"), given)
