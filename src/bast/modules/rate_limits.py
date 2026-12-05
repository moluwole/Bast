"""The `rate_limits` feature: per-action limits, checked before an action runs, with the counters kept in
Redis (shared by every process) or in memory (one process)."""

import hashlib
from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast


class RateLimitsModule(Module):
    @override
    def drivers(self, settings: Settings) -> tuple[tuple[str, str], ...]:
        return (("redis", "rate-limits"),) if settings.rate_limit_store == "redis" else ()

    @override
    def check(self, settings: Settings) -> None:
        if settings.rate_limit_store == "redis" and settings.redis_url is None:
            raise ConfigurationError(
                "'rate_limits' needs REDIS_URL (or RATE_LIMIT_STORE=memory): set it in the environment or .env"
            )

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast._client import parse_trusted
        from bast.actions import registry
        from bast.config import load_rate_limits_config
        from bast.rate_limits.limiter import Limiter, rate_limit_middleware
        from bast.rate_limits.store import MemoryStore, Store
        from bast.rate_limits.table import LimiterConfig, resolve_table

        settings = app.settings
        # As mail does: read `config/rate_limits.py` from the app's config package; features given in code
        # without one read none (no file is imported from the working directory).
        package = app.config_package
        config = load_rate_limits_config(package) if package is not None else None
        default, overrides = config if config is not None else ((), {})
        where = f"{(package or 'config').replace('.', '/')}/rate_limits.py"
        # A bad override stops the app here, before a store connection is built.
        table = resolve_table(registry.values(), app.specs, default, overrides, where=where)

        store: Store
        if settings.rate_limit_store == "redis":
            from bast.rate_limits.redis_store import RedisStore

            assert settings.redis_url is not None  # `check` refused its absence
            store = RedisStore(settings.redis_url.get_secret_value())
        else:
            store = MemoryStore()

        # Input values (an email address) are keyed by a digest, so the store never holds them; the key
        # is derived from APP_KEY so digests are not guessable from the value alone. Without one, inputs
        # are digested unkeyed by the limiter.
        key = settings.app_key.get_secret_value() if settings.app_key is not None else ""
        digest_key = hashlib.blake2b(key.encode()).digest() if key else None
        limiter = Limiter(
            LimiterConfig(
                table=table,
                store=store,
                trusted=parse_trusted(settings.trusted_proxies),
                fail=settings.rate_limit_fail,
                digest_key=digest_key,
            )
        )
        hooks.rate_limiter = limiter
        # After the modules installed before it (FEATURES order), outside the app's own action middleware.
        hooks.action_middleware = (*hooks.action_middleware, rate_limit_middleware(limiter, app.specs))
        hooks.shutdown = (*hooks.shutdown, store.close)


MODULE: Final = RateLimitsModule(
    name="rate_limits", imports=("bast.rate_limits",), driven_by="RATE_LIMIT_STORE=redis"
)
