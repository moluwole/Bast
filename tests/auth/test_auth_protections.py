"""The sign-in protections start-up check (17tnw2bv6un): outside `APP_ENV=local` and `APP_ENV=test`, an app with
the `auth` feature refuses to start when email verification is `off`, the sign-in lockout is 0 or the sign-in cap
(`SESSION_MAX_AGE`) is unset, unless `AUTH_PROTECTIONS_OFF` names that setting. `APP_ENV` defaults to
`production`, so an app that never set it is held to the check."""

import logging
import re
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr

from bast import Action, Bast
from bast._context import Context
from bast.auth.actions import Login, RegisterWithoutOrganizations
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
    with pytest.raises(ConfigurationError, match="AUTH_PROTECTIONS_OFF") as raised:
        _settings(auth_protections_off=["LOGIN_LOCKOUT"])
    assert "EMAIL_VERIFICATION, LOGIN_LOCKOUT_ATTEMPTS, SESSION_MAX_AGE" in str(raised.value)
    assert re.search(r"LOGIN_LOCKOUT\b", str(raised.value)) is None  # the value is withheld


def test_a_lower_case_name_in_auth_protections_off_is_refused() -> None:
    # A name is the setting's own, exactly as the refusal prints it: no near misses.
    with pytest.raises(ConfigurationError, match="AUTH_PROTECTIONS_OFF") as raised:
        _settings(auth_protections_off=["session_max_age"])
    assert "session_max_age" not in str(raised.value)


# --- 17tnw2bvm2x: a protection is required only while a Bast action it guards is served --------------------------

PASSWORD_ACTIONS_OFF: dict[str, bool] = {"login": False, "change_password": False, "change_email": False}
"""Every built-in that checks a password, off (`accept_invitation` needs `organizations`, not in `FEATURES`)."""


def _own_login() -> type[Action]:
    """An app's own `login` (Bast's switched off): something that signs in, which checks no password of Bast's."""

    class OwnLogin(Action):
        """Sign in with a code from the app's identity provider."""

        name = "login"
        policy = "public"

        async def handle(self, ctx: Context, email: str, code: str) -> str:
            return code

    return OwnLogin


def _start_with(
    settings: Settings, auth_actions: dict[str, bool], features: tuple[str, ...] = FEATURES, **more: Any
) -> Bast:
    return Bast(modules=[], features=features, settings=settings, auth_actions=auth_actions, **more)


def test_email_verification_off_starts_while_register_is_switched_off(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="bast.auth"):
        _start_with(_settings(**{**ON, "email_verification": "off"}), {"register": False})
    assert not [record for record in caplog.records if record.name == "bast.auth"]  # nothing to warn about


def test_email_verification_off_refuses_while_register_is_served_naming_it() -> None:
    with pytest.raises(ConfigurationError) as raised:
        _start_with(_settings(**{**ON, "email_verification": "off"}), {"login": False})
    message = str(raised.value)
    assert "EMAIL_VERIFICATION is 'off'" in message
    assert "guards register" in message


@pytest.mark.parametrize("served", ["login", "change_password", "change_email"])
def test_the_lockout_is_required_while_any_password_action_is_served(served: str) -> None:
    switch = {**PASSWORD_ACTIONS_OFF, served: True}
    if served != "login":
        _own_login()
    with pytest.raises(ConfigurationError) as raised:
        _start_with(_settings(**{**ON, "login_lockout_attempts": 0}), switch)
    message = str(raised.value)
    assert "LOGIN_LOCKOUT_ATTEMPTS is 0" in message
    assert f"guards {served}" in message
    assert "EMAIL_VERIFICATION is" not in message
    assert "SESSION_MAX_AGE is" not in message


def test_the_lockout_is_not_required_with_every_password_action_off(caplog: pytest.LogCaptureFixture) -> None:
    _own_login()  # the app signs people in its own way: Bast checks no password
    with caplog.at_level(logging.DEBUG, logger="bast.auth"):
        _start_with(
            _settings(**{**ON, "login_lockout_attempts": 0}, auth_protections_off=["LOGIN_LOCKOUT_ATTEMPTS"]),
            PASSWORD_ACTIONS_OFF,
        )
    assert not [record for record in caplog.records if record.name == "bast.auth"]  # named, yet guards nothing


def test_an_override_of_login_counts_as_login_served() -> None:
    class CodeLogin(Login, override=True):
        """Bast's login, with the app's hooks."""

    with pytest.raises(ConfigurationError, match="LOGIN_LOCKOUT_ATTEMPTS is 0.*guards login"):
        _start_with(_settings(**{**ON, "login_lockout_attempts": 0}), {**PASSWORD_ACTIONS_OFF, "login": True})
    del CodeLogin


