"""Access tokens (HS256 JWT), opaque tokens and API key material."""

import hashlib
import math
import re
import secrets
import string
import time
from typing import Any, Final

import jwt

from bast.errors import ConfigurationError, CredentialExpired, Unauthenticated
from bast.keys import candidate_keys, derived_key
from bast.settings import get_settings

ALGORITHM: Final = "HS256"
ACCESS_TOKEN_TYPE: Final = "access"

API_KEY_HEAD: Final = "bast"
API_KEY_PREFIX_LENGTH: Final = 8
API_KEY_SECRET_LENGTH: Final = 32
# No `_`, so `bast_<prefix>_<secret>` splits unambiguously.
_API_KEY_ALPHABET: Final = string.ascii_letters + string.digits
_API_KEY_RE: Final = re.compile(
    rf"{API_KEY_HEAD}_([A-Za-z0-9]{{{API_KEY_PREFIX_LENGTH}}})_[A-Za-z0-9]{{{API_KEY_SECRET_LENGTH}}}"
)
_USER_ID_RE: Final = re.compile(r"[1-9][0-9]{0,17}")


AUTH_KEY_LABEL: Final = b"bast.auth"
"""The label the access token key is derived under (see `bast.keys`)."""


def _signing_key() -> bytes:
    key = derived_key(AUTH_KEY_LABEL)
    if key is None:
        raise ConfigurationError("APP_KEY is not set: it signs access tokens")
    return key


GENERATION_CLAIM: Final = "gen"
"""The access token claim holding the user's `session_generation` when it was issued."""


def issue_access_token(user_id: int, *, generation: int = 0, ttl: int | None = None) -> str:
    """A signed access token for `user_id` in session generation `generation`, valid for `ttl` seconds
    (default `settings.access_token_ttl`)."""
    settings = get_settings()
    now = int(time.time())
    lifetime = settings.access_token_ttl if ttl is None else ttl
    claims = {
        "sub": str(user_id),
        "iat": now,
        "exp": now + lifetime,
        "typ": ACCESS_TOKEN_TYPE,
        GENERATION_CLAIM: generation,
    }
    # PyJWT types its key with optional `cryptography` key classes, unknown when that is not installed.
    return jwt.encode(  # pyright: ignore[reportUnknownMemberType]
        claims, _signing_key(), algorithm=ALGORITHM
    )


def decode_access_token(token: str) -> int:
    """The user id of a valid access token; `Unauthenticated` for anything else.

    It checks the token alone (signature, expiry, form), not the account: not that the user still exists
    and is active, nor that the token is of the user's current session generation (a token issued before a
    password reset decodes fine). To authenticate a request, resolve its caller instead
    (`bast.auth.resolve_request`, or the doors' caller steps), which checks both in the same query."""
    return decode_access_claims(token)[0]


def access_token_expiry(token: str) -> int | None:
    """When the access token `token` expires (its `exp`, Unix seconds; a finite float floored to whole seconds),
    read without checking it: only for a token a caller step has already accepted. None when it has no readable
    `exp` (missing, a bool, a non-finite float, anything not a number)."""
    try:
        claims = jwt.decode(  # pyright: ignore[reportUnknownMemberType]
            token, options={"verify_signature": False, "verify_exp": False}
        )
    except jwt.PyJWTError:
        return None
    exp = claims.get("exp")
    if isinstance(exp, bool):
        return None
    if isinstance(exp, int):
        return exp
    if isinstance(exp, float) and math.isfinite(exp):
        return math.floor(exp)
    return None


def decode_access_claims(token: str) -> tuple[int, int]:
    """(user id, session generation) of a valid access token; `Unauthenticated` for anything else (a token
    without a generation included: it was issued before generations, and is refused). Like
    `decode_access_token`, it does not look at the account: compare the generation with the user row's.

    A token valid in every other way (signature, `typ`, `sub`, generation, `iat`/`nbf`) whose `exp` has come
    (`<= now`, no leeway: an integer compared exactly, however large; a float only if finite, a non-finite one is
    invalid) is `CredentialExpired`: only a token Bast
    issued may be called expired, so it tells a caller nothing about a token they never held. Both refusals are
    raised outside any `except`."""
    keys = candidate_keys(AUTH_KEY_LABEL)
    if not keys:
        raise ConfigurationError("APP_KEY is not set: it signs access tokens")
    claims: dict[str, Any] | None = None
    for key in keys:
        try:
            claims = jwt.decode(  # pyright: ignore[reportUnknownMemberType]
                token,
                key,
                algorithms=[ALGORITHM],
                options={"require": ["exp", "iat", "sub", GENERATION_CLAIM], "verify_exp": False},
                leeway=0,
            )
            break
        except jwt.InvalidSignatureError:
            continue  # signed by another key: try the next; any other failure is final
        except jwt.PyJWTError:
            break  # refused below, outside the `except`: no __context__ (the error may quote the token's parts)
    if claims is None:
        raise Unauthenticated("Invalid or expired access token")
    sub = claims.get("sub")
    generation = claims.get(GENERATION_CLAIM)
    if (
        claims.get("typ") != ACCESS_TOKEN_TYPE
        or not isinstance(sub, str)
        or not _USER_ID_RE.fullmatch(sub)
        or type(generation) is not int
        or generation < 0
    ):
        raise Unauthenticated("Invalid or expired access token")
    exp = claims.get("exp")
    # Python's JSON parser reads bare NaN and Infinity as floats: a non-finite `exp` is invalid, never expired.
    # An integer is compared exactly (`math.isfinite` would raise on one too large for a float: never a 500).
    if isinstance(exp, bool) or not isinstance(exp, int | float) or (isinstance(exp, float) and not math.isfinite(exp)):
        raise Unauthenticated("Invalid or expired access token")
    if exp <= time.time():
        raise CredentialExpired()
    return int(sub), generation


def hash_token(token: str) -> str:
    """The sha256 hex digest stored in place of an opaque token or API key."""
    return hashlib.sha256(token.encode()).hexdigest()


def new_opaque_token() -> tuple[str, str]:
    """A fresh random token for refresh/reset/invite links: (plaintext, sha256 hex)."""
    token = secrets.token_urlsafe(32)
    return token, hash_token(token)


def new_api_key() -> tuple[str, str, str]:
    """A fresh API key: (plaintext `bast_<prefix8>_<secret32>`, prefix, sha256 hex of the plaintext).

    Show the plaintext once; store only the prefix and the hash.
    """
    prefix = "".join(secrets.choice(_API_KEY_ALPHABET) for _ in range(API_KEY_PREFIX_LENGTH))
    secret = "".join(secrets.choice(_API_KEY_ALPHABET) for _ in range(API_KEY_SECRET_LENGTH))
    plaintext = f"{API_KEY_HEAD}_{prefix}_{secret}"
    return plaintext, prefix, hash_token(plaintext)


def parse_api_key(value: str) -> str | None:
    """The prefix of a well-formed API key, or None."""
    match = _API_KEY_RE.fullmatch(value)
    return match.group(1) if match else None
