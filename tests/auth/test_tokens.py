"""Passwords, access tokens, opaque tokens and API key material."""

import hashlib
import hmac
import time

import jwt
import pytest

from bast.auth import (
    decode_access_token,
    hash_password,
    hash_token,
    issue_access_token,
    new_api_key,
    new_opaque_token,
    parse_api_key,
    verify_password,
)
from bast.errors import Unauthenticated
from bast.settings import Settings


def _key(settings: Settings) -> bytes:
    """The key access tokens are signed with: derived from APP_KEY for "bast.auth"."""
    assert settings.app_key is not None
    return hmac.new(settings.app_key.get_secret_value().encode(), b"bast.auth", hashlib.sha256).digest()


def test_access_token_roundtrip() -> None:
    token = issue_access_token(42)
    assert decode_access_token(token) == 42


def test_access_token_claims(settings: Settings) -> None:
    token = issue_access_token(7)
    claims = jwt.decode(token, _key(settings), algorithms=["HS256"])
    assert claims["sub"] == "7"
    assert claims["typ"] == "access"
    assert claims["exp"] - claims["iat"] == settings.access_token_ttl
    assert jwt.get_unverified_header(token)["alg"] == "HS256"


def test_expired_token_unauthenticated() -> None:
    token = issue_access_token(42, ttl=-1)
    with pytest.raises(Unauthenticated):
        decode_access_token(token)


def test_tampered_token_unauthenticated() -> None:
    token = issue_access_token(42)
    header, payload, signature = token.split(".")
    flipped = signature[:-2] + ("AA" if signature[-2:] != "AA" else "BB")
    with pytest.raises(Unauthenticated):
        decode_access_token(f"{header}.{payload}.{flipped}")


def test_token_signed_with_other_key_unauthenticated() -> None:
    now = int(time.time())
    token = jwt.encode(
        {"sub": "42", "iat": now, "exp": now + 60, "typ": "access"}, "another-secret-key-at-least-32-bytes-long", algorithm="HS256"
    )
    with pytest.raises(Unauthenticated):
        decode_access_token(token)


def test_alg_none_rejected() -> None:
    now = int(time.time())
    token = jwt.encode({"sub": "42", "iat": now, "exp": now + 60, "typ": "access"}, None, algorithm="none")
    with pytest.raises(Unauthenticated):
        decode_access_token(token)


def test_other_hmac_alg_rejected(settings: Settings) -> None:
    now = int(time.time())
    secret = _key(settings).ljust(64, b"x")
    token = jwt.encode({"sub": "42", "iat": now, "exp": now + 60, "typ": "access"}, secret, algorithm="HS512")
    with pytest.raises(Unauthenticated):
        decode_access_token(token)


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "42", "iat": 0, "exp": 0, "typ": "refresh"},  # wrong typ
        {"sub": "42", "iat": 0, "exp": 0},  # no typ
        {"iat": 0, "exp": 0, "typ": "access"},  # no sub
        {"sub": "42", "exp": 0, "typ": "access"},  # no iat
        {"sub": "42", "iat": 0, "typ": "access"},  # no exp
        {"sub": "abc", "iat": 0, "exp": 0, "typ": "access"},  # non-integer sub
        {"sub": "007", "iat": 0, "exp": 0, "typ": "access"},  # non-canonical sub
        {"sub": "-1", "iat": 0, "exp": 0, "typ": "access"},  # negative sub
    ],
)
def test_bad_claims_unauthenticated(settings: Settings, claims: dict[str, object]) -> None:
    now = int(time.time())
    payload = {k: (now if k == "iat" else now + 60 if k == "exp" else v) for k, v in claims.items()}
    token = jwt.encode(payload, _key(settings), algorithm="HS256")
    with pytest.raises(Unauthenticated):
        decode_access_token(token)


@pytest.mark.parametrize("token", ["", "garbage", "a.b.c"])
def test_garbage_token_unauthenticated(token: str) -> None:
    with pytest.raises(Unauthenticated):
        decode_access_token(token)


def test_password_hash_and_verify() -> None:
    hashed = hash_password("correct horse")
    assert hashed != "correct horse"
    assert hashed.startswith("$argon2")
    assert verify_password("correct horse", hashed)
    assert not verify_password("wrong horse", hashed)


@pytest.mark.parametrize(
    "bad_hash", ["", "not-a-hash", "$argon2id$v=19$m=1,t=1,p=1$xx$yy", "é$argon2", "$argon2id$v=19$m=65536,t=3,p=4$é$é"]
)
def test_verify_password_never_raises_on_malformed_hash(bad_hash: str) -> None:
    assert verify_password("anything", bad_hash) is False


def test_opaque_token_is_random_and_hash_matches() -> None:
    plain, digest = new_opaque_token()
    other, _ = new_opaque_token()
    assert plain != other
    assert len(plain) >= 40
    assert digest == hashlib.sha256(plain.encode()).hexdigest() == hash_token(plain)


def test_api_key_format_and_parse() -> None:
    plain, prefix, secret_hash = new_api_key()
    head, key_prefix, secret = plain.split("_")
    assert head == "bast"
    assert key_prefix == prefix
    assert len(prefix) == 8 and len(secret) == 32
    assert prefix.isalnum() and secret.isalnum()
    assert secret_hash == hash_token(plain)
    assert parse_api_key(plain) == prefix


