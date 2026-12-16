"""The `realtime` feature: the WebSocket door (`bast.realtime`) and push to channels, fanned out through Redis
(every process) or memory (this process only); and, when the GraphQL schema has a `Subscription` type, GraphQL
subscriptions over WebSocket at /graphql (`bast.realtime.graphql_ws`)."""

import logging
from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast

logger = logging.getLogger("bast")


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
        if schema is not None and "graphql" not in app.doors:
            # Subscriptions over graphql-transport-ws are part of the GraphQL door: with it turned off (`Bast.doors`)
            # the runtime has no schema, so nothing is mounted at /graphql and no subscription message is queued.
            _warn_subscriptions_unserved(app)
            schema = None
        runtime = Realtime(app.settings, app.specs, cors_config(app.settings), schema)
        hooks.realtime = runtime
        hooks.routes = (*hooks.routes, WebSocketRoute(PATH, runtime.endpoint))
        if schema is not None:  # HTTP POST /graphql is a Route of its own
            hooks.routes = (*hooks.routes, WebSocketRoute(GRAPHQL_PATH, runtime.graphql_endpoint))
        hooks.lifespans = (*hooks.lifespans, runtime.lifespan)


def _warn_subscriptions_unserved(app: "Bast") -> None:
    """Warn, once at start-up, that the app's GraphQL subscriptions are not served: the GraphQL door is off."""
    from bast.doors import shown_doors
    from bast.graphql import subscription_fields

    logger.warning(
        "The GraphQL door is turned off (%s), so these GraphQL subscriptions are not served: %s",
        shown_doors(app.doors),
        ", ".join(subscription_fields(app.graphql_schema)),
    )


MODULE: Final = RealtimeModule(name="realtime", imports=("bast.realtime",), driven_by="REALTIME_BROKER=redis")
