"""An app with the `cache` feature on (memory store) and cached actions: a tenant model whose generated `list` and
`get` are cached (`Meta.cached`) and which holds a hidden field, and hand-written cached actions that count how
often they really run.

It declares its model itself, so it is built with the `fresh_process` fixture: importing it again registers the
model, its policies and actions inside that test's registry snapshot.
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, TypedDict

from pydantic import BaseModel, ConfigDict, Field, NaiveDatetime, SecretStr, computed_field

from bast import Action, BigInt, Context, Model, field, policy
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


class Note(Model):
    """Not cached: its list and get still answer with an ETag (the cache feature is on)."""

    body: str

    class Meta:
        expose = ["list", "get"]


class Bulletin(Model):
    """Cached, and browsers may keep its answers for 30 seconds without asking again."""

    headline: str

    class Meta:
        expose = ["list", "get"]
        cached = Cached(ttl=60, http_max_age=30)


def _allowed(actor: Actor, record: Any | None) -> bool:
    if SWITCH["deny"] or not actor.roles:
        return False
    return record is None or not record.locked


for _op in ("list", "get", "create", "update"):
    policy(f"memos.{_op}")(_allowed)
policy("memos.stats")(_allowed)
for _resource in ("notes", "bulletins"):
    for _op in ("list", "get"):
        policy(f"{_resource}.{_op}")(_allowed)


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


class CheckCode(Action):
    """Say whether a code is the right one (a secret input: each code is its own entry)."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=())

    async def handle(self, ctx: Context, code: SecretStr) -> dict[str, bool]:
        _count("check")
        return {"ok": code.get_secret_value() == "right-code-1234"}


class Totals(BaseModel):
    count: int
    amount: Decimal


class MemoTotals(Action):
    """A typed result: callers get a `Totals`, cached or not."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=(Memo,))

    async def handle(self, ctx: Context) -> Totals:
        _count("totals")
        return Totals(count=await Memo.query().count(), amount=Decimal("10.50"))


class MemoBigTotal(Action):
    """A `BigInt` result: callers in code get an `int`, cached or not."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=(Memo,))

    async def handle(self, ctx: Context) -> BigInt:
        _count("big_total")
        return 2**63 - 1


class Shaped(BaseModel):
    """Its JSON form does not validate back into it (a computed field, extra fields forbidden)."""

    model_config = ConfigDict(extra="forbid")
    x: int

    @computed_field
    @property
    def doubled(self) -> int:
        return self.x * 2


class ShapedResult(Action):
    """A typed result that cannot be rebuilt from its JSON: hits are computed instead, never a failure."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=())

    async def handle(self, ctx: Context) -> Shaped:
        _count("shaped")
        return Shaped(x=1)


class Credentials(BaseModel):
    user: str
    token: SecretStr


class IssueCredentials(Action):
    """A result holding a secret: never stored, returned uncached."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=())

    async def handle(self, ctx: Context) -> Credentials:
        _count("credentials")
        return Credentials(user="ada", token=SecretStr("tok-secret-never-cached"))


class DictForTotals(Action):
    """Declared `-> Totals`, returns a dict: refused on every call, a miss never stored to become a hit."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=())

    async def handle(self, ctx: Context) -> Totals:
        _count("dict_for_totals")
        value: Any = {"count": 1, "amount": "1.00", "leaked_key": "undeclared-never-stored"}
        return value


class WiderTotals(Totals):
    internal_note: str


class WiderResult(Action):
    """Declared `-> Totals`, returns a subclass with an extra field: its JSON would not give the subclass back, so it is not stored."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=())

    async def handle(self, ctx: Context) -> Totals:
        _count("wider")
        return WiderTotals(count=2, amount=Decimal("2.00"), internal_note="extra-never-stored")


class TokenKeys(TypedDict):
    """A required key left out of every dump: its JSON form cannot be read back into the class."""

    count: int
    token: Annotated[str, Field(exclude=True)]


class HiddenKeyResult(Action):
    """A typed result whose JSON form cannot be read back (a required key excluded): it runs uncached."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=())

    async def handle(self, ctx: Context) -> TokenKeys:
        _count("hidden_key")
        return {"count": 3, "token": "tok-excluded"}


class Stamped(BaseModel):
    at: datetime
    local: NaiveDatetime


STAMP = datetime(2026, 1, 2, 3, 4, 5)


class StampedResult(Action):
    """A typed result holding naive datetimes: a hit gives back what a miss gives."""

    policy = "memos.stats"
    mutates = False
    cached = Cached(ttl=60, tags=())

    async def handle(self, ctx: Context) -> Stamped:
        _count("stamped")
        return Stamped(at=STAMP, local=STAMP)


def create_app(settings: Settings | None = None) -> Bast:
    return Bast(modules=[__name__], features=FEATURES, settings=settings)
