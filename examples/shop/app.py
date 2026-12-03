"""The shop as an ASGI app.

    DATABASE_URL=sqlite+aiosqlite:///shop.db APP_KEY=... \\
        bast --app examples.shop.app:app run

`app` is built when this module is imported, from the environment (and `.env`). `create_app()` builds
another one from explicit settings (tests, scripts): `bast --app examples.shop.app:create_app`
works too.
"""

from bast import Bast, Settings

MODULES = [f"{__package__}.models", f"{__package__}.policies", f"{__package__}.actions"]
FEATURES = ["database", "auth", "organizations", "audit", "mail"]


def create_app(settings: Settings | None = None) -> Bast:
    """The shop app; `settings` default to the environment (and `.env`)."""
    return Bast(modules=MODULES, features=FEATURES, settings=settings)


app = create_app()
