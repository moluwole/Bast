"""The keyring: APP_KEY signs, APP_KEY_NEXT and APP_KEY_PREVIOUS only verify, and bad keys are refused by position."""

import hashlib
import hmac
from pathlib import Path

import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast.errors import ConfigurationError
from bast.keys import candidate_keys, check_keys, derived_key, previous_keys
from bast.settings import configure_settings

A = "a" * 32
N = "n" * 32
P1 = "p" * 32
P2 = "q" * 33


def h(key: str, label: bytes = b"x") -> bytes:
    return hmac.new(key.encode(), label, hashlib.sha256).digest()


def make(app_key: str | None = A, next_key: str | None = None, previous: str | None = None) -> Settings:
    s = Settings(
        app_key=SecretStr(app_key) if app_key is not None else None,
        app_key_next=SecretStr(next_key) if next_key is not None else None,
        app_key_previous=SecretStr(previous) if previous is not None else None,
    )
    configure_settings(s)
    return s


def test_candidates_order_current_next_previous() -> None:
    make(A, N, f"{P1},{P2}")
    assert candidate_keys(b"x") == (h(A), h(N), h(P1), h(P2))
    assert derived_key(b"x") == h(A)


def test_no_app_key_means_no_candidates() -> None:
    make(None)
    assert candidate_keys(b"x") == ()
    assert derived_key(b"x") is None


def test_previous_keys_are_trimmed_and_empty_entries_ignored() -> None:
    s = make(A, None, f" {P1} , {P2} ,")
    assert previous_keys(s) == (P1, P2)


def test_check_keys_refuses_short_previous() -> None:
    s = make(A, None, f"{P1},short")
    with pytest.raises(ConfigurationError, match="APP_KEY_PREVIOUS entry 2") as raised:
        check_keys(s)
    assert "32 bytes" in str(raised.value)
    assert "short" not in str(raised.value)


def test_check_keys_refuses_short_next() -> None:
    s = make(A, "short-next")
    with pytest.raises(ConfigurationError, match="APP_KEY_NEXT.*32 bytes"):
        check_keys(s)


@pytest.mark.parametrize(
    ("next_key", "previous", "naming"),
    [
        (A, None, "APP_KEY_NEXT"),
        (None, A, "APP_KEY_PREVIOUS entry 1"),
        (None, f"{P1},{P1}", "APP_KEY_PREVIOUS entry 2"),
        (N, N, "APP_KEY_PREVIOUS entry 1"),
    ],
)
def test_check_keys_refuses_duplicates(next_key: str | None, previous: str | None, naming: str) -> None:
    s = make(A, next_key, previous)
    with pytest.raises(ConfigurationError, match=naming):
        check_keys(s)


def test_check_keys_refuses_extra_keys_without_app_key() -> None:
    with pytest.raises(ConfigurationError, match="APP_KEY"):
        check_keys(make(None, N))
    with pytest.raises(ConfigurationError, match="APP_KEY"):
        check_keys(make(None, None, P1))


def test_check_keys_accepts_valid_config() -> None:
    check_keys(make(A, N, f"{P1},{P2}"))


def test_check_keys_accepts_no_extras() -> None:
    check_keys(make(A))
    check_keys(make(None))


def test_check_keys_never_prints_keys() -> None:
    cases = [
        (make(A, None, f"{P1},short"), (A, P1, "short")),
        (make(A, "short-next"), (A, "short-next")),
        (make(A, A), (A,)),
        (make(A, None, A), (A,)),
        (make(A, None, f"{P1},{P1}"), (A, P1)),
        (make(A, N, N), (A, N)),
        (make(None, N, P2), (N, P2)),
    ]
    for s, secrets in cases:
        with pytest.raises(ConfigurationError) as raised:
            check_keys(s)
        for secret in secrets:
            assert secret not in str(raised.value)


def test_short_extras_do_not_suggest_generating_a_key() -> None:
    with pytest.raises(ConfigurationError) as raised:
        check_keys(make(A, "short-next"))
    assert "generate:key" not in str(raised.value)


def test_derived_key_is_none_for_a_short_app_key() -> None:
    make("short")
    assert derived_key(b"x") is None
    assert candidate_keys(b"x") == ()


def test_candidate_keys_drops_short_extras_and_strips_next() -> None:
    make(A, f"  {N}  ", f"short,{P1}")
    assert candidate_keys(b"x") == (h(A), h(N), h(P1))


def test_blank_next_is_treated_as_unset() -> None:
    s = make(A, "   ")
    check_keys(s)
    assert candidate_keys(b"x") == (h(A),)


def test_settings_repr_hides_the_extra_keys() -> None:
    assert N not in repr(make(A, N, P1))
    assert P1 not in repr(make(A, N, P1))


def test_app_startup_runs_check_keys() -> None:
    s = Settings(app_key=SecretStr(A), app_key_previous=SecretStr("short"))
    with pytest.raises(ConfigurationError, match="APP_KEY_PREVIOUS entry 1"):
        Bast(features=[], settings=s)


def test_key_from_derives_a_purpose_key_from_a_raw_key() -> None:
    from bast.keys import key_from

    assert key_from(P1, b"bast.mail") == h(P1, b"bast.mail")
    make(A)
    assert key_from(A, b"x") == derived_key(b"x")


def test_key_from_refuses_a_short_key_without_quoting_it() -> None:
    from bast.keys import key_from

    with pytest.raises(ValueError, match="at least 32 bytes") as raised:
        key_from("short-secret", b"bast.mail")
    assert "short-secret" not in str(raised.value)


def test_mail_key_from_and_the_scheduler_use_the_keyring() -> None:
    from bast import keys
    from bast.jobs import scheduler
    from bast.mail.sealed import KEY_LABEL, mail_key_from

    assert mail_key_from(P1) == keys.key_from(P1, KEY_LABEL)
    assert scheduler.derived_key is keys.derived_key
    source = Path(scheduler.__file__).read_text()
    assert "from bast.keys import" in source and "from bast.jobs.envelope import derived_key" not in source
