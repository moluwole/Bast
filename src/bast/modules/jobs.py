"""The `jobs` feature: actions queued to run later, outside the request that asked for them."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast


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
        from bast.config import load_schedule
        from bast.jobs.runtime import build_runtime, register_handler
        from bast.jobs.schedule import check_schedule

        # Who a job runs as is looked up through `hooks.actors` (the `auth` feature's).
        # A bad schedule stops the app here, before the queue driver is built.
        package = app.config_package  # None: features given in code, so no schedule file is imported
        schedule = check_schedule(load_schedule(package) if package is not None else (), app.features)
        runtime = build_runtime(app.settings)
        runtime.schedule = schedule
        hooks.jobs = runtime
        hooks.shutdown = (*hooks.shutdown, runtime.close)
        register_handler()


MODULE: Final = JobsModule(name="jobs", imports=("bast.jobs",), driven_by="QUEUE_DRIVER=redis")
