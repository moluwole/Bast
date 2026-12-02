import pytest

from bast.errors import ConfigurationError
from bast.settings import Settings, configure_settings, get_settings


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAST_DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("BAST_SECRET_KEY", "s3cret")
    s = Settings()  # pyright: ignore[reportCallIssue]
    assert s.max_page_size == 100
    assert s.default_page_size == 25
    assert s.access_token_ttl == 900
    assert s.refresh_token_ttl == 2_592_000
    assert s.organization_header == "X-Organization"
    assert s.mail_backend == "console"
    assert s.secret_key.get_secret_value() == "s3cret"


def test_configure_settings_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAST_DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("BAST_SECRET_KEY", "a")
    s = Settings()  # pyright: ignore[reportCallIssue]
    configure_settings(s)
    assert get_settings() is s


def test_get_settings_unconfigured_incomplete_env_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    import bast.settings as mod

    monkeypatch.setattr(mod, "_settings", None)
    monkeypatch.delenv("BAST_DATABASE_URL", raising=False)
    monkeypatch.delenv("BAST_SECRET_KEY", raising=False)
    with pytest.raises(ConfigurationError):
        get_settings()
