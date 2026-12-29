"""Report caching (`cache_ttl`, `bast.reports.cache`): a result is reused for a short while, per
organization, caller and inputs, and only once the pipeline has loaded records and checked the policy."""

import asyncio
import enum
import math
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
from bast.reports import Column, Report, ReportData, SeriesOut, cache
from bast.reports.shape import ColumnOut
from bast.reports.report import _cache_inputs  # pyright: ignore[reportPrivateUsage]
from tests.conftest import ALL_FEATURES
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
    # The features of `app`: with others the model registry starts over, and `app`'s tables are never dropped.
    Bast(modules=[], features=(*ALL_FEATURES, "reports"), settings=_settings(tmp_path))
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
        assert await Typed.run(tag=one, colour=Colour.RED, at=time(9, 30)) == first  # a hit (same generated_at)
        assert len(cache._store) == 1  # pyright: ignore[reportPrivateUsage]  # the same values gave the same key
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


def test_non_finite_floats_and_none_are_four_keys() -> None:
    """JSON has no spelling for infinity or NaN: the key must not write them all as null, at any depth."""
    values = [math.inf, -math.inf, math.nan, None]
    top = {cache.cache_key("r", ctx_of(1, OWNER), {"x": value}) for value in values}
    nested = {cache.cache_key("r", ctx_of(1, OWNER), {"p": {"xs": [1.5, value]}}) for value in values}
    assert len(top) == 4 and len(nested) == 4
    # Nor as the text a caller might send for a string parameter.
    spelled = {cache.cache_key("r", ctx_of(1, OWNER), {"x": text}) for text in ("Infinity", "-Infinity", "NaN", "inf")}
    assert not spelled & top


def test_large_integers_and_lone_surrogates_make_a_key() -> None:
    big = 2**70
    ints = {cache.cache_key("r", ctx_of(1, OWNER), {"n": n}) for n in (big, big + 1, -big, 2**63 - 1, float(big))}
    assert len(ints) == 5
    texts = {cache.cache_key("r", ctx_of(1, OWNER), {"t": t}) for t in ("\ud800", "\udfff", "\\ud800", "", "\ud800x")}
    assert len(texts) == 5
    # A character outside the BMP and the surrogate pair that spells it are different strings: different keys.
    pair = {cache.cache_key("r", ctx_of(1, OWNER), {"t": t}) for t in ("\U0001f600", chr(0xD83D) + chr(0xDE00))}
    assert len(pair) == 2


async def test_awkward_values_through_rest_are_keyed_apart(app: Bast, client: httpx.AsyncClient) -> None:
    """Values the JSON codec writes as digits (an integer past 64 bits), refuses (a lone surrogate) or writes as null (infinity, NaN)
    each get their own entry, never a 500 and never another value's result."""
    org, _, auth = await make_member("owner@shop.io")
    url = "/api/reports/cached-echo"
    bodies = [
        '{"n": "1180591620717411303424"}',  # a JSON number this long is refused by the parser; a string is read
        '{"n": "1180591620717411303425"}',
        '{"x": "inf"}',
        '{"x": "-inf"}',
        '{"x": "nan"}',
        '{"x": null}',
        '{"x": 1.5}',
    ]
    echoes: list[str] = []
    for body in bodies:
        response = await client.post(url, content=body, headers=auth | {"content-type": "application/json"})
        assert response.status_code == 200, (body, response.text)
        echoes.append(response.json()["rows"][0]["echo"])
    assert len(set(echoes)) == len(bodies), echoes
    assert len(cache._store) == len(bodies)  # pyright: ignore[reportPrivateUsage]

    # A lone surrogate is not valid JSON text, so REST refuses it before any key; from code it is a key of its own.
    refused = await client.post(url, content='{"tag": "\\ud800"}', headers=auth | {"content-type": "application/json"})
    assert refused.status_code == 422
    from tests.apps.reportshop import CachedEcho

    async with context(actor=SYSTEM, org=org):
        tags = [(await CachedEcho.run(tag=tag)).rows for tag in ("\ud800", "\udfff", "\\ud800")]
    assert len({str(rows) for rows in tags}) == 3
    assert len(cache._store) == len(bodies) + 3  # pyright: ignore[reportPrivateUsage]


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



# --- the size budget ------------------------------------------------------------------------------


