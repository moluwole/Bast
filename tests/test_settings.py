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
