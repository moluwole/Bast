"""A blank value (empty, or only whitespace) from the environment or `.env` counts as unset (17tnw2bu8h7):
Coolify and docker-compose hand a declared-but-unset variable to the app as an empty string."""

from pathlib import Path

import pytest

from bast.settings import Settings, env

BLANKS = ["", "   ", "\t"]


@pytest.mark.parametrize("blank", BLANKS)
@pytest.mark.parametrize("name", ["DEBUG", "GRAPHQL_MAX_TOKENS", "CORS_EXPOSED_HEADERS", "ERROR_CODES"])
def test_a_blank_environment_variable_reads_as_its_default(
    monkeypatch: pytest.MonkeyPatch, name: str, blank: str
) -> None:
    default = getattr(Settings(), name.lower())
    monkeypatch.setenv(name, blank)
    assert getattr(Settings(), name.lower()) == default


@pytest.mark.parametrize("blank", ["", "   "])
@pytest.mark.parametrize("name", ["DEBUG", "GRAPHQL_MAX_TOKENS", "CORS_EXPOSED_HEADERS", "ERROR_CODES"])
def test_a_blank_dotenv_value_reads_as_its_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, blank: str
) -> None:
    default = getattr(Settings(), name.lower())
    (tmp_path / ".env").write_text(f'{name}="{blank}"\n')
    monkeypatch.chdir(tmp_path)
    assert getattr(Settings(), name.lower()) == default


def test_a_blank_environment_variable_falls_through_to_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("DEBUG=true\nCORS_EXPOSED_HEADERS=X-One\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEBUG", "")
    monkeypatch.setenv("CORS_EXPOSED_HEADERS", "  ")
    s = Settings()
    assert s.debug is True
    assert s.cors_exposed_headers == ["X-One"]


def test_every_setting_left_blank_reads_as_its_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in Settings.model_fields:  # the suite itself sets some (APP_ENV=test)
        monkeypatch.delenv(name.upper(), raising=False)
    defaults = Settings()
    for name in Settings.model_fields:
        monkeypatch.setenv(name.upper(), "  ")
    blank = Settings()
    for name in Settings.model_fields:
        assert getattr(blank, name) == getattr(defaults, name), name


def test_a_non_blank_value_is_kept_as_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_NAME", " shop ")
    assert Settings().app_name == " shop "


def test_an_empty_list_is_written_as_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_EXPOSED_HEADERS", "[]")
    assert Settings().cors_exposed_headers == []


def test_values_given_in_code_are_not_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings(app_name="").app_name == ""


@pytest.mark.parametrize("blank", BLANKS)
def test_env_reads_a_blank_variable_as_unset(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    monkeypatch.setenv("SOME_PROVIDER_KEY", blank)
    assert env("SOME_PROVIDER_KEY") is None


def test_env_falls_through_a_blank_variable_to_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("SOME_PROVIDER_KEY=from-file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOME_PROVIDER_KEY", " ")
    value = env("SOME_PROVIDER_KEY")
    assert value is not None and value.get_secret_value() == "from-file"


def test_env_reads_a_blank_dotenv_value_as_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text('SOME_PROVIDER_KEY="  "\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SOME_PROVIDER_KEY", raising=False)
    assert env("SOME_PROVIDER_KEY") is None