def rows_of(n: int, width: int = 1) -> ReportData:
    now = datetime.now(UTC)
    columns = [ColumnOut(key=f"c{j}", label=f"C{j}", type="integer") for j in range(width)]
    return ReportData(
        report="r",
        kind="rows",
        generated_at=now,
        truncated=False,
        columns=columns,
        rows=[{f"c{j}": i for j in range(width)} for i in range(n)],
    )


def series_of(labels: int, series: int) -> ReportData:
    now = datetime.now(UTC)
    return ReportData(
        report="r",
        kind="series",
        generated_at=now,
        truncated=False,
        columns=[],
        x="x",
        labels=list(range(labels)),
        series=[SeriesOut(key=f"s{i}", label=f"S{i}", type="integer", data=[0] * labels) for i in range(series)],
    )


def _returning(value: ReportData, calls: list[int]) -> Any:
    async def compute() -> ReportData:
        calls.append(1)
        return value

    return compute


def test_the_budget_constants() -> None:
    assert cache.MAX_STORED_WEIGHT == 1_000_000
    assert cache.MAX_ENTRY_WEIGHT == 100_000
    assert cache.MAX_ENTRY_WEIGHT * 10 <= cache.MAX_STORED_WEIGHT  # one entry is a small share of the store
    assert cache.MAX_ENTRIES == 1024


def text_rows(n: int, width: int, text: str) -> ReportData:
    columns = [ColumnOut(key=f"c{j}", label=f"C{j}", type="string") for j in range(width)]
    rows = [{f"c{j}": text for j in range(width)} for _ in range(n)]
    return ReportData(report="r", kind="rows", generated_at=datetime.now(UTC), truncated=False, columns=columns, rows=rows)


def test_weight_of_a_result() -> None:
    assert cache.weight_of(rows_of(7)) == 14  # 7 cells, plus 7 rows
    assert cache.weight_of(rows_of(7, width=4)) == 35
    assert cache.weight_of(series_of(5, 3)) == 32  # 5 labels x 3 series, plus the 5 labels, plus 4 per series
    assert cache.weight_of(rows_of(0, width=4)) == 0
    assert cache.weight_of(series_of(0, 3)) == 12  # no labels, but three series


def test_a_wide_result_weighs_more_than_a_narrow_one() -> None:
    assert cache.weight_of(rows_of(100, width=12)) > cache.weight_of(rows_of(100, width=2))


def test_a_narrow_result_weighs_more_per_cell_than_a_wide_one() -> None:
    # A row costs its dict whatever its width: one column pays it for one cell, four share it.
    assert cache.weight_of(rows_of(100, width=1)) / 100 > cache.weight_of(rows_of(100, width=4)) / 400


def test_long_text_weighs_about_eight_times_short_text_of_the_same_shape() -> None:
    short = cache.weight_of(text_rows(100, 4, "abc"))
    long = cache.weight_of(text_rows(100, 4, "x" * 1024))
    assert short == 500 + (400 * 3) // 128  # 400 cells and 100 rows, plus 1,200 characters of text
    assert long == 500 + 400 * 8  # 1 KB is 8 units of 128 bytes per cell
    assert 7 <= long / short <= 9


def test_text_in_a_series_counts_in_its_labels_and_values() -> None:
    labels = ["x" * 1024] * 10
    text = ReportData(
        report="r", kind="series", generated_at=datetime.now(UTC), truncated=False, columns=[], x="x", labels=labels,
        series=[SeriesOut(key="s", label="S", type="string", data=[b"y" * 256] * 10)],
    )
    assert cache.weight_of(text) == 10 + 10 + 4 + (10 * 1024 + 10 * 256 + 2) // 128  # and the series' key and label


def split_series(splits: int, value: str) -> ReportData:
    """A series split by `value`-like text (one label), as `shape` builds it: each series' label is its key."""
    keys = [f"{i:08d}{value}" for i in range(splits)]
    return ReportData(
        report="r", kind="series", generated_at=datetime.now(UTC), truncated=False, columns=[], x="x", labels=["a"],
        series=[SeriesOut(key=key, label=key, type="integer", data=[i]) for i, key in enumerate(keys)],
    )


def test_a_split_series_weighs_its_series_and_their_keys() -> None:
    """Each series is an object of its own (about 620 bytes measured with one label): 4 units, plus its key's
    text; a label that is its key is the same text, counted once."""
    short = cache.weight_of(split_series(100, "ab"))
    long = cache.weight_of(split_series(100, "z" * 1024))
    assert short == 101 + 400 + (100 * 10) // 128
    assert long == 101 + 400 + (100 * 1032) // 128
    # Measured: 632 bytes a series with short keys, 1,646 with 1 KB keys (about 2.6 times).
    assert 2.3 <= long / short <= 2.9


