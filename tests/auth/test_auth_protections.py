"""The sign-in protections start-up check (17tnw2bv6un): outside `APP_ENV=local` and `APP_ENV=test`, an app with
the `auth` feature refuses to start when email verification is `off`, the sign-in lockout is 0 or the sign-in cap
(`SESSION_MAX_AGE`) is unset, unless `AUTH_PROTECTIONS_OFF` names that setting. `APP_ENV` defaults to
`production`, so an app that never set it is held to the check."""

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from bast import Bast
from bast.errors import ConfigurationError
from bast.settings import Settings

KEY = SecretStr("protections-test-app-key-of-at-least-32-bytes")
FEATURES = ("database", "auth", "mail", "rate_limits")
ON: dict[str, Any] = {"email_verification": "required", "login_lockout_attempts": 5, "session_max_age": 86_400}
"""Every protection on."""
NAMES = ("EMAIL_VERIFICATION", "LOGIN_LOCKOUT_ATTEMPTS", "SESSION_MAX_AGE")


@pytest.fixture(autouse=True)
def _only_bast(fresh_process: None) -> Iterator[None]:
    """Only Bast's own actions, as a new process has them: the suite's other modules register theirs at import."""
    yield


def _settings(**values: Any) -> Settings:
    values.setdefault("app_env", "production")
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url="sqlite+aiosqlite://",
        app_key=KEY,
        mail_mailer="memory",
        rate_limit_store="memory",
        **values,
    )


def _start(settings: Settings, features: tuple[str, ...] = FEATURES) -> Bast:
    return Bast(modules=[], features=features, settings=settings)


def test_app_env_defaults_to_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    assert Settings(_env_file=None).app_env == "production"  # pyright: ignore[reportCallIssue]


def test_an_empty_app_env_reads_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", " ")
    assert Settings(_env_file=None).app_env == "production"  # pyright: ignore[reportCallIssue]


def test_app_env_is_read_trimmed_and_in_lower_case(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", " Local ")
    assert Settings(_env_file=None).app_env == "local"  # pyright: ignore[reportCallIssue]


def test_an_app_that_never_set_app_env_is_held_to_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url="sqlite+aiosqlite://",
        app_key=KEY,
        mail_mailer="memory",
        rate_limit_store="memory",
    )
    with pytest.raises(ConfigurationError, match="APP_ENV is 'production'"):
        _start(settings)


def test_production_with_every_protection_off_refuses_naming_each_setting() -> None:
    with pytest.raises(ConfigurationError) as raised:
        _start(_settings())
    message = str(raised.value)
    assert "EMAIL_VERIFICATION is 'off'" in message
    assert "LOGIN_LOCKOUT_ATTEMPTS is 0" in message
    assert "SESSION_MAX_AGE is unset" in message
    assert "AUTH_PROTECTIONS_OFF" in message  # the way past it, named


@pytest.mark.parametrize(
    ("off", "named"),
    [
        ({"email_verification": "off"}, "EMAIL_VERIFICATION"),
        ({"login_lockout_attempts": 0}, "LOGIN_LOCKOUT_ATTEMPTS"),
        ({"session_max_age": None}, "SESSION_MAX_AGE"),
    ],
)
def test_one_protection_off_refuses_naming_only_that_setting(off: dict[str, Any], named: str) -> None:
    with pytest.raises(ConfigurationError) as raised:
        _start(_settings(**{**ON, **off}))
    message = str(raised.value)
    assert f"{named} is" in message
    for other in NAMES:
        if other != named:
            assert f"{other} is" not in message


def test_staging_or_any_other_environment_is_held_to_the_check() -> None:
    with pytest.raises(ConfigurationError, match="APP_ENV is 'staging'"):
        _start(_settings(app_env="staging"))


def test_production_with_every_protection_on_starts() -> None:
    _start(_settings(**ON))


def test_optional_email_verification_passes() -> None:
    _start(_settings(**{**ON, "email_verification": "optional"}))


@pytest.mark.parametrize("environment", ["local", "test"])
def test_local_and_test_start_with_every_protection_off(environment: str) -> None:
    _start(_settings(app_env=environment), features=("database", "auth"))


def test_an_app_without_auth_is_not_checked() -> None:
    _start(_settings(), features=("database",))


@pytest.mark.parametrize(
    ("off", "named"),
    [
        ({"email_verification": "off"}, "EMAIL_VERIFICATION"),
        ({"login_lockout_attempts": 0}, "LOGIN_LOCKOUT_ATTEMPTS"),
        ({"session_max_age": None}, "SESSION_MAX_AGE"),
    ],
)
def test_naming_a_setting_in_auth_protections_off_lets_that_one_stay_off(off: dict[str, Any], named: str) -> None:
    _start(_settings(**{**ON, **off}, auth_protections_off=[named]))


def test_the_opt_out_covers_only_the_settings_it_names() -> None:
    with pytest.raises(ConfigurationError) as raised:
        _start(_settings(auth_protections_off=["SESSION_MAX_AGE"]))
    message = str(raised.value)
    assert "EMAIL_VERIFICATION is 'off'" in message
    assert "LOGIN_LOCKOUT_ATTEMPTS is 0" in message
    assert "SESSION_MAX_AGE is" not in message


def test_every_protection_opted_out_starts_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.auth"):
        _start(_settings(auth_protections_off=list(NAMES)), features=("database", "auth"))
    warned = " ".join(record.getMessage() for record in caplog.records if record.name == "bast.auth")
    for name in NAMES:
        assert name in warned


def test_an_opted_out_protection_that_is_on_is_not_warned_about(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.auth"):
        _start(_settings(**ON, auth_protections_off=["SESSION_MAX_AGE"]))
    assert not [record for record in caplog.records if record.name == "bast.auth"]


def test_auth_protections_off_reads_a_comma_list_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_PROTECTIONS_OFF", "EMAIL_VERIFICATION, SESSION_MAX_AGE")
    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert settings.auth_protections_off == ["EMAIL_VERIFICATION", "SESSION_MAX_AGE"]


def test_an_unknown_name_in_auth_protections_off_is_refused() -> None:
    with pytest.raises(ValidationError, match="AUTH_PROTECTIONS_OFF.*LOGIN_LOCKOUT\\b") as raised:
        _settings(auth_protections_off=["LOGIN_LOCKOUT"])
    assert "EMAIL_VERIFICATION, LOGIN_LOCKOUT_ATTEMPTS, SESSION_MAX_AGE" in str(raised.value)


def test_a_lower_case_name_in_auth_protections_off_is_refused() -> None:
    # A name is the setting's own, exactly as the refusal prints it: no near misses.
    with pytest.raises(ValidationError, match="session_max_age"):
        _settings(auth_protections_off=["session_max_age"])
