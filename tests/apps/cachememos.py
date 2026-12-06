"""An app with the `cache` feature on (memory store) and cached actions: a tenant model whose generated `list` and
`get` are cached (`Meta.cached`) and which holds a hidden field, and hand-written cached actions that count how
often they really run.

It declares its model itself, so it is built with the `fresh_process` fixture: importing it again registers the
model, its policies and actions inside that test's registry snapshot.
"""

from typing import Any

from bast import Action, Context, Model, field, policy
from bast._context import Actor
from bast.app import Bast
from bast.cache import Cached
from bast.settings import Settings
from tests.conftest import ALL_FEATURES

FEATURES = (*ALL_FEATURES, "cache")

CALLS: dict[str, int] = {}
"""How many times each counted action's `handle` ran."""

SWITCH: dict[str, bool] = {"deny": False}
"""Flip `deny` to make every memo policy refuse."""


class Memo(Model):
    title: str
    locked: bool = False
    pin: str = field(hidden=True, read_only=False, default="pin-0000-never-cached")

    class Meta:
        expose = ["list", "get", "create", "update"]
        cached = Cached(ttl=60)


def _allowed(actor: Actor, record: Any | None) -> bool:
    if SWITCH["deny"] or not actor.roles:
        return False
    return record is None or not record.locked


for _op in ("list", "get", "create", "update"):
    policy(f"memos.{_op}")(_allowed)
policy("memos.stats")(_allowed)


def _count(name: str) -> None:
    CALLS[name] = CALLS.get(name, 0) + 1


class MemoStats(Action):
    """Count the organization's memos with a title prefix."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=(Memo,))

    async def handle(self, ctx: Context, prefix: str = "") -> dict[str, Any]:
        _count("stats")
        memos = await Memo.query().get()
        return {"count": sum(1 for memo in memos if memo.title.startswith(prefix)), "org": ctx.organization_id}


class WhoAmI(Action):
    """Say who is asking (cached per caller, as every action result is)."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=())

    async def handle(self, ctx: Context) -> dict[str, Any]:
        _count("whoami")
        return {"actor": ctx.actor.id, "roles": sorted(ctx.actor.roles)}


class Ping(Action):
    """Answer anyone, the same way."""

    policy = "public"
    mutates = False
    cached = Cached(ttl=60, tags=(), public=True, http_max_age=30)

    async def handle(self, ctx: Context) -> dict[str, str]:
        _count("ping")
        return {"reply": "pong"}


class Fragile(Action):
    """Fail, unless told not to."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=())

    async def handle(self, ctx: Context, fail: bool = True) -> dict[str, bool]:
        _count("fragile")
        if fail:
            raise RuntimeError("fragile failed")
        return {"ok": True}


def create_app(settings: Settings | None = None) -> Bast:
    return Bast(modules=[__name__], features=FEATURES, settings=settings)