async def test_stored_weight_never_exceeds_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache, "MAX_STORED_WEIGHT", 200)
    calls: list[int] = []
    for i in range(10):
        await cache.remember(f"k{i}", 60, _returning(rows_of(30), calls))  # 60 each
        assert cache.stored_weight() <= 200
        assert cache.stored_weight() == sum(cache.weight_of(d) for _, d, _ in cache._store.values())  # pyright: ignore[reportPrivateUsage]
    assert list(cache._store) == ["k7", "k8", "k9"]  # pyright: ignore[reportPrivateUsage]  # least recently used went first
    await cache.remember("series", 60, _returning(series_of(25, 3), calls))  # 112: two of the three go
    assert list(cache._store) == ["k9", "series"] and cache.stored_weight() == 172  # pyright: ignore[reportPrivateUsage]
    await cache.remember("wide", 60, _returning(rows_of(10, width=3), calls))  # 40, not 20: "k9" goes
    assert list(cache._store) == ["series", "wide"] and cache.stored_weight() == 152  # pyright: ignore[reportPrivateUsage]
    cache.clear()
    assert cache.stored_weight() == 0


async def test_a_result_over_the_entry_threshold_is_returned_not_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache, "MAX_ENTRY_WEIGHT", 20)
    calls: list[int] = []
    big = rows_of(11)  # 22
    assert await cache.remember("big", 60, _returning(big, calls)) is big
    assert "big" not in cache._store and cache.stored_weight() == 0  # pyright: ignore[reportPrivateUsage]
    await cache.remember("big", 60, _returning(big, calls))
    assert len(calls) == 2  # computed again
    await cache.remember("fits", 60, _returning(rows_of(10), calls))  # 20
    await cache.remember("fits", 60, _returning(rows_of(10), calls))
    assert len(calls) == 3 and cache.stored_weight() == 20


async def test_a_wide_result_over_the_entry_threshold_is_not_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache, "MAX_ENTRY_WEIGHT", 10)
    calls: list[int] = []
    wide = rows_of(4, width=3)  # 4 rows, but 16
    assert await cache.remember("wide", 60, _returning(wide, calls)) is wide
    assert "wide" not in cache._store and cache.stored_weight() == 0  # pyright: ignore[reportPrivateUsage]


async def test_a_few_rows_of_long_text_over_the_entry_threshold_are_not_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache, "MAX_ENTRY_WEIGHT", 100)
    calls: list[int] = []
    text = text_rows(5, 2, "x" * 2048)  # 15 cells and rows, but 160 units of text
    assert await cache.remember("text", 60, _returning(text, calls)) is text
    assert "text" not in cache._store and cache.stored_weight() == 0  # pyright: ignore[reportPrivateUsage]


async def test_expired_entries_leave_the_weight(monkeypatch: pytest.MonkeyPatch) -> None:
    now = cache._now()  # pyright: ignore[reportPrivateUsage]
    await cache.remember("short", 5, _returning(rows_of(4), []))
    monkeypatch.setattr(cache, "_now", lambda: now + 10)
    await cache.remember("short", 5, _returning(rows_of(6), []))  # the expired entry is replaced
    assert cache.stored_weight() == 12


# --- single flight --------------------------------------------------------------------------------


async def test_concurrent_misses_compute_once() -> None:
    calls: list[int] = []
    release = asyncio.Event()

    async def slow() -> ReportData:
        calls.append(1)
        await release.wait()
        return data(len(calls))

    tasks = [asyncio.create_task(cache.remember("k", 60, slow)) for _ in range(3)]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks)
    assert len(calls) == 1
    assert all(result is results[0] for result in results)
    assert not cache._inflight  # pyright: ignore[reportPrivateUsage]


async def test_a_leader_that_fails_leaves_the_waiters_to_compute() -> None:
    calls: list[str] = []
    release = asyncio.Event()

    async def failing() -> ReportData:
        calls.append("leader")
        await release.wait()
        raise RuntimeError("the database went away")

    async def working() -> ReportData:
        calls.append("waiter")
        return data(7)

    leader = asyncio.create_task(cache.remember("k", 60, failing))
    await asyncio.sleep(0)
    waiter = asyncio.create_task(cache.remember("k", 60, working))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(RuntimeError):
        await leader
    assert (await waiter).rows == [{"n": 7}]
    assert calls == ["leader", "waiter"]  # the error was neither shared nor stored
    assert not cache._inflight  # pyright: ignore[reportPrivateUsage]


