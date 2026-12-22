"""A setting Bast refuses never echoes its value (17tnw2bu8h7): secrets such as passwords in URLs live in settings,
and an error's text reaches stderr, the logs and error trackers. Every refusal while `Settings` is built is a
`ConfigurationError` naming the variables and the rule, with no exception chained to it."""

import json
import logging
from pathlib import Path

import pytest

from bast.errors import ConfigurationError
from bast.settings import Settings

SECRET = "Zq9xSecretValue"


def _refusal() -> ConfigurationError:
    """The refusal of the settings the test's environment gives."""
    with pytest.raises(ConfigurationError) as info:
        Settings()
    return info.value


def _assert_withheld(error: BaseException, *fragments: str) -> None:
    for fragment in (SECRET, *fragments):
        assert fragment not in str(error)
        assert fragment not in repr(error)
    assert error.__cause__ is None
    assert error.__context__ is None


def test_a_type_error_names_the_variable_and_withholds_the_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_POOL_SIZE", SECRET)
    error = _refusal()
    assert "DATABASE_POOL_SIZE" in str(error)
    _assert_withheld(error)


def test_a_range_error_names_the_variable_and_the_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_POOL_SIZE", "0")
    error = _refusal()
    assert "DATABASE_POOL_SIZE" in str(error) and "greater than or equal to 1" in str(error)


def test_several_refusals_are_named_together(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEBUG", SECRET)
    monkeypatch.setenv("QUEUE_DRIVER", SECRET)
    error = _refusal()
    assert "DEBUG" in str(error) and "QUEUE_DRIVER" in str(error)
    _assert_withheld(error)


def test_invalid_json_names_the_variable_and_withholds_the_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERROR_CODES", "{" + SECRET)
    error = _refusal()
    assert "ERROR_CODES" in str(error) and "JSON" in str(error)
    _assert_withheld(error)


def test_invalid_json_in_dotenv_is_refused_the_same(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text(f"ERROR_CODES={SECRET}\n")
    monkeypatch.chdir(tmp_path)
    error = _refusal()
    assert "ERROR_CODES" in str(error)
    _assert_withheld(error)


@pytest.mark.parametrize(
    "codes",
    [{SECRET: "ok"}, {"forbidden": SECRET + "!"}, {"forbidden": 7, SECRET: 1}],
    ids=["unknown-key", "bad-code", "not-a-string"],
)
def test_error_codes_withholds_keys_and_codes(monkeypatch: pytest.MonkeyPatch, codes: dict[str, object]) -> None:
    monkeypatch.setenv("ERROR_CODES", json.dumps(codes))
    error = _refusal()
    assert "ERROR_CODES" in str(error)
    _assert_withheld(error)


def test_auth_protections_off_withholds_the_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_PROTECTIONS_OFF", f"EMAIL_VERIFICATION,{SECRET}")
    error = _refusal()
    assert "AUTH_PROTECTIONS_OFF" in str(error) and "LOGIN_LOCKOUT_ATTEMPTS" in str(error)  # the valid names stay
    _assert_withheld(error)


def test_trusted_proxies_withholds_the_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRUSTED_PROXIES", f"10.0.0.1,{SECRET}")
    error = _refusal()
    assert "TRUSTED_PROXIES" in str(error)
    _assert_withheld(error)


def test_a_cross_setting_check_withholds_the_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPHQL_MAX_CONNECTIONS", "987654")
    error = _refusal()
    assert "GRAPHQL_MAX_CONNECTIONS" in str(error)
    _assert_withheld(error, "987654")


def test_a_value_given_in_code_is_refused_the_same() -> None:
    with pytest.raises(ConfigurationError) as info:
        Settings(debug=SECRET)  # pyright: ignore[reportArgumentType]
    assert "DEBUG" in str(info.value)
    _assert_withheld(info.value)


def test_no_setting_echoes_a_refused_value(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Every setting given the secret (alone, as a list entry, and inside JSON): wherever it is refused, the refusal
    holds nothing of it."""
    caplog.set_level(logging.DEBUG)
    shapes = [SECRET, f"a,{SECRET}", json.dumps({SECRET: SECRET}), f"[{SECRET}"]
    for name in Settings.model_fields:
        for value in shapes:
            with monkeypatch.context() as patch:
                patch.setenv(name.upper(), value)
                try:
                    Settings()
                except ConfigurationError as error:
                    assert name.upper() in str(error), (name, value)
                    _assert_withheld(error)
    assert SECRET not in caplog.text


def test_validating_a_mapping_is_refused_the_same() -> None:
    with pytest.raises(ConfigurationError) as info:
        Settings.model_validate({"debug": SECRET})
    assert "DEBUG" in str(info.value)
    _assert_withheld(info.value)
