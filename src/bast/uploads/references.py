"""Signed upload references: what an upload link hands back so an action can later accept the file.

A reference is `v1.<payload>.<signature>`: `payload` is the claim as JSON, `signature` an HMAC-SHA256
over `b"bast.uploads.v1." + payload`, both base64url without padding. The claim binds the disk, the
full disk path (organization prefix included), the organization, the actor, the content type, the
size limit and an expiry, so a reference made for one of them is no use for another.

The key is derived from APP_KEY with the label "bast.uploads" and follows the same rotation as storage
links: signed with APP_KEY only, verified against APP_KEY_NEXT and APP_KEY_PREVIOUS too.

The payload is signed, not encrypted: anyone holding a reference can read the path in it. Do not rely
on a reference to keep a path secret. A reference is not logged and never appears in an error.
"""

import base64
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from bast.errors import ConfigurationError

if TYPE_CHECKING:
    from bast._context import Actor

KEY_LABEL: Final = b"bast.uploads"
_VERSION: Final = "v1"
_DOMAIN: Final = b"bast.uploads.v1."
_B64URL: Final = re.compile(r"[A-Za-z0-9_-]+")


class InvalidReference(ValueError):
    """A reference that is malformed, forged or expired. The message never includes the reference."""


@dataclass(frozen=True)
class UploadClaim:
    """What a reference vouches for. `path` is the full disk path, organization prefix included."""

    disk: str
    path: str
    organization_id: int | None
    actor_type: str
    actor_id: str | None
    content_type: str
    max_bytes: int
    expires: int
    """Unix seconds."""


def claim_for(
    *,
    disk: str,
    path: str,
    organization_id: int | None,
    actor: "Actor",
    content_type: str,
    max_bytes: int,
    link_lifetime: int = 0,
) -> UploadClaim:
    """The claim of a reference for the file at `path` (the full disk path) on `disk`, made for
    `actor` in organization `organization_id`. It expires `UPLOAD_REFERENCE_LIFETIME` seconds from
    now, and never before its link does (`link_lifetime` seconds). The one place a claim is built:
    upload links (`DiskView.upload_link`) and `bast.testing.upload_reference` both use it."""
    from bast.settings import get_settings

    lifetime = max(get_settings().upload_reference_lifetime, link_lifetime)
    return UploadClaim(
        disk=disk,
        path=path,
        organization_id=organization_id,
        actor_type=actor.type,
        actor_id=actor.id,
        content_type=content_type,
        max_bytes=max_bytes,
        expires=int(time.time()) + lifetime,
    )


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    """The bytes of `text`, which must be their one canonical spelling: base64url, no padding, no
    other character (the decoder alone would skip stray characters and extra padding, so one token
    could be spelled many ways)."""
    if not _B64URL.fullmatch(text):
        raise InvalidReference("the upload reference is not valid")
    try:
        data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise InvalidReference("the upload reference is not valid") from None
    if _b64(data) != text:  # unused low bits set in the last character
        raise InvalidReference("the upload reference is not valid")
    return data


def _mac(key: bytes, payload: bytes) -> bytes:
    return hmac.new(key, _DOMAIN + payload, hashlib.sha256).digest()


def make_reference(claim: UploadClaim) -> str:
    """The signed reference for `claim`. ConfigurationError without a usable APP_KEY."""
    from bast.keys import derived_key

    key = derived_key(KEY_LABEL)
    if key is None:
        raise ConfigurationError("Upload references need APP_KEY of at least 32 bytes (run `panther generate:key`)")
    fields = [
        claim.disk,
        claim.path,
        claim.organization_id,
        claim.actor_type,
        claim.actor_id,
        claim.content_type,
        claim.max_bytes,
        claim.expires,
    ]
    payload = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass")
    return f"{_VERSION}.{_b64(payload)}.{_b64(_mac(key, payload))}"


def read_reference(token: str, *, now: int | None = None) -> UploadClaim:
    """The claim in `token`. InvalidReference on a bad format, a bad signature or an expired claim;
    `now` (Unix seconds) defaults to the clock."""
    from bast.keys import candidate_keys

    parts = token.split(".") if isinstance(token, str) else []  # pyright: ignore[reportUnnecessaryIsInstance]
    if len(parts) != 3 or parts[0] != _VERSION:
        raise InvalidReference("the upload reference is not valid")
    payload = _unb64(parts[1])
    given = _unb64(parts[2])
    # Try every key, without stopping at the first match, so timing does not tell which one signed.
    valid = False
    for key in candidate_keys(KEY_LABEL):
        if hmac.compare_digest(_mac(key, payload), given):
            valid = True
    if not valid:
        raise InvalidReference("the upload reference is not valid")
    claim = _claim(payload)
    if (time.time() if now is None else now) > claim.expires:
        raise InvalidReference("the upload reference has expired")
    return claim


def _claim(payload: bytes) -> UploadClaim:
    try:
        fields = json.loads(payload.decode("utf-8", "surrogatepass"))
        disk, path, org, actor_type, actor_id, content_type, max_bytes, expires = fields
    except (ValueError, TypeError):
        raise InvalidReference("the upload reference is not valid") from None
    if not (
        all(isinstance(v, str) for v in (disk, path, actor_type, content_type))
        and (org is None or type(org) is int)
        and (actor_id is None or isinstance(actor_id, str))
        and type(max_bytes) is int
        and type(expires) is int
    ):
        raise InvalidReference("the upload reference is not valid")
    return UploadClaim(disk, path, org, actor_type, actor_id, content_type, max_bytes, expires)
