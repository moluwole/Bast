"""Access tokens (HS256 JWT), opaque tokens and API key material."""

import hashlib
import math
import re
import secrets
import string
import time
from typing import Any, Final
from uuid import UUID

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

PUBLIC_SUBJECT_CLAIM: Final = "sk"
"""The access token claim saying its `sub` is the user's public id: `"public"`, only on such a token. It keeps a
public id that looks like a primary key (a slug of digits) from ever being read as one, and the reverse, when an app
turns public ids on or off."""
PUBLIC_SUBJECT: Final = "public"

SESSION_CLAIM: Final = "sid"
"""The access token claim naming the sign-in it belongs to: the `session_id` of its refresh-token rows
(`RefreshToken.session_id`), kept by every rotation. The account check refuses a token whose session has no
unrevoked refresh token left (`Logout` ended it). A token without it (issued before the claim, or by
`issue_access_token` without `session`) has no session to end: it lives until it expires."""
_SESSION_RE: Final = re.compile(r"[A-Za-z0-9_-]{16,32}")


def new_session_id() -> str:
    """A fresh random session id for a new sign-in: 22 url-safe characters (128 bits). Not secret on its own: it
    names a session, and grants nothing without a signed access token."""
    return secrets.token_urlsafe(16)


def _user_public_id() -> str | None:
    """The field that is the User model's public id (the app's `public_ids`), or None."""
    from bast.models import registry

    user = registry.models.get("User")
    return None if user is None else user.__bast__.public_id


type AccessSubject = int | UUID | str
"""Who an access token is for: the user's primary key, or their public id (a `UUID`, or a str public id) when the
app's User model has one (`public_ids`)."""


def _access_claims(
    subject: AccessSubject, *, generation: int, now: int, lifetime: int, session: str | None
) -> dict[str, Any]:
    """Every claim of an access token, built here alone: `sub` (the subject as text), `iat`, `exp`, `typ`, `gen`,
    `sk` when `sub` is a public id, and `sid` when the token belongs to a session. A claim added later belongs here
    too."""
    claims: dict[str, Any] = {
        "sub": str(subject),
        "iat": now,
        "exp": now + lifetime,
        "typ": ACCESS_TOKEN_TYPE,
        GENERATION_CLAIM: generation,
    }
    if not isinstance(subject, int):
        claims[PUBLIC_SUBJECT_CLAIM] = PUBLIC_SUBJECT
    if session is not None:
        claims[SESSION_CLAIM] = session
    return claims


def _check_subject_kind(subject: AccessSubject) -> None:
    """`ConfigurationError` unless `subject` is the kind of id the app's tokens carry: a public id when User has
    one, else a primary key. Bast never issues a token it would refuse, nor one naming a primary key the app hides."""
    if isinstance(subject, bool):
        raise ConfigurationError("An access token names a user by an id, not a bool")
    public = _user_public_id()
    if isinstance(subject, int) and public is not None:
        raise ConfigurationError(
            f"User has a public id ({public!r}): an access token names the user by it, never by the primary key "
            "(use bast.auth.access_subject(user))"
        )
    if not isinstance(subject, int) and public is None:
        raise ConfigurationError("User has no public id: an access token names the user by the primary key")
    if not isinstance(subject, int):
        from bast.models import registry
        from bast.models.ids import parse_public_id

        if parse_public_id(registry.models["User"], str(subject)) is None:
            raise ConfigurationError(f"{subject!r} is not a User public id ({public!r}): no token is issued for it")


def access_subject(user: Any) -> AccessSubject:
    """The subject an access token names `user` by: their public id when the app's User model has one, else their
    primary key. A user whose public id is not set is a `ConfigurationError`: never the primary key instead."""
    public = _user_public_id()
    if public is None:
        return user.id
    value = getattr(user, public)
    if value is None:
        raise ConfigurationError(f"The user has no public id ({public!r}): an access token cannot name them")
    return value


