"""Application settings, read from plain environment variables and a `.env` file in the working directory.

Real environment variables override `.env`. Every setting is optional: each module checks the ones it needs."""

from typing import Final, Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


MAX_LOCK_TIMEOUT: Final = 2_147_483
"""The longest `DATABASE_LOCK_TIMEOUT` (seconds) every supported database accepts: SQL Server's LOCK_TIMEOUT and
Postgres' lock_timeout are 32-bit milliseconds."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Bast"
    app_key: SecretStr | None = None
    debug: bool = False
    database_url: str | None = None
    database_pool_size: int = Field(default=5, ge=1)
    """Connections each server database's pool keeps open (SQLite keeps its own pool)."""
    database_max_overflow: int = Field(default=10, ge=0)
    """Extra connections the pool may open under load, beyond `database_pool_size`."""
    database_pool_recycle: int = Field(default=1800, ge=-1)
    """Seconds after which a pooled connection is replaced, -1 for never (below MySQL's `wait_timeout` and proxy idle limits)."""
    database_pool_pre_ping: bool = True
    """Test a pooled connection before use and replace it if the server dropped it."""
    database_lock_timeout: float | None = Field(default=None, gt=0, le=MAX_LOCK_TIMEOUT, allow_inf_nan=False)
    """Seconds a statement may wait on a lock before it fails (`DATABASE_LOCK_TIMEOUT`); unset: the database's own
    default (SQL Server waits forever). MySQL and MariaDB round up to whole seconds."""
    access_token_ttl: int = 900
    refresh_token_ttl: int = 2_592_000
    organization_header: str = "X-Organization"
    max_page_size: int = 100
    default_page_size: int = 25
    mail_mailer: Literal["console", "smtp"] = "console"
    mail_host: str | None = None
    mail_port: int = 587
    mail_username: str | None = None
    mail_password: SecretStr | None = None
    mail_from_address: str | None = None
    queue_driver: Literal["redis", "memory"] = "redis"
    """Where the `jobs` feature queues work: Redis (the default) or in this process (tests, scripts)."""
    redis_url: SecretStr | None = None
    job_status_retention: int = 604_800
    """Seconds a finished job's status is kept (seven days)."""
    job_visibility_margin: int = Field(default=30, ge=10)
    """Seconds added to a job's time limit before an unacknowledged job is delivered again. At least 10: a
    job past its limit may still run follow-ups for 5 s (`bast.pipeline.FOLLOW_UP_FLOOR`) and be audited."""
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
        _settings = Settings()
    return _settings
