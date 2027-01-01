"""A setting Bast refuses never echoes its value (17tnw2bu8h7): secrets such as passwords in URLs live in settings,
and an error's text reaches stderr, the logs and error trackers. Every refusal while `Settings` is built is a
`ConfigurationError` naming the variables and the rule, with no exception chained to it."""

import json
import logging
import uuid
from pathlib import Path
from typing import Annotated, Literal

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


def _init_locals(error: BaseException) -> dict[str, object]:
    """The locals of `Settings.__init__`'s frame in the refusal's traceback (what an error tracker records)."""
    traceback = error.__traceback__
    while traceback is not None and traceback.tb_frame.f_code.co_name != "__init__":
        traceback = traceback.tb_next
    assert traceback is not None, "Settings.__init__ is not in the traceback"
    return dict(traceback.tb_frame.f_locals)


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


@pytest.mark.parametrize(
    ("url", "fragments"),
    [
        ("redis://user:pw7Q#r3st@cache:6379/0", ("pw7Q", "r3st")),  # `#` cuts the authority: redis-py reads port "pw7Q"
        ("http://user:hunter2pass@cache:6379", ("hunter2pass",)),
        ("redis://user:hunter2pass@cache:99999/0", ("hunter2pass", "99999")),
        ("redis://user:hunter2pass@cache:6379/0?socket_timeout=Zq9x", ("hunter2pass", "Zq9x")),
        ("redis://user:1234#r3st@cache:6379", ("1234", "r3st")),  # read as host "user", port 1234: refused anyway
        ("redis://user:12/r3st@cache:6379", ("r3st",)),
        ("redis://u:s3cretPw\uff0fpw@cache:6379", ("s3cretPw",)),
        ("redis://user:hunter2pass\uff03x@cache:6379", ("hunter2pass",)),  # NFKC makes it a `#`: urllib quotes the netloc
        ("redis://user:S3cretPart\u2100x@cache:6379", ("S3cretPart",)),
        ("redis://[S3cretPart]:6379", ("S3cretPart",)),
    ],
)
def test_an_unreadable_redis_url_is_refused_without_its_password(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, url: str, fragments: tuple[str, ...]
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("REDIS_URL", url)
    error = _refusal()
    assert "REDIS_URL" in str(error)
    for fragment in fragments:
        assert fragment not in str(error)
    _assert_withheld(error)
    for fragment in fragments:
        assert fragment not in caplog.text


@pytest.mark.parametrize("url", ["redis://cache:6379/0", "rediss://user:p%40ss@cache:6380/2", "unix:///tmp/redis.sock"])
def test_a_readable_redis_url_is_accepted(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("REDIS_URL", url)
    value = Settings().redis_url
    assert value is not None and value.get_secret_value() == url


@pytest.mark.usefixtures("fresh_process")  # no other test's models: they would need the database feature
def test_building_the_app_refuses_without_the_value(monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import Bast
    from bast import settings as bast_settings

    monkeypatch.setattr(bast_settings, "_settings", None)
    monkeypatch.setenv("REDIS_URL", "redis://user:pw7Q#r3st@cache:6379/0")
    monkeypatch.setenv("GRAPHQL_MAX_TOKENS", SECRET)
    with pytest.raises(ConfigurationError) as info:
        Bast(features=[])
    assert "REDIS_URL" in str(info.value) and "GRAPHQL_MAX_TOKENS" in str(info.value)
    _assert_withheld(info.value, "pw7Q", "r3st")


def test_the_cli_reports_a_refused_setting_without_its_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from bast import cli

    (tmp_path / "noteapp.py").write_text("from bast.settings import Settings\n\napp = Settings()\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REDIS_URL", "redis://user:pw7Q#r3st@cache:6379/0")
    monkeypatch.setenv("DATABASE_POOL_SIZE", SECRET)
    result = CliRunner().invoke(cli.main, ["--app", "noteapp:app", "run"])
    assert result.exit_code != 0
    assert "REDIS_URL" in result.output and "DATABASE_POOL_SIZE" in result.output
    for fragment in (SECRET, "pw7Q", "r3st"):
        assert fragment not in result.output


def test_a_dotenv_that_is_not_utf8_is_refused_without_its_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_bytes(f"APP_KEY={SECRET}\n".encode() + b"\xff\xfe\n")
    monkeypatch.chdir(tmp_path)
    error = _refusal()
    assert ".env" in str(error) and "UTF-8" in str(error)
    _assert_withheld(error)
    assert all(SECRET not in repr(value) for value in _init_locals(error).values())


def test_env_refuses_a_dotenv_that_is_not_utf8_without_its_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.settings import env

    (tmp_path / ".env").write_bytes(f"APP_KEY={SECRET}\n".encode() + b"\xff\xfe\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SOME_PROVIDER_KEY", raising=False)
    with pytest.raises(ConfigurationError) as info:
        env("SOME_PROVIDER_KEY")
    _assert_withheld(info.value)


def test_values_given_in_code_are_not_kept_in_the_refusing_frame() -> None:
    with pytest.raises(ConfigurationError) as info:
        Settings(database_pool_size=SECRET)  # pyright: ignore[reportArgumentType]
    assert all(SECRET not in repr(value) for value in _init_locals(info.value).values())


def test_invalid_json_in_a_subclass_field_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    class AppSettings(Settings):
        Api_Limits: dict[str, int] = {}

    monkeypatch.setenv("API_LIMITS", "{" + SECRET)
    with pytest.raises(ConfigurationError) as info:
        AppSettings()
    assert "API_LIMITS: not valid JSON" in str(info.value)
    _assert_withheld(info.value)


def test_a_misspelt_keyword_is_a_type_error(tmp_path: Path) -> None:
    """`Settings.__init__` is hidden from type checkers, so `Settings(...)` keeps pydantic's keyword signature."""
    import shutil
    import subprocess
    import sys

    found = shutil.which("pyright", path=str(Path(sys.executable).parent)) or shutil.which("pyright")
    if found is None:
        pytest.skip("pyright is not installed")
    (tmp_path / "check.py").write_text(
        "from bast.settings import Settings\n\nSettings(databse_url='x')\nSettings(debug=123.5)\n", encoding="utf-8"
    )
    (tmp_path / "pyrightconfig.json").write_text('{"typeCheckingMode": "strict", "pythonVersion": "3.12"}')
    result = subprocess.run(
        [found, "--pythonpath", sys.executable, str(tmp_path / "check.py")],
        cwd=tmp_path, capture_output=True, text=True, timeout=300, check=False,
    )
    assert "2 errors" in result.stdout, result.stdout + result.stderr


def test_a_validator_message_bast_did_not_write_is_withheld(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only refusals Bast wrote are shown as they are: any other `ValueError` (a library's, an app subclass's) may
    quote the value, so its text is replaced by a fixed rule."""
    from pydantic import field_validator

    class AppSettings(Settings):
        api_region: str = "eu"

        @field_validator("api_region")
        @classmethod
        def _known(cls, value: str) -> str:
            raise ValueError(f"unknown region {value}")

    monkeypatch.setenv("API_REGION", SECRET)
    with pytest.raises(ConfigurationError) as info:
        AppSettings()
    assert "API_REGION: is not a valid value" in str(info.value)
    _assert_withheld(info.value)


def test_a_pydantic_message_that_quotes_the_input_is_withheld(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most of pydantic's own messages state the rule alone (`Input should be a valid integer`), but a few repeat
    part of the input: a discriminated union's tag, a UUID's bad character. Those read as a fixed rule."""
    from pydantic import BaseModel, Field

    class A(BaseModel):
        kind: Literal["a"]

    class B(BaseModel):
        kind: Literal["b"]

    class AppSettings(Settings):
        backend: Annotated[A | B, Field(discriminator="kind")] = A(kind="a")
        tenant: uuid.UUID | None = None

    monkeypatch.setenv("BACKEND", '{"kind": "%s"}' % SECRET)
    monkeypatch.setenv("TENANT", SECRET + "-0000")
    with pytest.raises(ConfigurationError) as info:
        AppSettings()
    assert "BACKEND: is not a valid value" in str(info.value)
    assert "TENANT: is not a valid value" in str(info.value)
    _assert_withheld(info.value)
