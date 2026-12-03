"""The Bast application: the ASGI app users run.

    app = Bast(modules=["shop.models", "shop.actions", "shop.policies"])

Building it (in `__init__`, no server and no database connection needed, so the CLI can import
the app for migrations):

1. settings: the given ones, else `get_settings()` (the `BAST_*` environment); they become the
   process-wide settings. A `secret_key` shorter than 32 bytes is refused.
2. `bast.auth` and every module in `modules` are imported, registering models, actions,
   policies and event handlers; then the model registry is configured (relations mapped).
3. CRUD actions are generated for every model with `Meta.expose`.
4. `specs` is every registered action. Every policy they name must be registered (one
   `ConfigurationError` lists all that are missing).
5. The database engine is created (it connects on first use) and the routes are built: REST under
   `/api` (see `bast.rest`), `GET /health`.

On shutdown the engine's connections are closed.
"""

import importlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Final

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route
from starlette.types import Receive, Scope, Send

from bast import actions, db, policies
from bast.actions import ActionSpec
from bast.crud import generate_crud
from bast.errors import ConfigurationError
from bast.models import registry as models_registry
from bast.rest import build_routes, http_exception_handler, json_response, unhandled_exception_handler
from bast.settings import Settings, configure_settings, get_settings

MIN_SECRET_KEY_BYTES: Final = 32


class Bast:
    """The ASGI application serving every registered action (see the module docstring)."""

    settings: Settings
    specs: tuple[ActionSpec, ...]
    """Every action this app serves, collected once at build; each door is generated from these."""
    database: db.Database

    def __init__(self, *, modules: list[str], settings: Settings | None = None) -> None:
        self.settings = settings if settings is not None else get_settings()
        _check_secret_key(self.settings)
        configure_settings(self.settings)

        importlib.import_module("bast.auth")  # built-in account models, actions and policies
        for name in modules:
            importlib.import_module(name)
        models_registry.configure()
        for model in list(models_registry.models.values()):
            if model.__bast__.expose:
                generate_crud(model)

        self.specs = tuple(actions.registry.values())
        policies.ensure_registered(spec.policy for spec in self.specs)
        routes = self._routes()  # route clashes are configuration errors too, before any side effect

        self.database = db.configure(self.settings.database_url)
        self._starlette = Starlette(
            routes=routes,
            exception_handlers={HTTPException: http_exception_handler, Exception: unhandled_exception_handler},
            lifespan=self._lifespan,
        )
        self._starlette.router.redirect_slashes = False

    def _routes(self) -> list[BaseRoute]:
        return [Route("/health", _health, methods=["GET"]), *build_routes(self.specs, self.settings)]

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
    if len(settings.secret_key.get_secret_value().encode()) < MIN_SECRET_KEY_BYTES:
        raise ConfigurationError(f"BAST_SECRET_KEY must be at least {MIN_SECRET_KEY_BYTES} bytes long")
