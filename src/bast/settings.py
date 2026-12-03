"""Application settings, read from `BAST_*` environment variables."""

from typing import Literal

from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from bast.errors import ConfigurationError


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BAST_", extra="ignore")

    database_url: str
    secret_key: SecretStr
    access_token_ttl: int = 900
    refresh_token_ttl: int = 2_592_000
    organization_header: str = "X-Organization"
    max_page_size: int = 100
    default_page_size: int = 25
    mail_backend: Literal["console", "smtp"] = "console"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    mail_from: str | None = None
    graphql_max_depth: int = 10
    """Deepest GraphQL selection nesting accepted; deeper queries are refused before execution."""
    graphql_max_root_fields: int = 20
    """Most root fields (aliases and fragments included) in one GraphQL operation; refused before execution."""
    graphql_max_relation_loads: int = 2000
    """Most relation fields one GraphQL request may load; further ones fail with `bad_request`."""
    graphql_ide: bool = False
    """Serve GraphiQL at GET /graphql (off by default; introspection is always on)."""


_settings: Settings | None = None


def configure_settings(s: Settings) -> None:
    global _settings
    _settings = s


def get_settings() -> Settings:
    """Return the configured settings, lazily reading the environment on first use."""
    global _settings
    if _settings is None:
        try:
            _settings = Settings()  # pyright: ignore[reportCallIssue]
        except ValidationError as exc:
            raise ConfigurationError(
                "Bast settings are not configured: set BAST_DATABASE_URL and BAST_SECRET_KEY "
                "or call configure_settings()"
            ) from exc
    return _settings
