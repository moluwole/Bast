"""The `ai` feature: named models from `config/ai.py`, each behind a provider's driver. It needs no other
feature, and nothing of it is imported when it is off.

The usage store follows the features: with `database`, usage rows and per-organization limits in tables (their
models and `set_ai_limit` load with `database`, through `imports_with`); without it, with jobs on Redis, a total
per month in Redis; with neither, log lines only, so `AI_USAGE_LIMIT` is refused then (nothing could enforce it
across processes)."""

import logging
from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from bast.ai.usage_store import UsageStore
    from bast.app import Bast


class AiModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.ai.config import build_config, build_drivers
        from bast.ai.state import AiRuntime
        from bast.config import load_ai_config

        package = app.config_package
        raw = load_ai_config(package) if package is not None else None
        if raw is None:
            where = f"{(package or 'config').replace('.', '/')}/ai.py"
            raise ConfigurationError(f"'ai' needs {where}: define providers and models there")
        config = build_config(raw, app.settings)
        usage = _usage_store(app.features, app.settings)  # a limit with no shared store stops startup here
        limited = bool(app.settings.ai_usage_limit)
        drivers, capabilities = build_drivers(config, limited=limited)  # a bad provider or model stops startup here
        hooks.ai = AiRuntime(config=config, drivers=drivers, usage=usage, model_capabilities=capabilities)

        async def close() -> None:
            from bast.ai.calling import finish_writes

            await finish_writes()  # usage writes of cancelled callers land before their store closes
            for driver in drivers.values():
                try:
                    await driver.close()
                except Exception as exc:  # a package driver's: the usage drain still runs
                    logger.warning(
                        "AI driver %s failed to close (%s); shutdown carries on", driver.name, type(exc).__name__
                    )
            closing = getattr(usage, "close", None)
            if closing is not None:
                await closing()

        hooks.shutdown = (*hooks.shutdown, close)


def _usage_store(features: frozenset[str], settings: Settings) -> "UsageStore":
    from bast.ai.usage_store import DatabaseUsage, LogUsage, RedisUsage, single_writer

    limit = settings.ai_usage_limit or None  # 0 is no limit
    if "database" in features:
        return DatabaseUsage(limit=limit, single_writer=single_writer(settings.database_url))
    if "jobs" in features and settings.queue_driver == "redis" and settings.redis_url is not None:
        return RedisUsage(settings.redis_url.get_secret_value(), limit=limit)
    if limit is not None:
        raise ConfigurationError("AI_USAGE_LIMIT needs a shared store: turn on 'database', or run jobs on Redis")
    return LogUsage()


MODULE: Final = AiModule(
    name="ai", imports=(), imports_with=(("database", "bast.ai.models"), ("database", "bast.ai.actions"))
)
