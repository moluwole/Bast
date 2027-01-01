"""Installing the `views` feature into an app (`bast.modules.views`)."""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Final

from starlette.routing import BaseRoute, Route

from bast import actions
from bast.actions import runs_with
from bast.errors import ConfigurationError
from bast.graphql import PATH as GRAPHQL_PATH
from bast.hooks import Hooks
from bast.rest import PREFIX as REST_PREFIX
from bast.views import pages
from bast.views.cookies import cookie_names
from bast.views.engine import Templates
from bast.views.runtime import ViewsRuntime
from bast.views.static import StaticFiles

if TYPE_CHECKING:
    from bast.app import Bast
    from bast.views.sessions import SessionStore

logger = logging.getLogger("bast.views")

_RESERVED: Final = frozenset({"/health", "/ready", GRAPHQL_PATH, "/mcp"})


def install(app: "Bast", hooks: Hooks) -> None:
    settings = app.settings
    cwd = Path.cwd()
    templates_dir = cwd / settings.views_templates_dir
    static = StaticFiles.load(cwd / settings.views_static_dir, settings.static_url, debug=settings.debug)
    if not templates_dir.is_dir() and "views_templates_dir" in settings.model_fields_set:
        # Set, but missing: read relative to where the app starts, so started elsewhere only Bast's own are found.
        logger.warning(
            "No templates directory at %s (VIEWS_TEMPLATES_DIR, relative to %s): only Bast's own templates are used",
            templates_dir,
            cwd,
        )
    templates = Templates(templates_dir if templates_dir.is_dir() else None, debug=settings.debug)
    templates.add_global("static", static.url)

    sessions: SessionStore | None = None
    own_specs = ()
    if "auth" in hooks.features:
        from bast.views.sessions import DatabaseSessions, RedisSessions
        from bast.views.signin import OWN_ACTIONS

        if settings.session_store == "redis":
            assert settings.redis_url is not None  # `check` refused its absence
            redis_sessions = RedisSessions(settings.redis_url.get_secret_value())
            hooks.shutdown = (*hooks.shutdown, redis_sessions.close)
            sessions = redis_sessions
        else:
            sessions = DatabaseSessions()
        own_specs = tuple(
            spec for name in OWN_ACTIONS if (spec := actions.registry.get(name)) is not None and runs_with(spec, hooks.features)
        )
    cross_site = None if app.csrf_config is None else replace(app.csrf_config, exempt_credentials=False)
    names = cookie_names(settings)
    if sessions is not None and not names.secure:
        hooks.lifespans = (*hooks.lifespans, _warn_development_cookies)  # said when serving, not by every CLI command
    login = next((spec for spec in app.specs if spec.name == "login" and spec.overrides is not None), None)
    runtime = ViewsRuntime(
        templates=templates, static=static, cookies=names, sessions=sessions, cross_site=cross_site, login=login
    )
    hooks.views = runtime
    app.page_specs = own_specs

    specs = list(pages.registry.values())
    if sessions is not None:
        from bast.views.signin import routes as builtin_routes

        taken = {(spec.method, spec.path): spec for spec in specs}
        for spec in builtin_routes(hooks.features):
            clash = taken.get((spec.method, spec.path))
            if clash is not None:
                raise ConfigurationError(
                    f"Page route clash: {spec.method} {spec.path} ({clash.name}) is a built-in sign-in route"
                )
            specs.append(spec)
    _check_paths(specs, settings.static_url, hooks.routes)
    door = pages.PageDoor(runtime, settings, app.specs, own_specs)
    static_route: BaseRoute = Route(f"{settings.static_url}/{{path:path}}", static.serve, methods=["GET"])
    hooks.routes = (*hooks.routes, static_route, *door.routes(specs))


@asynccontextmanager
async def _warn_development_cookies() -> AsyncGenerator[None]:
    logger.warning(
        "DEBUG is on with a plain-http localhost APP_URL: session cookies are sent without Secure and the __Host- "
        "prefix. Never run a deployed app this way"
    )
    yield


def _check_paths(specs: list[pages.PageSpec], static_url: str, existing: tuple[BaseRoute, ...]) -> None:
    """A page may not take a path another door serves (`/api`, GraphQL, health, MCP, static files, a module's own
    route): it would never be reached, or would shadow it."""
    taken = set(_RESERVED)
    for route in existing:
        path = getattr(route, "path", None)
        if isinstance(path, str):
            taken.add(path)
    for spec in specs:
        path = spec.path
        if (
            path in taken
            or path == REST_PREFIX
            or path.startswith(f"{REST_PREFIX}/")
            or path == static_url
            or path.startswith(f"{static_url}/")
        ):
            raise ConfigurationError(f"Page {spec.name}: {spec.method} {path} is a path another door serves")
