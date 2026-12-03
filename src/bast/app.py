"""The Bast application: the ASGI app users run.

    app = Bast(modules=["shop.models", "shop.actions", "shop.policies"])

Building it (in `__init__`, no server and no database connection needed, so the CLI can import
the app for migrations):

1. settings: the given ones, else `get_settings()` (the environment and `.env`); they become the
   process-wide settings. An `app_key` shorter than 32 bytes is refused.
2. `bast.auth` and every module in `modules` are imported, registering models, actions,
   policies and event handlers; then the model registry is configured (relations mapped).
3. CRUD actions are generated for every model with `Meta.expose`.
4. Every policy a registered action names must be registered (one `ConfigurationError` lists all
   that are missing).
5. `specs` is what the app exposes: **every imported action that is not `internal`** (ruling R15),
   each guarded by its registered policy. Importing a module that declares an action is enough
   to serve it; mark actions only code may run with `internal = True`.
6. The doors are generated from `specs` (a name or route clash is a `ConfigurationError`), the
   database engine is created (it connects on first use), the feature hooks (`bast.hooks`: the
   database session and record loader, the caller step resolving credentials and organization,
   the audit log) are installed process-wide, and the routes are mounted: REST under
   `/api` (see `bast.rest`), GraphQL at `POST /graphql` (see `bast.graphql`), `GET /health`.

On shutdown the engine's connections are closed.
"""

import importlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Final

import strawberry
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route
from starlette.types import Receive, Scope, Send

from bast import actions, hooks, policies
from bast.actions import ActionSpec
from bast.audit import DatabaseAuditSink
from bast.auth.request import RequestCallerStep
from bast.crud import generate_crud
from bast.doors import served
from bast.database import Database, DatabaseRecords, DatabaseSessions
from bast.database import configure as configure_database
from bast.errors import ConfigurationError
from bast.graphql import PATH as GRAPHQL_PATH
from bast.graphql import GraphQLApp, build_schema
from bast.models import registry as models_registry
from bast.rest import build_routes, http_exception_handler, json_response, unhandled_exception_handler
from bast.settings import Settings, configure_settings, get_settings

MIN_SECRET_KEY_BYTES: Final = 32
FEATURES: Final = frozenset({"database", "auth", "organizations", "audit", "mail"})
"""The feature modules; every app has all of them on for now."""


class Bast:
    """The ASGI application serving every registered action (see the module docstring)."""

    settings: Settings
    specs: tuple[ActionSpec, ...]
    """Every action this app serves (non-internal), collected once at build; each door is generated from these."""
    graphql_schema: strawberry.Schema
    database: Database

    def __init__(self, *, modules: list[str], settings: Settings | None = None) -> None:
        self.settings = settings if settings is not None else get_settings()
        _check_secret_key(self.settings)
        database_url = self.settings.database_url
        if database_url is None:
            raise ConfigurationError("DATABASE_URL is not set (set it in the environment or .env)")
        configure_settings(self.settings)

        importlib.import_module("bast.auth")  # built-in account models, actions and policies
        for name in modules:
            importlib.import_module(name)
        models_registry.configure()
        for model in list(models_registry.models.values()):
            if model.__bast__.expose:
                generate_crud(model)

        policies.ensure_registered(spec.policy for spec in actions.registry.values())
        self.specs = served(actions.registry.values())
        # Route and name clashes are configuration errors too, raised before any side effect.
        self.graphql_schema = build_schema(self.specs, max_depth=self.settings.graphql_max_depth)
        routes = self._routes()

        self.database = configure_database(database_url)
        hooks.install(
            hooks.Hooks(
                features=FEATURES,
                session=DatabaseSessions(),
                records=DatabaseRecords(),
                callers=(RequestCallerStep(self.settings),),
                audit=DatabaseAuditSink(),
            )
        )
        self._starlette = Starlette(
            routes=routes,
            exception_handlers={HTTPException: http_exception_handler, Exception: unhandled_exception_handler},
            lifespan=self._lifespan,
        )
        self._starlette.router.redirect_slashes = False

    def _routes(self) -> list[BaseRoute]:
        graphql_methods = ["GET", "POST"] if self.settings.graphql_ide else ["POST"]
        return [
            Route("/health", _health, methods=["GET"]),
            *build_routes(self.specs, self.settings),
            Route(GRAPHQL_PATH, GraphQLApp(self.graphql_schema, self.settings), methods=graphql_methods),
        ]

    @asynccontextmanager
    async def _lifespan(self, app: Starlette) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await self.database.engine.dispose()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._starlette(scope, receive, send)


async def _health(request: Request) -> Response:
    return json_response({"status": "ok"})


def _check_secret_key(settings: Settings) -> None:
    if settings.app_key is None:
        raise ConfigurationError("APP_KEY is not set: it signs access tokens (set it in the environment or .env)")
    if len(settings.app_key.get_secret_value().encode()) < MIN_SECRET_KEY_BYTES:
        raise ConfigurationError(f"APP_KEY must be at least {MIN_SECRET_KEY_BYTES} bytes long")
