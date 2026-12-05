"""Access tokens are signed with a key derived for "bast.auth" and verified against every candidate key."""

import hashlib
import hmac
from typing import Any

import jwt
import pytest
from pydantic import SecretStr

from bast.auth.tokens import decode_access_claims, issue_access_token
from bast.errors import ConfigurationError, Unauthenticated
from bast.settings import Settings, configure_settings

A = "key-a-for-rotation-tests-at-least-32-bytes"
B = "key-b-for-rotation-tests-at-least-32-bytes"
N = "key-n-for-rotation-tests-at-least-32-bytes"


def _use(app_key: str, *, next_key: str | None = None, previous: str | None = None) -> None:
    configure_settings(
        Settings(
            database_url="sqlite+aiosqlite://",
            app_key=SecretStr(app_key),
            app_key_next=None if next_key is None else SecretStr(next_key),
            app_key_previous=None if previous is None else SecretStr(previous),
        )
    )


def _auth_key(secret: str) -> bytes:
    return hmac.new(secret.encode(), b"bast.auth", hashlib.sha256).digest()


def test_token_signed_with_derived_auth_key() -> None:
    _use(A)
    token = issue_access_token(1)
    assert jwt.decode(token, _auth_key(A), algorithms=["HS256"])["sub"] == "1"
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(token, A, algorithms=["HS256"])


def test_token_from_previous_key_accepted() -> None:
    _use(A)
    token = issue_access_token(1)
    _use(B, previous=A)
    assert decode_access_claims(token) == (1, 0)


def test_token_from_next_key_accepted() -> None:
    _use(N)
    token = issue_access_token(1)
    _use(A, next_key=N)
    assert decode_access_claims(token) == (1, 0)


def test_token_refused_after_key_dropped() -> None:
    _use(A)
    token = issue_access_token(1)
    _use(B)
    with pytest.raises(Unauthenticated):
        decode_access_claims(token)


def test_expired_token_not_retried_with_other_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(A, next_key=N, previous=B)
    token = issue_access_token(1, ttl=-1)
    calls = 0
    real = jwt.decode

    def spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(jwt, "decode", spy)
    with pytest.raises(Unauthenticated):
        decode_access_claims(token)
    assert calls == 1


def test_decoding_without_app_key_is_a_configuration_error() -> None:
    _use(A)
    token = issue_access_token(1)
    configure_settings(Settings(database_url="sqlite+aiosqlite://", app_key=None))
    with pytest.raises(ConfigurationError, match="APP_KEY is not set"):
        decode_access_claims(token)
