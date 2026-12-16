"""The `rate_limits` feature: per-action limits, checked before an action runs, with the counters kept in
Redis (shared by every process) or in memory (one process)."""

import logging
from typing import TYPE_CHECKING, Final, get_args, override

from bast.doors import ACTION_DOORS, shown_doors
from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast

logger = logging.getLogger("bast.rate_limits")

_FEATURE_OF: Final = {"tool": "mcp", "websocket": "realtime", "page": "views"}
"""The feature that serves each rate-limit door other than the action doors (`Bast.doors`)."""

DIGEST_KEY_LABEL: Final = b"bast.rate_limits"
"""The purpose label the digest key is derived from APP_KEY under (see `bast.keys.derived_key`)."""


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
        from bast.keys import derived_key
        from bast.modules.auth import MIN_APP_KEY_BYTES
        from bast.actions import displaced, registry
        from bast.config import load_rate_limits_config
        from bast.rate_limits.limiter import Limiter, rate_limit_middleware
        from bast.rate_limits.store import MemoryStore, Store
        from bast.rate_limits.limits import Door
        from bast.rate_limits.table import (
            LimiterConfig,
            resolve_table,
            shared_counters,
            unservable,
            without_door,
            without_pages,
        )

        settings = app.settings
        # As mail does: read `config/rate_limits.py` from the app's config package; features given in code
        # without one read none (no file is imported from the working directory).
        package = app.config_package
        config = load_rate_limits_config(package) if package is not None else None
        default, overrides = config if config is not None else ((), {})
        where = f"{(package or 'config').replace('.', '/')}/rate_limits.py"
        # A bad override stops the app here, before a store connection is built.
        # The page door's own actions (the cookie sign-in, with `views`) are limited like served ones.
        limited = (*app.specs, *app.page_specs)
        table = resolve_table([*displaced.values(), *registry.values()], limited, default, overrides, where=where)
        features = hooks.features
        # The rate-limit doors (`RateLimit.doors`, in their own order) this app serves: an action door it keeps on,
        # or the door of a feature it has.
        served = tuple(
            door for door in get_args(Door.__value__) if door in app.doors or _FEATURE_OF.get(door) in features
        )
        for name, doors in unservable(table, served, set(ACTION_DOORS) - app.doors):
            raise ConfigurationError(
                f"Rate limit on {name!r} counts on doors {doors!r}, none of which this app serves ({shown_doors(app.doors)}): "
                f"add one of the doors it serves ({', '.join(map(repr, served))}) to the limit, or leave doors out"
            )
        if "views" in hooks.features and (open_to_pages := without_pages(table)):
            logger.warning(
                "Rate limits with a `doors` list that leaves out \"page\" do not count these actions when a page runs "
                "them: %s. If a page of yours runs one, add \"page\" to its doors (or leave doors out: every door)",
                ", ".join(open_to_pages),
            )
        if "realtime" in hooks.features and (open_to_sockets := without_door(table, "websocket")):
            logger.warning(
                "Rate limits with a `doors` list that leaves out \"websocket\" do not count these actions when a "
                "WebSocket connection calls them: %s. Add \"websocket\" to their doors (or leave doors out: every door)",
                ", ".join(open_to_sockets),
            )

        store: Store
        if settings.rate_limit_store == "redis":
            from bast.rate_limits.redis_store import RedisStore

            assert settings.redis_url is not None  # `check` refused its absence
            store = RedisStore(settings.redis_url.get_secret_value())
        else:
            store = MemoryStore()

        # Counted values (an email address, a credential) reach the store only as digests, keyed by a key
        # derived from APP_KEY for this purpose alone, so a digest cannot be computed from a guessed value.
        # Without APP_KEY (or with one too short to count) they are digested unkeyed: still not stored as
        # they are, but an address or email could be confirmed by digesting a guess, so say so once.
        digest_key = derived_key(DIGEST_KEY_LABEL)
        if digest_key is None:
            logger.warning(
                "APP_KEY is unset (or under %d bytes): rate-limit counters are keyed by unkeyed digests, so a "
                "guessed email or address can be matched to its counter. Set APP_KEY",
                MIN_APP_KEY_BYTES,
            )
        limiter = Limiter(
            LimiterConfig(
                table=table,
                store=store,
                trusted=parse_trusted(settings.trusted_proxies),
                fail=settings.rate_limit_fail,
                digest_key=digest_key,
                shared=shared_counters(limited),
            )
        )
        hooks.rate_limiter = limiter
        # After the modules installed before it (FEATURES order), outside the app's own action middleware.
        hooks.action_middleware = (*hooks.action_middleware, rate_limit_middleware(limiter, limited))
        hooks.shutdown = (*hooks.shutdown, store.close)


MODULE: Final = RateLimitsModule(
    name="rate_limits", imports=("bast.rate_limits",), driven_by="RATE_LIMIT_STORE=redis"
)
