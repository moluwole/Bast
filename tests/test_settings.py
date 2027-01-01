from pathlib import Path

import pytest

from bast import settings as bast_settings
from bast.errors import ConfigurationError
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


def test_mcp_token_default_ttl_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """Days a personal MCP token lasts when it is created without `expires_in_days`: 90, set by environment."""
    monkeypatch.delenv("MCP_TOKEN_DEFAULT_TTL_DAYS", raising=False)
    assert Settings().mcp_token_default_ttl_days == 90
    for days in (1, 3650):
        monkeypatch.setenv("MCP_TOKEN_DEFAULT_TTL_DAYS", str(days))
        assert Settings().mcp_token_default_ttl_days == days


@pytest.mark.parametrize("days", [0, 3651, -1])
def test_mcp_token_default_ttl_days_out_of_range_is_refused(days: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """There is no "never expires": 0 (or anything outside 1-3650) is refused when settings load."""
    with pytest.raises(ConfigurationError, match="MCP_TOKEN_DEFAULT_TTL_DAYS"):
        Settings(mcp_token_default_ttl_days=days)
    monkeypatch.setenv("MCP_TOKEN_DEFAULT_TTL_DAYS", str(days))
    with pytest.raises(ConfigurationError, match="MCP_TOKEN_DEFAULT_TTL_DAYS"):
        Settings()


def test_graphql_max_connections_defaults_to_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """A GraphQL request holds at most one connection at a time unless `GRAPHQL_MAX_CONNECTIONS` says more."""
    assert Settings().graphql_max_connections == 1
    monkeypatch.setenv("GRAPHQL_MAX_CONNECTIONS", "4")
    assert Settings().graphql_max_connections == 4


@pytest.mark.parametrize("value", [0, -1])
def test_graphql_max_connections_below_one_is_refused(value: int) -> None:
    with pytest.raises(ConfigurationError, match="GRAPHQL_MAX_CONNECTIONS"):
        Settings(graphql_max_connections=value)


def test_graphql_max_connections_above_the_pool_is_refused() -> None:
    """A limit above the pool (`DATABASE_POOL_SIZE` + `DATABASE_MAX_OVERFLOW`) would let one request
    take every connection again: refused when settings load."""
    with pytest.raises(ConfigurationError, match="GRAPHQL_MAX_CONNECTIONS"):
        Settings(database_pool_size=1, database_max_overflow=1, graphql_max_connections=3)
    at_pool = Settings(database_pool_size=1, database_max_overflow=1, graphql_max_connections=2)
    assert at_pool.graphql_max_connections == 2


def test_oauth_connections_max_per_user_is_25_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OAUTH_CONNECTIONS_MAX_PER_USER", raising=False)
    assert Settings().oauth_connections_max_per_user == 25


@pytest.mark.parametrize("cap", [0, 1001])
def test_oauth_connections_max_per_user_out_of_range_is_refused(cap: int) -> None:
    with pytest.raises(ConfigurationError, match="OAUTH_CONNECTIONS_MAX_PER_USER"):
        Settings(oauth_connections_max_per_user=cap)


def test_mcp_token_max_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live personal MCP tokens one user may hold: 25, set by environment."""
    monkeypatch.delenv("MCP_TOKEN_MAX_PER_USER", raising=False)
    assert Settings().mcp_token_max_per_user == 25
    monkeypatch.setenv("MCP_TOKEN_MAX_PER_USER", "3")
    assert Settings().mcp_token_max_per_user == 3


@pytest.mark.parametrize("cap", [0, 1001])
def test_mcp_token_max_per_user_out_of_range_is_refused(cap: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """There is no "unlimited": 0 (or anything outside 1-1000) is refused when settings load."""
    with pytest.raises(ConfigurationError, match="MCP_TOKEN_MAX_PER_USER"):
        Settings(mcp_token_max_per_user=cap)
    monkeypatch.setenv("MCP_TOKEN_MAX_PER_USER", str(cap))
    with pytest.raises(ConfigurationError, match="MCP_TOKEN_MAX_PER_USER"):
        Settings()


def test_trusted_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().trusted_proxies == ""
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.0/8, ::1")
    assert Settings().trusted_proxies == "10.0.0.0/8, ::1"
    monkeypatch.setenv("TRUSTED_PROXIES", "nonsense")
    with pytest.raises(ConfigurationError, match="TRUSTED_PROXIES") as info:
        Settings()
    assert "nonsense" not in str(info.value)  # the entry is withheld


def test_trusted_proxy_header(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().trusted_proxy_header == "x-forwarded-for"
    monkeypatch.setenv("TRUSTED_PROXY_HEADER", "forwarded")
    assert Settings().trusted_proxy_header == "forwarded"
    monkeypatch.setenv("TRUSTED_PROXY_HEADER", "x-real-ip")
    with pytest.raises(ConfigurationError, match="TRUSTED_PROXY_HEADER"):
        Settings()


def test_allow_http_without_debug_is_refused() -> None:
    with pytest.raises(ConfigurationError) as info:
        Settings(storage_allow_http_endpoint=True, debug=False)
    assert "STORAGE_ALLOW_HTTP_ENDPOINT" in str(info.value) and "DEBUG" in str(info.value)
    assert Settings(storage_allow_http_endpoint=True, debug=True).storage_allow_http_endpoint is True
    assert Settings().storage_allow_http_endpoint is False and Settings().spaces_public_endpoint is None


def test_allow_http_refusal_names_the_setting_and_withholds_other_values(monkeypatch: pytest.MonkeyPatch) -> None:
    app_key = "Zk3Q9xW2mP7vB4nL8cR1tY6uH0jK5sD3"
    database_url = "postgresql+asyncpg://bast:hunter2-db-password@db:5432/bast"
    monkeypatch.setenv("APP_KEY", app_key)
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("STORAGE_ALLOW_HTTP_ENDPOINT", "true")
    with pytest.raises(ConfigurationError) as info:
        Settings()
    text = str(info.value)
    assert text.startswith("Invalid settings (values withheld): STORAGE_ALLOW_HTTP_ENDPOINT: ")
    assert "STORAGE_ALLOW_HTTP_ENDPOINT" in text and "DEBUG" in text
    for secret in (app_key, database_url):
        for start in range(0, len(secret) - 4):
            assert secret[start : start + 5] not in text, secret[start : start + 5]


def test_cli_names_the_allow_http_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from bast import cli

    # The module reads the settings as it is imported, so the import fails and nothing is served.
    (tmp_path / "noteapp.py").write_text("from bast.settings import Settings\n\napp = Settings()\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STORAGE_ALLOW_HTTP_ENDPOINT", "true")
    result = CliRunner().invoke(cli.main, ["--app", "noteapp:app", "run"])
    assert result.exit_code != 0
    assert "Invalid settings (values withheld): STORAGE_ALLOW_HTTP_ENDPOINT" in result.output


@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_spaces_public_endpoint_is_unset(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPACES_PUBLIC_ENDPOINT", value)
    assert Settings().spaces_public_endpoint is None