async def _until(condition: Any, what: str) -> None:
    """Let the event loop run (no wall-clock sleeps) until `condition()` holds."""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError(f"never: {what}")


async def _settle() -> None:
    """Let every task that can run do so, until each is parked on something only the test sets."""
    for _ in range(50):
        await asyncio.sleep(0)


async def test_a_failed_leader_hands_over_to_one_waiter() -> None:
    calls: list[int] = []
    release = asyncio.Event()
    second = asyncio.Event()

    async def compute() -> ReportData:
        calls.append(1)
        if len(calls) == 1:
            await release.wait()
            raise RuntimeError("the database went away")
        await second.wait()  # the one that took over is still computing while the others look again
        return data(len(calls))

    leader = asyncio.create_task(cache.remember("k", 60, compute))
    await _until(lambda: "k" in cache._inflight, "the leader registers")  # pyright: ignore[reportPrivateUsage]
    leader_future = cache._inflight["k"]  # pyright: ignore[reportPrivateUsage]
    waiters = [asyncio.create_task(cache.remember("k", 60, compute)) for _ in range(3)]
    await _settle()
    # Parked: the leader's computation is the one in flight, and every waiter is waiting on it.
    assert cache._inflight.get("k") is leader_future and calls == [1]  # pyright: ignore[reportPrivateUsage]
    assert not any(waiter.done() for waiter in waiters)
    release.set()
    with pytest.raises(RuntimeError):
        await leader
    await _settle()
    assert len(calls) == 2  # one waiter took over; the other two wait on it rather than compute
    second.set()
    results = await asyncio.wait_for(asyncio.gather(*waiters), timeout=5)
    assert len(calls) == 2  # the leader, then the one that took over
    assert all(result.rows == [{"n": 2}] for result in results)
    assert not cache._inflight  # pyright: ignore[reportPrivateUsage]


async def test_waiters_wait_on_at_most_two_failed_computations() -> None:
    """A computation that always fails: a waiter waits on the first and on one handover at most, then
    computes for itself, so no one waits through every other caller's failure in turn."""
    failed = 0
    seen: dict[str, int] = {}  # caller -> failed computations finished when its own started
    gates: list[asyncio.Event] = []

    def failing(who: str) -> Any:
        async def compute() -> ReportData:
            nonlocal failed
            seen[who] = failed
            gate = asyncio.Event()
            gates.append(gate)
            await gate.wait()
            failed += 1
            raise RuntimeError(who)

        return compute

    callers = {"leader": asyncio.create_task(cache.remember("k", 60, failing("leader")))}
    await _until(lambda: len(gates) == 1, "the leader computes")
    callers |= {f"w{i}": asyncio.create_task(cache.remember("k", 60, failing(f"w{i}"))) for i in range(5)}
    await _settle()
    assert len(gates) == 1  # every waiter waits on the leader
    gates[0].set()  # the leader fails: the first waiter takes over, the other four wait on it
    await _settle()
    assert len(gates) == 2 and seen == {"leader": 0, "w0": 1}
    gates[1].set()  # the handover fails too: the next leads and the other three, capped, compute at once
    await _settle()
    assert failed == 2 and len(gates) == 6
    assert seen == {"leader": 0, "w0": 1} | {f"w{i}": 2 for i in range(1, 5)}
    released = 2
    while not all(task.done() for task in callers.values()):
        await _until(lambda: released < len(gates) or all(t.done() for t in callers.values()), "a computation starts")
        if released < len(gates):
            gates[released].set()  # one computation at a time fails, oldest first
            released += 1
        await _settle()
    for who, task in callers.items():
        error = task.exception()
        assert isinstance(error, RuntimeError) and str(error) == who  # each caller gets its own error, never another's
    assert set(seen) == set(callers)  # every caller computed once, for itself
    assert max(seen.values()) == 2, seen  # and none after waiting through more than two failures
    assert not cache._store and not cache._inflight  # pyright: ignore[reportPrivateUsage]