def test_accept_invitation_requires_the_lockout() -> None:
    _own_login()
    with pytest.raises(ConfigurationError, match="LOGIN_LOCKOUT_ATTEMPTS is 0.*guards accept_invitation"):
        _start_with(
            _settings(**{**ON, "login_lockout_attempts": 0}),
            PASSWORD_ACTIONS_OFF,
            features=(*FEATURES, "organizations"),
        )


def test_without_accept_invitation_an_organizations_app_needs_no_lockout() -> None:
    _own_login()
    _start_with(
        _settings(**{**ON, "login_lockout_attempts": 0}),
        PASSWORD_ACTIONS_OFF,
        features=(*FEATURES, "organizations"),
        organization_actions={"invite_member": False, "accept_invitation": False},
    )


def test_the_views_sign_in_form_requires_the_lockout_with_login_off() -> None:
    with pytest.raises(ConfigurationError, match="LOGIN_LOCKOUT_ATTEMPTS is 0.*guards the views sign-in form"):
        _start_with(
            _settings(**{**ON, "login_lockout_attempts": 0}), PASSWORD_ACTIONS_OFF, features=(*FEATURES, "views")
        )


@pytest.mark.parametrize(
    ("switch", "guarded"),
    [({"register": False}, "login"), ({"login": False}, "register")],
)
def test_the_sign_in_cap_is_required_while_refresh_and_a_token_sign_in_are_served(
    switch: dict[str, bool], guarded: str
) -> None:
    if guarded == "register":
        _own_login()
    with pytest.raises(ConfigurationError) as raised:
        _start_with(_settings(**{**ON, "session_max_age": None}), switch)
    message = str(raised.value)
    assert "SESSION_MAX_AGE is unset" in message
    assert f"guards {guarded}" in message and "refresh" in message


def test_the_sign_in_cap_is_not_required_with_refresh_off() -> None:
    _start_with(_settings(**{**ON, "session_max_age": None}), {"refresh": False})


def test_the_sign_in_cap_is_not_required_with_login_and_register_off() -> None:
    _own_login()
    _start_with(_settings(**{**ON, "session_max_age": None}), {"login": False, "register": False})


def test_an_app_with_no_password_sign_in_or_sign_up_starts_with_every_protection_off(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _own_login()  # say a sign-in through an identity provider, with accounts an admin makes
    with caplog.at_level(logging.DEBUG, logger="bast.auth"):
        _start_with(_settings(), {**PASSWORD_ACTIONS_OFF, "register": False})
    assert not [record for record in caplog.records if record.name == "bast.auth"]


def test_a_named_protection_that_guards_a_served_action_is_still_warned_about(caplog: pytest.LogCaptureFixture) -> None:
    _own_login()
    with caplog.at_level(logging.WARNING, logger="bast.auth"):
        _start_with(
            _settings(**{**ON, "login_lockout_attempts": 0}, auth_protections_off=["LOGIN_LOCKOUT_ATTEMPTS"]),
            {"login": False},
        )
    warned = [record.getMessage() for record in caplog.records if record.name == "bast.auth"]
    assert len(warned) == 1 and "LOGIN_LOCKOUT_ATTEMPTS" in warned[0]


def test_user_only_sign_up_still_requires_email_verification() -> None:
    # REGISTER_ORGANIZATION=off serves RegisterWithoutOrganizations under `register`: still a sign-up (17tnw2bv5tj).
    with pytest.raises(ConfigurationError, match="EMAIL_VERIFICATION is 'off'.*guards register"):
        _start(
            _settings(**{**ON, "email_verification": "off"}, register_organization="off"),
            features=(*FEATURES, "organizations"),
        )


def test_a_plain_subclass_of_login_counts_as_login_served() -> None:
    # Not an override: an action of its own name that runs Bast's login, password check and tokens included.
    class StaffLogin(Login):
        """Bast's login, for staff."""

        name = "staff_login"
        path = "/staff/login"

    _own_login()
    with pytest.raises(ConfigurationError) as raised:
        _start_with(
            _settings(**{**ON, "login_lockout_attempts": 0, "session_max_age": None}),
            {**PASSWORD_ACTIONS_OFF, "register": False},
        )
    message = str(raised.value)
    assert "LOGIN_LOCKOUT_ATTEMPTS is 0" in message and "guards login" in message
    assert "SESSION_MAX_AGE is unset" in message
    del StaffLogin


def test_a_plain_subclass_of_register_counts_as_register_served() -> None:
    class SignUp(RegisterWithoutOrganizations):
        """Bast's sign-up, under another name."""

        name = "sign_up"
        path = "/sign-up"
        graphql_name = "signUp"

    with pytest.raises(ConfigurationError, match="EMAIL_VERIFICATION is 'off'.*guards register"):
        _start_with(_settings(**{**ON, "email_verification": "off"}), {"register": False})
    del SignUp
