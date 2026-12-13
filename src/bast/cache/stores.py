"""Building the cache stores at startup, from the settings or from `config/cache.py`.

Without `config/cache.py` one store is built, named by `CACHE_STORE`: `redis` (on `REDIS_URL`, keys under
`CACHE_PREFIX`) or `memory`. With it, every store in `stores` is built and `CACHE_STORE` names the default:

    # config/cache.py
    stores = {
        "main": {"driver": "redis"},                                  # REDIS_URL, prefix "bast:cache:main:"
        "sessions": {"driver": "redis", "url": "redis://cache:6379/1", "prefix": "sess:", "timeout": 0.1},
        "local": {"driver": "memory", "max_entries": 1000},
    }

A bad store (an unknown driver or option, a value of the wrong kind, a Redis store with no URL) or a default
that names no store raises ConfigurationError at startup. Errors never quote an option's value (a URL may hold
a password).
"""

import math
from collections.abc import Mapping
from typing import Any, Final

from bast.cache.store import MemoryStore, Store
from bast.errors import ConfigurationError
from bast.settings import Settings

WHERE: Final = "config/cache.py"
DRIVERS: Final = ("redis", "memory")
_OPTIONS: Final[Mapping[str, frozenset[str]]] = {
    "redis": frozenset({"driver", "url", "prefix", "timeout"}),
    "memory": frozenset({"driver", "max_entries"}),
}


def uses_redis(settings: Settings, config: Mapping[str, Mapping[str, Any]] | None) -> bool:
    if config is None:
        return settings.cache_store == "redis"
    return any(isinstance(entry, Mapping) and entry.get("driver") == "redis" for entry in config.values())  # pyright: ignore[reportUnnecessaryIsInstance]


def build_stores(
    settings: Settings, config: Mapping[str, Mapping[str, Any]] | None, *, where: str = WHERE
) -> dict[str, Store]:
    """Every store, by name (see the module docstring); ConfigurationError for any problem."""
    if config is None:
        name = settings.cache_store
        if name not in DRIVERS:
            raise ConfigurationError(
                f"CACHE_STORE={name} names no store: without {where} it must be redis or memory"
            )
        options: dict[str, Any] = {"driver": name}
        if name == "redis":
            options["prefix"] = settings.cache_prefix
        return {name: _build_one(name, options, settings, where)}

    if settings.cache_store not in config:
        raise ConfigurationError(
            f"CACHE_STORE={settings.cache_store} names no store in {where} (defined: {', '.join(config) or 'none'}): "
            "set CACHE_STORE to one of them"
        )
    return {name: _build_one(name, entry, settings, where) for name, entry in config.items()}


def _build_one(name: str, entry: Mapping[str, Any], settings: Settings, where: str) -> Store:
    if not isinstance(entry, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(f"{where}: store {name!r} must be a dict of options")
    driver = entry.get("driver")
    if not isinstance(driver, str):
        raise ConfigurationError(f"{where}: store {name!r} needs a 'driver' name, redis or memory")
    if driver not in DRIVERS:
        raise ConfigurationError(f"{where}: store {name!r} has an unknown driver {driver!r} (redis or memory)")
    for option in entry:
        if option not in _OPTIONS[driver]:
            raise ConfigurationError(
                f"{where}: store {name!r} has an unknown option {option!r} "
                f"(a {driver} store takes {', '.join(sorted(_OPTIONS[driver]))})"
            )
    if driver == "memory":
        max_entries = entry.get("max_entries", settings.cache_memory_max_entries)
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ConfigurationError(f"{where}: store {name!r}: max_entries must be a whole number above 0")
        return MemoryStore(max_entries=max_entries)

    prefix = entry.get("prefix", f"{settings.cache_prefix}{name}:")
    if not isinstance(prefix, str) or not prefix:
        raise ConfigurationError(f"{where}: store {name!r}: prefix must be a non-empty string")
    timeout = entry.get("timeout", settings.cache_timeout)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or not (math.isfinite(timeout) and timeout > 0):
        raise ConfigurationError(f"{where}: store {name!r}: timeout must be a number of seconds above 0")

    url = entry.get("url")
    if url is None and settings.redis_url is not None:
        url = settings.redis_url.get_secret_value()
    if url is None:
        raise ConfigurationError(
            f"The cache store {name!r} needs REDIS_URL (or a 'url' in {where}, or CACHE_STORE=memory): "
            "set it in the environment or .env"
        )
    if not isinstance(url, str) or not url:
        raise ConfigurationError(f"{where}: store {name!r}: url must be a redis:// or rediss:// URL string")
    from bast.cache.redis_store import RedisStore

    return RedisStore(url, prefix=prefix, timeout=float(timeout))
