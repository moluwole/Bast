"""The `observability` feature: traces, metrics, readiness and structured logs for a running app."""

from typing import TYPE_CHECKING, Final, override

from sqlalchemy.ext.asyncio import AsyncEngine

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class ObservabilityModule(Module):
    """Installs the request middleware (request id, HTTP span and duration), the action middleware (action span and
    duration), `GET /ready`, with `jobs` the job instruments, and with `database` the pool gauge.

    It installs before `database` and `jobs`, so only the route is built here; its checks read the
    database and the queue driver when a request arrives."""

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.middleware import Middleware
        from bast.observability.actions import action_telemetry
        from bast.observability.http import RequestTelemetry
        from bast.observability.ready import ready_route

        hooks.middleware = (*hooks.middleware, Middleware(RequestTelemetry))  # no doors: probes are counted too
        hooks.action_middleware = (*hooks.action_middleware, action_telemetry)
        hooks.routes = (*hooks.routes, ready_route(app))
        if "jobs" in app.features:  # without `observability` `install_modules` has already cleared them
            from bast.jobs.runtime import set_instruments
            from bast.observability.jobs import JobInstruments

            set_instruments(JobInstruments())  # only sets what the jobs code checks: its runtime installs later
        if "database" in app.features:
            from bast.observability.pool import register_pool_gauge

            def engine() -> AsyncEngine | None:
                try:
                    return app.database.engine  # the database installs after this module: read it when asked
                except ConfigurationError:
                    return None

            register_pool_gauge(engine)


MODULE: Final = ObservabilityModule(
    name="observability",
    packages=(("opentelemetry", "otel"),),
    imports=("bast.observability",),
)
