"""The shop as an ASGI app.

    BAST_DATABASE_URL=sqlite+aiosqlite:///shop.db BAST_SECRET_KEY=... \\
        bast --app examples.shop.app:app run

`app` is built when this module is imported, from the `BAST_*` environment. `create_app()` builds
another one from explicit settings (tests, scripts): `bast --app examples.shop.app:create_app`
works too.
"""

from bast import Bast, Settings

MODULES = [f"{__package__}.models", f"{__package__}.policies", f"{__package__}.actions"]


def create_app(settings: Settings | None = None) -> Bast:
    """The shop app; `settings` default to the `BAST_*` environment."""
    return Bast(modules=MODULES, settings=settings)


app = create_app()
