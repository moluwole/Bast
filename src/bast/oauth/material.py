"""Token material for MCP clients' sign-in: access and refresh tokens, authorization codes, request keys.

Access and refresh tokens are `bast_oat_<prefix8>_<secret32>` and `bast_ort_<prefix8>_<secret32>`: the prefix
finds the row, the sha256 hex of the whole token is what is stored. Their heads differ from each other's and
from an API key's (`bast_<prefix8>_<secret32>`), so a token of one kind never parses as another.
"""

import re
import secrets
import string
from typing import Final

from bast.auth.tokens import hash_token

PREFIX_LENGTH: Final = 8
SECRET_LENGTH: Final = 32
ACCESS_HEAD: Final = "bast_oat"
REFRESH_HEAD: Final = "bast_ort"
# No `_` in the alphabet, so a token splits unambiguously.
_ALPHABET: Final = string.ascii_letters + string.digits
_ACCESS_RE: Final = re.compile(rf"{ACCESS_HEAD}_([A-Za-z0-9]{{{PREFIX_LENGTH}}})_[A-Za-z0-9]{{{SECRET_LENGTH}}}")
_REFRESH_RE: Final = re.compile(rf"{REFRESH_HEAD}_([A-Za-z0-9]{{{PREFIX_LENGTH}}})_[A-Za-z0-9]{{{SECRET_LENGTH}}}")


def _new(head: str) -> tuple[str, str, str]:
    prefix = "".join(secrets.choice(_ALPHABET) for _ in range(PREFIX_LENGTH))
    secret = "".join(secrets.choice(_ALPHABET) for _ in range(SECRET_LENGTH))
    plaintext = f"{head}_{prefix}_{secret}"
    return plaintext, prefix, hash_token(plaintext)


def new_access_token() -> tuple[str, str, str]:
    """A fresh access token: (plaintext, prefix, sha256 hex of the plaintext)."""
    return _new(ACCESS_HEAD)


def new_refresh_token() -> tuple[str, str, str]:
    """A fresh refresh token: (plaintext, prefix, sha256 hex of the plaintext)."""
    return _new(REFRESH_HEAD)


def parse_access_token(value: str) -> str | None:
    """The prefix of a well-formed access token, or None."""
    match = _ACCESS_RE.fullmatch(value)
    return match.group(1) if match else None


def parse_refresh_token(value: str) -> str | None:
    """The prefix of a well-formed refresh token, or None."""
    match = _REFRESH_RE.fullmatch(value)
    return match.group(1) if match else None


def new_code() -> tuple[str, str]:
    """A fresh authorization code: (plaintext, sha256 hex). Only the hash is stored."""
    code = secrets.token_urlsafe(32)
    return code, hash_token(code)


def new_request_key() -> str:
    """A fresh id for a pending client request: unguessable, as it travels in the consent URL."""
    return secrets.token_urlsafe(32)
