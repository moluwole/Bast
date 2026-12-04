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
        if schedule:
            _check_retention(app.settings)
        runtime = build_runtime(app.settings)
        runtime.schedule = schedule
        hooks.jobs = runtime
        hooks.shutdown = (*hooks.shutdown, runtime.close)
        register_handler()


def _check_retention(settings: Settings) -> None:
    """A finished job's status must outlive the catch-up hour: the queue refuses a scheduled fire's
    job id again only while that job, or its status, is kept (see `bast.jobs.scheduler`)."""
    from bast.jobs.scheduler import MAX_CATCH_UP_MINUTES

    least = MAX_CATCH_UP_MINUTES * 60
    if settings.job_status_retention < least:
        raise ConfigurationError(
            f"JOB_STATUS_RETENTION must be at least {least} seconds (the scheduler's catch-up hour) "
            f"when config/schedule.py has entries; it is {settings.job_status_retention}"
        )


MODULE: Final = JobsModule(name="jobs", imports=("bast.jobs",), driven_by="QUEUE_DRIVER=redis")
