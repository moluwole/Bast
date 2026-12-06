"""Installing the `views` feature into an app (`bast.modules.views`)."""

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

_RESERVED: Final = frozenset({"/health", "/ready", GRAPHQL_PATH, "/mcp"})


def install(app: "Bast", hooks: Hooks) -> None:
    settings = app.settings
    cwd = Path.cwd()
    templates_dir = cwd / settings.views_templates_dir
    static = StaticFiles.load(cwd / settings.views_static_dir, settings.static_url, debug=settings.debug)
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
    runtime = ViewsRuntime(
        templates=templates, static=static, cookies=cookie_names(settings), sessions=sessions, cross_site=cross_site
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