@pytest.mark.parametrize(
    "value",
    [
        "",
        "bast",
        "bast_abc_def",
        "nope_abcdefgh_" + "a" * 32,
        "bast_abcdefgh_" + "a" * 31,
        "bast_abcdefg_" + "a" * 32,
        "bast_abcdefgh_" + "a" * 32 + "_x",
        "bast_abcd-fgh_" + "a" * 32,
    ],
)
def test_parse_api_key_rejects_malformed(value: str) -> None:
    assert parse_api_key(value) is None


def test_an_access_token_without_a_session_generation_is_refused() -> None:
    """A token issued before session generations (no `gen` claim), or with a malformed one, is refused."""
    import time as _time

    import jwt as _jwt

    from bast.auth.tokens import AUTH_KEY_LABEL, decode_access_claims
    from bast.keys import derived_key

    key = derived_key(AUTH_KEY_LABEL)
    assert key is not None
    now = int(_time.time())
    for extra in ({}, {"gen": "1"}, {"gen": -1}, {"gen": True}):
        token = _jwt.encode(  # pyright: ignore[reportUnknownMemberType]
            {"sub": "42", "iat": now, "exp": now + 60, "typ": "access", **extra}, key, algorithm="HS256"
        )
        with pytest.raises(Unauthenticated):
            decode_access_claims(token)
    good = _jwt.encode(  # pyright: ignore[reportUnknownMemberType]
        {"sub": "42", "iat": now, "exp": now + 60, "typ": "access", "gen": 2}, key, algorithm="HS256"
    )
    assert decode_access_claims(good) == (42, 2)


def test_an_access_token_has_exactly_todays_claims_without_public_ids(settings: Settings) -> None:
    claims = jwt.decode(issue_access_token(7), _key(settings), algorithms=["HS256"])
    assert set(claims) == {"sub", "iat", "exp", "typ", "gen"}


def test_a_public_id_token_is_refused_without_public_ids(settings: Settings) -> None:
    now = int(time.time())
    claims = {"sub": "7", "iat": now, "exp": now + 60, "typ": "access", "gen": 0, "sk": "public"}
    token = jwt.encode(claims, _key(settings), algorithm="HS256")
    with pytest.raises(Unauthenticated, match="^Invalid or expired access token$"):
        decode_access_token(token)


def test_issuing_a_public_id_without_public_ids_is_a_configuration_error() -> None:
    from uuid import UUID

    from bast.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="public id"):
        issue_access_token(UUID("0b6d1c1e-8f9a-4c55-9a43-2f1d7f0e5a10"))


def test_issuing_a_bool_is_a_configuration_error() -> None:
    from bast.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="^An access token names a user by an id, not a bool$"):
        issue_access_token(True)


# --- the session id (`sid`, 17tnw2bv5tg) -----------------------------------------------------------


def _signed(settings: Settings, **extra: object) -> str:
    now = int(time.time())
    claims = {"sub": "7", "iat": now, "exp": now + 60, "typ": "access", "gen": 0, **extra}
    return jwt.encode(claims, _key(settings), algorithm="HS256")


def test_a_token_issued_with_a_session_carries_it_as_sid(settings: Settings) -> None:
    from bast.auth.tokens import decode_access_session, new_session_id

    session = new_session_id()
    token = issue_access_token(7, generation=3, session=session)
    assert jwt.decode(token, _key(settings), algorithms=["HS256"])["sid"] == session
    assert decode_access_session(token) == (7, 3, session)


def test_a_token_issued_without_a_session_has_no_sid(settings: Settings) -> None:
    from bast.auth.tokens import decode_access_session

    token = issue_access_token(7, generation=3)
    assert "sid" not in jwt.decode(token, _key(settings), algorithms=["HS256"])
    assert decode_access_session(token) == (7, 3, None)


def test_decode_access_claims_keeps_its_two_values_with_a_session() -> None:
    from bast.auth.tokens import decode_access_claims, new_session_id

    assert decode_access_claims(issue_access_token(7, generation=1, session=new_session_id())) == (7, 1)


def test_session_ids_are_random_url_safe_and_22_characters() -> None:
    import re

    from bast.auth.tokens import new_session_id

    sessions = {new_session_id() for _ in range(50)}
    assert len(sessions) == 50
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{22}", session) for session in sessions)


@pytest.mark.parametrize("sid", [1, True, None, "", "short", "a" * 33, "bad sid with spaces!", ["x" * 22]])
def test_a_malformed_sid_is_refused(settings: Settings, sid: object) -> None:
    from bast.auth.tokens import decode_access_session

    token = _signed(settings, sid=sid)
    with pytest.raises(Unauthenticated, match="^Invalid or expired access token$"):
        decode_access_session(token)
    with pytest.raises(Unauthenticated, match="^Invalid or expired access token$"):
        decode_access_token(token)


def test_a_malformed_sid_is_refused_not_called_expired(settings: Settings) -> None:
    now = int(time.time())
    claims = {"sub": "7", "iat": now - 120, "exp": now - 60, "typ": "access", "gen": 0, "sid": "no good"}
    token = jwt.encode(claims, _key(settings), algorithm="HS256")
    with pytest.raises(Unauthenticated, match="^Invalid or expired access token$") as refused:
        decode_access_token(token)
    assert type(refused.value) is Unauthenticated


@pytest.mark.parametrize("session", ["", "short", "a" * 33, "has a space in it......"])
def test_issuing_a_malformed_session_is_a_configuration_error(session: str) -> None:
    from bast.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="session id"):
        issue_access_token(7, session=session)
