"""The `jobs` feature: actions queued to run later, outside the request that asked for them."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast


async def _close() -> None:
    """Release what the feature holds (a Redis client, once the runtime opens one)."""


class JobsModule(Module):
    @override
    def drivers(self, settings: Settings) -> tuple[tuple[str, str], ...]:
        return (("redis", "jobs"),) if settings.queue_driver == "redis" else ()

    @override
    def check(self, settings: Settings) -> None:
        if settings.queue_driver == "redis" and settings.redis_url is None:
            raise ConfigurationError(
                "'jobs' needs REDIS_URL (or QUEUE_DRIVER=memory): set it in the environment or .env"
            )

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        # `hooks.jobs` is filled in as the worker arrives (`hooks.actors` is the `auth` feature's).
        hooks.shutdown = (*hooks.shutdown, _close)


MODULE: Final = JobsModule(name="jobs", imports=("bast.jobs",), driven_by="QUEUE_DRIVER=redis")
