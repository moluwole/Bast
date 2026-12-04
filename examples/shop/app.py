"""The shop as an ASGI app.

    DATABASE_URL=sqlite+aiosqlite:///shop.db APP_KEY=... \\
        panther --app examples.shop.app:app run

`app` is built when this module is imported, from the environment (and `.env`) and the features in
`config/app.py` next to this file (and, for `panther scheduler`, the recurring jobs in
`config/schedule.py` there). `create_app()` builds another one from explicit settings (tests,
scripts): `panther --app examples.shop.app:create_app run` works too.
"""

from bast import Bast, Settings

MODULES = [f"{__package__}.models", f"{__package__}.policies", f"{__package__}.actions"]


def create_app(settings: Settings | None = None) -> Bast:
    """The shop app; `settings` default to the environment (and `.env`). The features and the
    schedule are the shop's own (`config/app.py` and `config/schedule.py` in this package),
    whatever the working directory."""
    return Bast(modules=MODULES, config_package=f"{__package__}.config", settings=settings)


app = create_app()
