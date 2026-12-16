"""The `realtime` feature: the WebSocket door (`bast.realtime`) and push to channels, fanned out through Redis
(every process) or memory (this process only); and, when the GraphQL schema has a `Subscription` type, GraphQL
subscriptions over WebSocket at /graphql (`bast.realtime.graphql_ws`)."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast


class RealtimeModule(Module):
    @override
    def drivers(self, settings: Settings) -> tuple[tuple[str, str], ...]:
        return (("redis", "realtime"),) if settings.realtime_broker == "redis" else ()

    @override
    def check(self, settings: Settings) -> None:
        if settings.realtime_broker == "redis" and settings.redis_url is None:
            raise ConfigurationError(
                "'realtime' needs REDIS_URL (or REALTIME_BROKER=memory, one process only): set it in the "
                "environment or .env"
            )

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from starlette.routing import WebSocketRoute

        from bast.cors import cors_config
        from bast.realtime import PATH
        from bast.realtime.runtime import Realtime

        from bast import policies
        from bast.realtime.channels import topic_policies

        policies.ensure_registered(topic_policies())
        from bast.graphql import PATH as GRAPHQL_PATH

        schema = app.graphql_schema if app.graphql_schema.subscription is not None else None
        runtime = Realtime(app.settings, app.specs, cors_config(app.settings), schema)
        hooks.realtime = runtime
        hooks.routes = (*hooks.routes, WebSocketRoute(PATH, runtime.endpoint))
        # Subscriptions over graphql-transport-ws are part of the GraphQL door: none with it turned off (`Bast.doors`).
        # HTTP POST /graphql is a Route of its own.
        if schema is not None and "graphql" in app.doors:
            hooks.routes = (*hooks.routes, WebSocketRoute(GRAPHQL_PATH, runtime.graphql_endpoint))
        hooks.lifespans = (*hooks.lifespans, runtime.lifespan)


MODULE: Final = RealtimeModule(name="realtime", imports=("bast.realtime",), driven_by="REALTIME_BROKER=redis")
