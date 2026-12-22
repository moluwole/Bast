"""A blank value (empty, or only whitespace) from the environment or `.env` means the setting's default
(17tnw2bu8h7): Coolify and docker-compose hand a declared-but-unset variable to the app as an empty string. A blank
real variable still masks `.env`, as any real variable does."""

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


def test_a_blank_environment_variable_means_the_default_and_masks_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("DEBUG=true\nCORS_EXPOSED_HEADERS=X-One\nAPP_NAME=from-file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEBUG", "")
    monkeypatch.setenv("CORS_EXPOSED_HEADERS", "  ")
    s = Settings()
    assert s.debug is False
    assert s.cors_exposed_headers == ["Retry-After"]
    assert s.app_name == "from-file"  # a variable the environment does not name still comes from .env


def test_a_stray_dotenv_does_not_fill_blank_production_variables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A production container that ships a developer's `.env` by mistake, on a platform that passes declared but
    unset variables as "": the blanks mean the defaults, never the development values."""
    (tmp_path / ".env").write_text(
        "APP_ENV=local\nAPP_KEY=" + "d" * 40 + "\nDEBUG=true\nCSRF_PROTECTION=false\n"
        "TRUSTED_PROXIES=0.0.0.0/0\nAUTH_PROTECTIONS_OFF=EMAIL_VERIFICATION\nCORS_ALLOWED_ORIGINS=*\n"
    )
    monkeypatch.chdir(tmp_path)
    for name in ("APP_ENV", "APP_KEY", "DEBUG", "CSRF_PROTECTION", "TRUSTED_PROXIES", "AUTH_PROTECTIONS_OFF",
                 "CORS_ALLOWED_ORIGINS"):
        monkeypatch.setenv(name, "")
    s = Settings()
    assert s.app_env == "production"
    assert s.app_key is None
    assert s.debug is False and s.csrf_protection is True
    assert s.trusted_proxies == "" and s.auth_protections_off == [] and s.cors_allowed_origins == []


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


def test_env_reads_a_blank_variable_as_unset_whatever_dotenv_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("SOME_PROVIDER_KEY=from-file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOME_PROVIDER_KEY", " ")
    assert env("SOME_PROVIDER_KEY") is None


def test_env_reads_dotenv_when_the_variable_is_not_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("SOME_PROVIDER_KEY=from-file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SOME_PROVIDER_KEY", raising=False)
    value = env("SOME_PROVIDER_KEY")
    assert value is not None and value.get_secret_value() == "from-file"


def test_env_reads_a_blank_dotenv_value_as_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text('SOME_PROVIDER_KEY="  "\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SOME_PROVIDER_KEY", raising=False)
    assert env("SOME_PROVIDER_KEY") is None


@pytest.mark.usefixtures("fresh_process")  # no other test's models: they would need the database feature
def test_an_app_builds_with_every_variable_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    """Coolify passes every declared variable, set or not: an app built from them needs no settings wrapper."""
    from bast import Bast
    from bast import settings as bast_settings

    monkeypatch.setattr(bast_settings, "_settings", None)
    for name in Settings.model_fields:
        monkeypatch.setenv(name.upper(), "")
    app = Bast(features=[])
    assert app.settings.debug is False and app.settings.graphql_max_tokens == 1000
