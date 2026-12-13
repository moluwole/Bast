"""The `views` feature: server-rendered pages, templates, static files and (with `auth`) cookie sign-in.

See `bast.views`. Needs the `views` extra (Jinja2); the cookie sign-in needs `auth` too, and `SESSION_STORE=redis`
needs `REDIS_URL` and the `redis` package.
"""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast


def _check_path(name: str, value: str) -> None:
    if (
        not value.startswith("/")
        or value.startswith("//")
        or (len(value) > 1 and value.endswith("/"))
        or any(char in value for char in " ?#\\{}")
        or not value.isprintable()
    ):
        raise ConfigurationError(f"{name} must be a path such as '/static' (a leading '/', no trailing '/'), got {value!r}")


class ViewsModule(Module):
    @override
    def drivers(self, settings: Settings) -> tuple[tuple[str, str], ...]:
        return (("redis", "rate-limits"),) if settings.session_store == "redis" else ()

    @override
    def check(self, settings: Settings) -> None:
        _check_path("STATIC_URL", settings.static_url)
        if settings.static_url == "/":
            raise ConfigurationError("STATIC_URL cannot be '/': static files need a path of their own, such as '/static'")
        _check_path("SIGN_IN_PATH", settings.sign_in_path)
        if "frame-ancestors" not in settings.views_csp.lower():
            raise ConfigurationError(
                "VIEWS_CSP must contain a frame-ancestors directive (for example \"frame-ancestors 'none'\"): "
                "without it any site could frame the app's pages"
            )
        if any(char in settings.views_csp for char in "\r\n"):
            raise ConfigurationError("VIEWS_CSP must be one line")
        if settings.session_store == "redis" and settings.redis_url is None:
            raise ConfigurationError("SESSION_STORE=redis needs REDIS_URL: set it in the environment or .env")

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.views.install import install

        install(app, hooks)


MODULE: Final = ViewsModule(
    name="views",
    packages=(("jinja2", "views"),),
    imports=("bast.views",),
    imports_with=(("auth", "bast.views.signin"),),
    driven_by="SESSION_STORE=redis",
)
