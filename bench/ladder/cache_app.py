"""The cache rung: one Bast app twice, with `Meta.cached` off and on. Not a rung of the ladder (no FastAPI twin).

    LADDER_CACHE=on CACHE_STORE=memory DATABASE_URL=... APP_KEY=... granian --interface asgi --factory bench.ladder.cache_app:from_env

Both variants are rung 4 (database, auth, organizations) plus the `cache` feature, with the same model, policies,
routes and rows: only `Meta.cached` differs. The tables are the same as rung 4's, so the seed is rung 4's.
"""

import os
from typing import Final

from bast import Bast, Settings
from bench.ladder.common import CACHE_FEATURES, CACHE_VARIANTS

_PACKAGE: Final = "bench.ladder.bast_rungs"

MODULES: Final[dict[str, tuple[str, ...]]] = {
    "off": ("orders_uncached", "cache_policies"),
    "on": ("orders_cached", "cache_policies"),
}


def create_app(variant: str, settings: Settings | None = None) -> Bast:
    """The app of `variant` ("off": no `Meta.cached`, "on": cached); `settings` default to the environment."""
    if variant not in CACHE_VARIANTS:
        raise ValueError(f"The cache rung has variants {CACHE_VARIANTS}, not {variant!r}")
    return Bast(modules=[f"{_PACKAGE}.{name}" for name in MODULES[variant]], features=CACHE_FEATURES, settings=settings)


def from_env() -> Bast:
    """`create_app` for the variant named by `LADDER_CACHE` (an app factory for Granian and `panther --app`)."""
    return create_app(os.environ["LADDER_CACHE"])