async def test_a_cancelled_leader_hands_over_to_the_waiter() -> None:
    calls: list[int] = []
    started = asyncio.Event()

    async def compute() -> ReportData:
        calls.append(1)
        if len(calls) == 1:
            started.set()
            await asyncio.Event().wait()  # never finishes: only a cancellation ends it
        return data(len(calls))

    leader = asyncio.create_task(cache.remember("k", 60, compute))
    await started.wait()
    waiter = asyncio.create_task(cache.remember("k", 60, compute))
    await asyncio.sleep(0)
    leader.cancel()
    assert (await asyncio.wait_for(waiter, timeout=5)).rows == [{"n": 2}]
    with pytest.raises(asyncio.CancelledError):
        await leader
    assert not cache._inflight  # pyright: ignore[reportPrivateUsage]


def _blocked_leader(key: str) -> tuple[asyncio.AbstractEventLoop, asyncio.Task[ReportData]]:
    """An event loop (not running) holding a task that leads `key` and never finishes."""
    loop = asyncio.new_event_loop()

    async def never() -> ReportData:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    task = loop.create_task(cache.remember(key, 60, never))
    loop.run_until_complete(asyncio.sleep(0))  # the task starts and registers as the key's leader
    assert key in cache._inflight  # pyright: ignore[reportPrivateUsage]
    return loop, task


def _close(loop: asyncio.AbstractEventLoop, task: asyncio.Task[ReportData]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        loop.run_until_complete(task)
    loop.close()


def test_clear_forgets_computations_in_flight() -> None:
    loop, task = _blocked_leader("k")
    try:
        cache.clear()
        assert not cache._inflight  # pyright: ignore[reportPrivateUsage]
        result = asyncio.run(asyncio.wait_for(cache.remember("k", 60, _counting([])), timeout=5))
        assert result.rows == [{"n": 1}]
    finally:
        _close(loop, task)


def test_a_computation_in_another_event_loop_is_not_waited_on() -> None:
    loop, task = _blocked_leader("k")
    try:
        result = asyncio.run(asyncio.wait_for(cache.remember("k", 60, _counting([])), timeout=5))
        assert result.rows == [{"n": 1}]
    finally:
        _close(loop, task)


async def test_a_cancelled_waiter_leaves_the_leader_running() -> None:
    release = asyncio.Event()

    async def slow() -> ReportData:
        await release.wait()
        return data(1)

    leader = asyncio.create_task(cache.remember("k", 60, slow))
    await asyncio.sleep(0)
    waiter = asyncio.create_task(cache.remember("k", 60, slow))
    await asyncio.sleep(0)
    waiter.cancel()
    release.set()
    assert (await leader).rows == [{"n": 1}]
    with pytest.raises(asyncio.CancelledError):
        await waiter


# --- what run() hands back ------------------------------------------------------------------------


async def test_a_run_result_is_the_caller_s_to_change(app: Bast) -> None:
    from tests.apps.reportshop import CachedOrderCount

    org, user_id, _ = await make_member("owner@shop.io")
    await make_orders(org, ("10", "pending", None))
    owner = Actor(type="user", id=str(user_id), roles=frozenset({"owner"}))
    async with context(actor=owner, org=org):
        first = await CachedOrderCount.run()
        assert first.rows is not None
        first.rows[0]["orders"] = 999
        first.rows.append({"orders": -1})
    await make_orders(org, ("20", "pending", None), name="Bob")  # a fresh computation would count 2
    async with context(actor=owner, org=org):
        again = await CachedOrderCount.run()
    assert len(cache._store) == 1 and again.generated_at == first.generated_at  # pyright: ignore[reportPrivateUsage]  # a hit
    assert again.rows == [{"orders": 1}]  # the stored result, untouched by the edits to the first copy


async def test_run_copies_only_a_cached_result(app: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.apps.reportshop import CachedOrderCount, OrdersByStatus

    copies: list[ReportData] = []
    original = ReportData.model_copy

    def counting_copy(self: ReportData, **kwargs: Any) -> ReportData:
        copies.append(self)
        return original(self, **kwargs)

    monkeypatch.setattr(ReportData, "model_copy", counting_copy)
    org, user_id, _ = await make_member("owner@shop.io")
    await make_orders(org, ("10", "pending", None))
    owner = Actor(type="user", id=str(user_id), roles=frozenset({"owner"}))
    async with context(actor=owner, org=org):
        await OrdersByStatus.run()
        assert copies == []  # nothing else holds an uncached result: no copy
        await CachedOrderCount.run()
        assert len(copies) == 1
