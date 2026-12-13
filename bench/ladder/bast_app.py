"""The Bast side of the ladder: `create_app(rung)` builds the app of one rung.

    LADDER_RUNG=3 DATABASE_URL=... APP_KEY=... granian --interface asgi --factory bench.ladder.bast_app:from_env

Nothing is built at import. Settings (DATABASE_URL, APP_KEY) come from the environment or the
`settings` argument. The tables are the ones `panther migration:create` generates for the app of
that rung (`APP_MODULE=bench.ladder.bast_app:from_env LADDER_RUNG=3 panther migration:create`).
At rung 7 (`views`) the app reads its templates from `bench/ladder/templates` wherever the process
runs: `create_app` sets `VIEWS_TEMPLATES_DIR` to that absolute path.
"""

import os
from pathlib import Path
from typing import Final

from bast import Bast, Settings
from bast.settings import get_settings
from bench.ladder.common import FEATURES, RUNGS

_PACKAGE: Final = "bench.ladder.bast_rungs"
TEMPLATES: Final = Path(__file__).resolve().parent / "templates"
"""The templates of rung 7's page, shared with the FastAPI twin."""

MODULES: Final[dict[int, tuple[str, ...]]] = {
    1: ("quote",),
    2: ("shop_models", "open_policies", "approve"),
    3: ("shop_models", "policies", "approve"),
    4: ("shop_models", "policies", "scopes", "approve"),
    5: ("shop_models", "policies", "scopes", "approve_and_emit", "events"),
    6: ("shop_models", "policies", "scopes", "approve_and_queue", "events", "notify"),
    7: ("shop_models", "policies", "scopes", "approve_and_emit", "events", "orders_page"),
}
"""The modules each rung imports (see `bench.ladder.bast_rungs`)."""


def create_app(rung: int, settings: Settings | None = None) -> Bast:
    """The Bast app of `rung` (1-7); `settings` default to the environment (and `.env`)."""
    if rung not in RUNGS:
        raise ValueError(f"The ladder has rungs {RUNGS[0]}-{RUNGS[-1]}, not {rung}")
    if "views" in FEATURES[rung]:
        base = settings if settings is not None else get_settings()
        settings = base.model_copy(update={"views_templates_dir": str(TEMPLATES)})
    return Bast(
        modules=[f"{_PACKAGE}.{name}" for name in MODULES[rung]], features=FEATURES[rung], settings=settings
    )


def from_env() -> Bast:
    """`create_app` for the rung named by `LADDER_RUNG` (an app factory for Granian and `panther --app`)."""
    return create_app(int(os.environ["LADDER_RUNG"]))
