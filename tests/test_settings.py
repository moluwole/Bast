from pathlib import Path

import pytest

from bast import settings as bast_settings
from bast.settings import Settings, configure_settings, get_settings


def test_defaults() -> None:
    s = Settings()
    assert s.app_name == "Bast"
    assert s.debug is False
    assert s.app_key is None
    assert s.max_page_size == 100
    assert s.default_page_size == 25
    assert s.access_token_ttl == 900
    assert s.refresh_token_ttl == 2_592_000
    assert s.organization_header == "X-Organization"
    assert s.mail_mailer == "console"
    assert s.mail_port == 587


def test_plain_environment_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("APP_KEY", "k" * 40)
    monkeypatch.setenv("MAIL_MAILER", "smtp")
    s = Settings()
    assert s.database_url == "sqlite+aiosqlite://"
    assert s.app_key is not None and s.app_key.get_secret_value() == "k" * 40
    assert s.mail_mailer == "smtp"


def test_dotenv_is_loaded_from_working_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text('APP_NAME="shop"\n# comment\nexport DEBUG=true\n')
    monkeypatch.chdir(tmp_path)
    s = Settings()
    assert s.app_name == "shop" and s.debug is True


def test_environment_overrides_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("APP_NAME=from-file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_NAME", "from-env")
    assert Settings().app_name == "from-env"


def test_prefixed_names_are_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAST_DATABASE_URL", "sqlite+aiosqlite://")
    assert Settings().database_url is None


def test_settings_need_nothing_by_default() -> None:
    s = Settings()  # no .env (the suite runs in an empty directory), no variables
    assert s.database_url is None and s.app_key is None


def test_get_settings_reads_the_environment_lazily(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bast_settings, "_settings", None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert get_settings().database_url is None
    assert get_settings() is get_settings()


def test_configure_settings_overrides() -> None:
    s = Settings(app_name="configured")
    configure_settings(s)
    assert get_settings() is s


@pytest.mark.parametrize(
    ("env", "enabled"),
    [
        ({}, False),
        ({"DEBUG": "false"}, False),
        ({"DEBUG": "true"}, True),
        ({"DEBUG": "true", "GRAPHQL_IDE": ""}, True),
        ({"DEBUG": "false", "GRAPHQL_IDE": ""}, False),
        ({"DEBUG": "true", "GRAPHQL_IDE": "false"}, False),
        ({"DEBUG": "false", "GRAPHQL_IDE": "true"}, True),
        ({"GRAPHQL_IDE": "true"}, True),
    ],
)
def test_graphql_ide_follows_debug_unless_set(
    env: dict[str, str], enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset (or empty) GRAPHQL_IDE follows DEBUG; an explicit true or false wins."""
    monkeypatch.delenv("DEBUG", raising=False)
    monkeypatch.delenv("GRAPHQL_IDE", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert Settings().graphql_ide_enabled is enabled


def test_graphql_ide_follows_debug_from_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEBUG", raising=False)
    monkeypatch.delenv("GRAPHQL_IDE", raising=False)
    (tmp_path / ".env").write_text("DEBUG=true\n# GRAPHQL_IDE=false\n")
    monkeypatch.chdir(tmp_path)
    s = Settings()
    assert s.graphql_ide is None and s.graphql_ide_enabled is True


def test_graphql_ide_from_constructor() -> None:
    assert Settings(debug=True).graphql_ide_enabled is True
    assert Settings(debug=True, graphql_ide=False).graphql_ide_enabled is False
    assert Settings(debug=False, graphql_ide=True).graphql_ide_enabled is True
