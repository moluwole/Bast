"""The `cache` feature: named stores (Redis shared by every process, or memory), keys scoped to the organization,
action results cached behind their policy, tags invalidated when what they name is written, and HTTP validators
(ETag, Cache-Control, 304) on REST `get` and `list`."""

import logging
from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast

logger = logging.getLogger("bast.cache")

DIGEST_KEY_LABEL: Final = b"bast.cache"
"""The purpose label the key digest key is derived from APP_KEY under (see `bast.keys.derived_key`)."""


class CacheModule(Module):
    @override
    def drivers(self, settings: Settings) -> tuple[tuple[str, str], ...]:
        # Whether `config/cache.py` names a redis store is known only once the app's config package is read
        # (`install`); without it, CACHE_STORE says.
        return (("redis", "cache"),) if settings.cache_store == "redis" else ()

    @override
    def check(self, settings: Settings) -> None:
        if settings.cache_store == "redis" and settings.redis_url is None:
            raise ConfigurationError(
                "'cache' needs REDIS_URL (or CACHE_STORE=memory): set it in the environment or .env"
            )

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        import importlib.util

        from bast.cache.runtime import CacheRuntime
        from bast.cache.stores import build_stores, uses_redis
        from bast.config import load_cache_config
        from bast.keys import derived_key
        from bast.modules.auth import MIN_APP_KEY_BYTES

        settings = app.settings
        # As mail and storage do: read `config/cache.py` from the app's config package; features given in code
        # without one read none (no file is imported from the working directory).
        package = app.config_package
        config = load_cache_config(package) if package is not None else None
        where = f"{(package or 'config').replace('.', '/')}/cache.py"
        if config is not None and uses_redis(settings, config) and importlib.util.find_spec("redis") is None:
            raise ConfigurationError(f"'cache' needs: pip install 'Bast[cache]' ({where} has a redis store)")
        stores = build_stores(settings, config, where=where)  # a bad store stops startup here
        digest_key = derived_key(DIGEST_KEY_LABEL)
        if digest_key is None:
            logger.warning(
                "APP_KEY is unset (or under %d bytes): cache keys are made with unkeyed digests, so an action's "
                "inputs can be matched to its cached result by digesting a guess. Set APP_KEY",
                MIN_APP_KEY_BYTES,
            )
        runtime = CacheRuntime(
            stores=stores,
            default=settings.cache_store,
            max_value_bytes=settings.cache_max_value_bytes,
            lock_timeout=settings.cache_lock_timeout,
            digest_key=digest_key,
        )
        for spec in app.specs:  # a misspelt store is a configuration error now, not a 500 on every call
            if spec.cached is not None and spec.cached.store is not None and spec.cached.store not in stores:
                raise ConfigurationError(
                    f"Action {spec.name}: Cached(store={spec.cached.store!r}) names no cache store "
                    f"(defined: {', '.join(stores)})"
                )
        hooks.cache = runtime
        if "database" in hooks.features:
            from bast.cache.invalidation import install_listeners

            install_listeners()
        hooks.shutdown = (*hooks.shutdown, runtime.close)


MODULE: Final = CacheModule(name="cache", imports=("bast.cache",), driven_by="CACHE_STORE=redis")
