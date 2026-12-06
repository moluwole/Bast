"""Report caching (`cache_ttl`, `bast.reports.cache`): a result is reused for a short while, per
organization, caller and inputs, and only once the pipeline has loaded records and checked the policy."""

import enum
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Bast
from bast._context import Actor, Context, context
from bast.organizations import Membership
from bast.actions import spec_for
from bast.reports import Column, Report, ReportData, cache
from bast.reports.report import _cache_inputs  # pyright: ignore[reportPrivateUsage]
from tests.reports.test_doors import (
    SYSTEM,
    _build,  # pyright: ignore[reportPrivateUsage]
    _settings,  # pyright: ignore[reportPrivateUsage]
    _tables,  # pyright: ignore[reportPrivateUsage]
    make_member,
    make_orders,
)

COUNT = "/api/reports/cached-order-count"


@pytest.fixture(autouse=True)
def empty_cache() -> Iterator[None]:
    """Each test starts and ends with nothing stored (the store is per process, shared by tests)."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    async for built in _tables(_build(tmp_path)):
        yield built


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def count(client: httpx.AsyncClient, auth: dict[str, str], **params: Any) -> tuple[int, str]:
    """(orders counted, generated_at) of the cached report, which must answer 200."""
    response = await client.post(COUNT, json=params, headers=auth)
    assert response.status_code == 200, response.text
    body = response.json()
    return body["rows"][0]["orders"], body["generated_at"]


def ctx_of(org: int | None, actor: Actor) -> Context:
    return Context(actor=actor, organization_id=org)


def data(n: int) -> ReportData:
    now = datetime.now(UTC)
    return ReportData(report="r", kind="rows", generated_at=now, truncated=False, columns=[], rows=[{"n": n}])


OWNER = Actor(type="user", id="1", roles=frozenset({"owner"}))


# --- through the doors ----------------------------------------------------------------------------


async def test_second_call_is_a_hit(client: httpx.AsyncClient) -> None:
    org, _, auth = await make_member("owner@shop.io")
    await make_orders(org, ("10", "pending", None))
    first = await count(client, auth)
    assert first[0] == 1

    await make_orders(org, ("20", "pending", None), name="Bob")
    assert await count(client, auth) == first  # the stored result: same generated_at, the old count
    # Other inputs are another entry.
    assert (await count(client, auth, status="pending"))[0] == 2


async def test_ttl_expiry(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    org, _, auth = await make_member("owner@shop.io")
    await make_orders(org, ("10", "pending", None))
    first = await count(client, auth)
    await make_orders(org, ("20", "pending", None), name="Bob")

    now = cache._now()  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(cache, "_now", lambda: now + 59)
    assert await count(client, auth) == first
    monkeypatch.setattr(cache, "_now", lambda: now + 61)
    later = await count(client, auth)
    assert later[0] == 2 and later[1] != first[1]


async def test_org_never_gets_another_orgs_entry(client: httpx.AsyncClient) -> None:
    org1, _, auth1 = await make_member("one@shop.io")
    await make_orders(org1, ("10", "pending", None), ("11", "pending", None))
    org2, _, auth2 = await make_member("two@shop.io")
    await make_orders(org2, ("99", "pending", None), name="Zed")

    assert (await count(client, auth1))[0] == 2
    assert (await count(client, auth2))[0] == 1
    assert (await count(client, auth1))[0] == 2


async def test_record_parameter_is_keyed_by_its_id(client: httpx.AsyncClient) -> None:
    org, _, auth = await make_member("owner@shop.io")
    ada = await make_orders(org, ("10", "pending", None))
    bob = await make_orders(org, ("20", "approved", None), ("30", "approved", None), name="Bob")
    url = "/api/reports/cached-customer-orders"

    first = (await client.post(url, json={"customer_id": ada}, headers=auth)).json()
    second = (await client.post(url, json={"customer_id": bob}, headers=auth)).json()
    assert len(first["rows"]) == 1 and len(second["rows"]) == 2
    again = (await client.post(url, json={"customer_id": ada}, headers=auth)).json()
    assert again == first


async def test_optional_record_parameter_given_or_not(client: httpx.AsyncClient) -> None:
    org, _, auth = await make_member("owner@shop.io")
    ada = await make_orders(org, ("10", "pending", None))
    await make_orders(org, ("20", "approved", None), ("30", "approved", None), name="Bob")
    url = "/api/reports/cached-maybe-customer"

    everyone = await client.post(url, json={}, headers=auth)
    one = await client.post(url, json={"customer_id": ada}, headers=auth)
    assert everyone.status_code == 200 and one.status_code == 200, (everyone.text, one.text)
    assert everyone.json()["rows"] == [{"orders": 3}] and one.json()["rows"] == [{"orders": 1}]
    assert (await client.post(url, json={}, headers=auth)).json() == everyone.json()


async def test_policy_runs_on_a_hit(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.apps import reportshop

    org, user_id, auth = await make_member("owner@shop.io")
    await make_orders(org, ("10", "pending", None))
    await count(client, auth)  # the cache now holds the owner's entry

    # Same caller, same key, an entry waiting: the policy still decides.
    monkeypatch.setitem(reportshop.CACHED_OPEN, "open", False)
    refused = await client.post(COUNT, json={}, headers=auth)
    assert refused.status_code == 403, refused.text
    monkeypatch.setitem(reportshop.CACHED_OPEN, "open", True)
    await count(client, auth)

    # The owner becomes a plain member, whom the policy refuses.
    async with context(actor=SYSTEM, org=org):
        membership = await Membership.where(user_id=user_id, organization_id=org).first()
        assert membership is not None
        membership.role = "member"
        await membership.save()
    demoted = await client.post(COUNT, json={}, headers=auth)
    assert demoted.status_code == 403, demoted.text
    assert demoted.json()["error"]["code"] == "forbidden"


async def test_run_from_a_job_uses_the_cache(app: Bast) -> None:
    from tests.apps.reportshop import CachedOrderCount

    org, user_id, _ = await make_member("owner@shop.io")
    await make_orders(org, ("10", "pending", None))
    owner = Actor(type="user", id=str(user_id), roles=frozenset({"owner"}))
    async with context(actor=owner, org=org):
        first = await CachedOrderCount.run()
    await make_orders(org, ("20", "pending", None), name="Bob")
    async with context(actor=owner, org=org):
        assert await CachedOrderCount.run() == first


async def test_new_app_starts_with_an_empty_cache(app: Bast, tmp_path: Path) -> None:
    await cache.remember("left over", 60, _counting([]))
    assert cache._store  # pyright: ignore[reportPrivateUsage]
    Bast(modules=[], features=("database", "reports"), settings=_settings(tmp_path))
    assert not cache._store  # pyright: ignore[reportPrivateUsage]


class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"


async def test_any_parameter_type_makes_a_key(app: Bast) -> None:
    class Typed(Report):
        """Parameters of types plain JSON has no form for."""

        policy = "public"
        columns = (Column("tag"),)
        cache_ttl = 60

        async def query(self, ctx: Context, tag: uuid.UUID, colour: Colour, at: time) -> Any:
            return [{"tag": f"{tag} {colour.value} {at}"}]

    spec = spec_for(Typed)
    one, two = uuid.uuid4(), uuid.uuid4()
    base = {"tag": one, "colour": Colour.RED, "at": time(9, 30)}
    keys = {
        cache.cache_key(spec.name, ctx_of(1, OWNER), _cache_inputs(spec, inputs))
        for inputs in (base, base | {"tag": two}, base | {"colour": Colour.BLUE}, base | {"at": time(10)})
    }
    assert len(keys) == 4
    assert _cache_inputs(spec, base) == {"tag": str(one), "colour": "red", "at": "09:30:00"}

    org = (await make_member("owner@shop.io"))[0]
    async with context(actor=SYSTEM, org=org):
        first = await Typed.run(tag=str(one), colour="red", at="09:30")
        assert await Typed.run(tag=one, colour=Colour.RED, at=time(9, 30)) is first
        assert (await Typed.run(tag=str(two), colour="red", at="09:30")).rows == [{"tag": f"{two} red 09:30:00"}]


# --- the key --------------------------------------------------------------------------------------


def test_key_separates_organizations_callers_and_inputs() -> None:
    base = cache.cache_key("r", ctx_of(1, OWNER), {"a": 1, "b": "x"})
    assert base == cache.cache_key("r", ctx_of(1, OWNER), {"b": "x", "a": 1})  # dict order does not count
    assert len(base) == 64 and int(base, 16) >= 0  # SHA-256, hex
    roles = Actor(type="user", id="1", roles=frozenset({"admin", "owner"}))
    assert cache.cache_key("r", ctx_of(1, roles), {}) == cache.cache_key(
        "r", ctx_of(1, Actor(type="user", id="1", roles=frozenset({"owner", "admin"}))), {}
    )
    others = [
        cache.cache_key("other", ctx_of(1, OWNER), {"a": 1, "b": "x"}),
        cache.cache_key("r", ctx_of(2, OWNER), {"a": 1, "b": "x"}),
        cache.cache_key("r", ctx_of(None, OWNER), {"a": 1, "b": "x"}),
        cache.cache_key("r", ctx_of(1, Actor(type="user", id="2", roles=OWNER.roles)), {"a": 1, "b": "x"}),
        cache.cache_key("r", ctx_of(1, Actor(type="api_key", id="1", roles=OWNER.roles)), {"a": 1, "b": "x"}),
        cache.cache_key("r", ctx_of(1, roles), {"a": 1, "b": "x"}),
        cache.cache_key("r", ctx_of(1, OWNER), {"a": 2, "b": "x"}),
        cache.cache_key("r", ctx_of(1, OWNER), {"a": 1}),
    ]
    assert len({base, *others}) == len(others) + 1


# --- the store ------------------------------------------------------------------------------------


def _counting(calls: list[int]) -> Any:
    async def compute() -> ReportData:
        calls.append(1)
        return data(len(calls))

    return compute


async def test_lru_evicts_oldest_beyond_max_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache, "MAX_ENTRIES", 2)
    a: list[int] = []
    b: list[int] = []
    c: list[int] = []
    await cache.remember("a", 60, _counting(a))
    await cache.remember("b", 60, _counting(b))
    await cache.remember("a", 60, _counting(a))  # a hit: "a" is now the most recent
    await cache.remember("c", 60, _counting(c))  # "b", the oldest, goes
    assert list(cache._store) == ["a", "c"]  # pyright: ignore[reportPrivateUsage]
    await cache.remember("b", 60, _counting(b))
    assert (len(a), len(b), len(c)) == (1, 2, 1)


async def test_errors_are_not_cached() -> None:
    calls: list[int] = []

    async def flaky() -> ReportData:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the database went away")
        return data(len(calls))

    with pytest.raises(RuntimeError):
        await cache.remember("k", 60, flaky)
    assert "k" not in cache._store  # pyright: ignore[reportPrivateUsage]
    first = await cache.remember("k", 60, flaky)
    assert await cache.remember("k", 60, flaky) is first and len(calls) == 2


async def test_expired_entries_are_dropped_when_one_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    now = cache._now()  # pyright: ignore[reportPrivateUsage]
    await cache.remember("short", 5, _counting([]))
    await cache.remember("long", 600, _counting([]))
    monkeypatch.setattr(cache, "_now", lambda: now + 10)
    await cache.remember("new", 60, _counting([]))
    assert list(cache._store) == ["long", "new"]  # pyright: ignore[reportPrivateUsage]

