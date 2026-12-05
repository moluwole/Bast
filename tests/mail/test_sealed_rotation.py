"""Queued mail across an APP_KEY rotation: any configured key opens it, only APP_KEY seals, and an
operator can open it with an old key typed by hand."""

import pytest
from pydantic import SecretStr

from bast.mail.sealed import mail_key_from, reseal, seal, unseal
from bast.settings import configure_settings, get_settings

A = "the-old-mail-key-at-least-32-bytes-long!!"
B = "the-new-mail-key-at-least-32-bytes-long!!"
C = "a-staged-mail-key-at-least-32-bytes-long"
DATA = {"to": "a@example.com", "body": "reset token 123"}


def use_keys(app_key: str, *, next_key: str | None = None, previous: str | None = None) -> None:
    configure_settings(
        get_settings().model_copy(
            update={
                "app_key": SecretStr(app_key),
                "app_key_next": None if next_key is None else SecretStr(next_key),
                "app_key_previous": None if previous is None else SecretStr(previous),
            }
        )
    )


def test_sealed_with_previous_key_opens() -> None:
    use_keys(A)
    sealed = seal(DATA)
    use_keys(B, previous=A)
    assert unseal(sealed) == DATA


def test_sealed_with_next_key_opens() -> None:
    use_keys(C)
    sealed = seal(DATA)
    use_keys(A, next_key=C)
    assert unseal(sealed) == DATA


def test_refused_after_key_dropped() -> None:
    use_keys(A)
    sealed = seal(DATA)
    use_keys(B)
    with pytest.raises(ValueError, match="does not decrypt") as caught:
        unseal(sealed)
    assert sealed not in str(caught.value)


def test_reseal_moves_to_current_key() -> None:
    use_keys(A)
    sealed = seal(DATA)
    use_keys(B, previous=A)
    moved = reseal(sealed)
    assert moved != sealed
    assert unseal(moved, keys=[mail_key_from(B)]) == DATA
    use_keys(B)
    assert unseal(moved) == DATA


def test_seal_uses_the_current_key_only() -> None:
    use_keys(B, next_key=C, previous=A)
    sealed = seal(DATA)
    for other in (A, C):
        with pytest.raises(ValueError):
            unseal(sealed, keys=[mail_key_from(other)])
    assert unseal(sealed, keys=[mail_key_from(B)]) == DATA


def test_unseal_with_explicit_old_key() -> None:
    use_keys(A)
    sealed = seal(DATA)
    use_keys(B)
    assert unseal(sealed, keys=[mail_key_from(A)]) == DATA
    assert reseal(sealed, keys=[mail_key_from(A)]) != sealed


def test_explicit_keys_replace_the_configured_ones() -> None:
    use_keys(A)
    sealed = seal(DATA)
    use_keys(A, previous=B)
    with pytest.raises(ValueError, match="does not decrypt"):
        unseal(sealed, keys=[mail_key_from(B)])


def test_mail_key_from_is_the_derived_key() -> None:
    use_keys(A)
    sealed = seal(DATA)
    assert unseal(sealed, keys=[mail_key_from(A)]) == DATA


def test_mail_key_from_refuses_a_short_key_without_quoting_it() -> None:
    with pytest.raises(ValueError) as caught:
        mail_key_from("short-secret")
    assert "short-secret" not in str(caught.value)