def issue_access_token(
    subject: AccessSubject, *, generation: int = 0, ttl: int | None = None, session: str | None = None
) -> str:
    """A signed access token for the user `subject` in session generation `generation`, valid for `ttl` seconds
    (default `settings.access_token_ttl`).

    `subject` is the user's public id when the app's User model has one (`public_ids`), else the primary key:
    `access_subject(user)` gives the right one. The other kind is a `ConfigurationError`.

    `session` is the sign-in the token belongs to (`RefreshToken.session_id`): the token is refused once that session
    has no unrevoked refresh token (a `Logout`). Without it the token has no session: no logout can end it, only its
    expiry or a sign-out everywhere. A session that is not one `new_session_id` could make is a `ConfigurationError`."""
    _check_subject_kind(subject)
    if session is not None and not _valid_session(session):
        raise ConfigurationError("Not a session id: an access token's session is a RefreshToken.session_id")
    settings = get_settings()
    now = int(time.time())
    lifetime = settings.access_token_ttl if ttl is None else ttl
    claims = _access_claims(subject, generation=generation, now=now, lifetime=lifetime, session=session)
    # PyJWT types its key with optional `cryptography` key classes, unknown when that is not installed.
    return jwt.encode(  # pyright: ignore[reportUnknownMemberType]
        claims, _signing_key(), algorithm=ALGORITHM
    )


def decode_access_token(token: str) -> AccessSubject:
    """The user a valid access token names (its subject): their public id (a `UUID`, or a str public id) when the
    app's User model has one (`public_ids`), else their primary key; `Unauthenticated` for anything else, a token
    of the other kind included (every token issued before an app turned public ids on, or off).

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


def _valid_session(value: object) -> bool:
    return isinstance(value, str) and _SESSION_RE.fullmatch(value) is not None


def decode_access_claims(token: str) -> tuple[AccessSubject, int]:
    """(subject, session generation) of a valid access token; `Unauthenticated` for anything else (a token
    without a generation included: it was issued before generations, and is refused). The subject is the user's
    public id when the app's User model has one, else their primary key (`decode_access_token`); a token of the other
    kind is refused, before its expiry is looked at, so it is never called expired. Like
    `decode_access_token`, it does not look at the account: compare the generation with the user row's.

    A token valid in every other way (signature, `typ`, `sub`, generation, `iat`/`nbf`) whose `exp` has come
    (`<= now`, no leeway: an integer compared exactly, however large; a float only if finite, a non-finite one is
    invalid) is `CredentialExpired`: only a token Bast
    issued may be called expired, so it tells a caller nothing about a token they never held. Both refusals are
    raised outside any `except`."""
    subject, generation, _ = decode_access_session(token)
    return subject, generation


def decode_access_session(token: str) -> tuple[AccessSubject, int, str | None]:
    """`decode_access_claims`, with the token's session (`sid`; None for a token without one, which no logout ends).
    A `sid` that is not a session id is refused, as any malformed claim is, before expiry is looked at."""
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
    subject = _subject(claims, sub)
    if (
        subject is None
        or claims.get("typ") != ACCESS_TOKEN_TYPE
        or type(generation) is not int
        or generation < 0
        or (SESSION_CLAIM in claims and not _valid_session(claims[SESSION_CLAIM]))
    ):
        raise Unauthenticated("Invalid or expired access token")
    exp = claims.get("exp")
    # Python's JSON parser reads bare NaN and Infinity as floats: a non-finite `exp` is invalid, never expired.
    # An integer is compared exactly (`math.isfinite` would raise on one too large for a float: never a 500).
    if isinstance(exp, bool) or not isinstance(exp, int | float) or (isinstance(exp, float) and not math.isfinite(exp)):
        raise Unauthenticated("Invalid or expired access token")
    if exp <= time.time():
        raise CredentialExpired()
    session: str | None = claims.get(SESSION_CLAIM)
    return subject, generation, session


def _subject(claims: dict[str, Any], sub: object) -> AccessSubject | None:
    """The token's subject, read as the kind the app's tokens carry; None when it is not that kind. With a User
    public id, `sk` must say so and `sub` must be such an id; without one, there is no `sk` and `sub` is a primary
    key. So a token of the other kind (every token issued before an app turned public ids on, included) is refused."""
    if not isinstance(sub, str):
        return None
    public = _user_public_id()
    marked = PUBLIC_SUBJECT_CLAIM in claims
    if public is None:
        return int(sub) if not marked and _USER_ID_RE.fullmatch(sub) else None
    if claims.get(PUBLIC_SUBJECT_CLAIM) != PUBLIC_SUBJECT:
        return None
    from bast.models import registry
    from bast.models.ids import parse_public_id

    value: AccessSubject | None = parse_public_id(registry.models["User"], sub)
    return value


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
