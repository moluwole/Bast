"""Action results cached behind their policy (tests/apps/cachememos.py): keyed by inputs, organization and caller;
the policy and the tenant-scoped record load run on every call, hit or miss; invalidated by writes; never holding
a hidden field; and an unreachable store is a miss, not an error."""

import logging
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest
from sqlalchemy import text

from bast import Bast
from bast._context import context
from bast.database import engine as bast_db
from bast.hooks import get_hooks
from bast.models import registry
from tests.cache.test_api import DownStore
from tests.support.cache_app import SYSTEM, make_member, settings_for

APP_MODULE = "tests.apps.cachememos"


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(APP_MODULE, None)
    built = Bast(modules=[APP_MODULE], features=_module().FEATURES, settings=settings_for(tmp_path))
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


def _module() -> ModuleType:
    import importlib

    return importlib.import_module(APP_MODULE)


@pytest.fixture
def shop(app: Bast) -> ModuleType:
    module = sys.modules[APP_MODULE]
    module.CALLS.clear()
    module.SWITCH["deny"] = False
    return module


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def add_memo(shop: ModuleType, org: int, title: str, pin: str = "pin-0000-never-cached") -> int:
    async with context(actor=SYSTEM, org=org):
        memo = shop.Memo(title=title, pin=pin)
        await memo.save()
        return memo.id


async def raw_sql(statement: str, **params: Any) -> None:
    """A write the cache cannot attribute to a model (raw SQL): it invalidates nothing."""
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(text(statement), params)


# --- a hand-written cached action ----------------------------------------------------------------------


async def test_a_cached_action_runs_once_for_the_same_call(client: httpx.AsyncClient, shop: ModuleType):
    org, ada = await make_member("ada@x.io")
    await add_memo(shop, org, "a1")
    first = await client.post("/api/memo-stats", json={"prefix": "a"}, headers=ada)
    second = await client.post("/api/memo-stats", json={"prefix": "a"}, headers=ada)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"count": 1, "org": org}
    assert shop.CALLS["stats"] == 1


async def test_other_inputs_are_other_entries(client: httpx.AsyncClient, shop: ModuleType):
    _, ada = await make_member("ada@x.io")
    await client.post("/api/memo-stats", json={"prefix": "a"}, headers=ada)
    await client.post("/api/memo-stats", json={"prefix": "b"}, headers=ada)
    await client.post("/api/memo-stats", json={}, headers=ada)
    assert shop.CALLS["stats"] == 3


async def test_one_organization_never_gets_another_organizations_cached_result(
    client: httpx.AsyncClient, shop: ModuleType
):
    one, ada = await make_member("ada@x.io")
    two, bob = await make_member("bob@x.io")
    await add_memo(shop, one, "a1")
    await add_memo(shop, one, "a2")
    assert (await client.post("/api/memo-stats", json={}, headers=ada)).json() == {"count": 2, "org": one}
    assert (await client.post("/api/memo-stats", json={}, headers=bob)).json() == {"count": 0, "org": two}
    # Ada's token with org two's header: she is not a member there, so the caller is refused before the cache.
    crossed = {**ada, "X-Organization": str(two)}
    assert (await client.post("/api/memo-stats", json={}, headers=crossed)).status_code in (401, 403)
    assert shop.CALLS["stats"] == 2


async def test_each_caller_gets_their_own_entry(client: httpx.AsyncClient, shop: ModuleType):
    org, ada = await make_member("ada@x.io")
    _, bob = await make_member("bob@x.io", org=org, role="member")
    ada_says = (await client.post("/api/who-am-i", headers=ada)).json()
    bob_says = (await client.post("/api/who-am-i", headers=bob)).json()
    assert ada_says["actor"] != bob_says["actor"]
    assert (await client.post("/api/who-am-i", headers=ada)).json() == ada_says
    assert shop.CALLS["whoami"] == 2


async def test_a_cached_result_is_refused_once_the_policy_denies_it(client: httpx.AsyncClient, shop: ModuleType):
    _, ada = await make_member("ada@x.io")
    assert (await client.post("/api/memo-stats", json={}, headers=ada)).status_code == 200
    shop.SWITCH["deny"] = True
    refused = await client.post("/api/memo-stats", json={}, headers=ada)
    assert refused.status_code == 403
    assert "count" not in refused.text
    assert shop.CALLS["stats"] == 1


async def test_a_cached_record_is_refused_when_the_policy_refuses_the_record_as_it_is_now(
    client: httpx.AsyncClient, shop: ModuleType
):
    org, ada = await make_member("ada@x.io")
    memo = await add_memo(shop, org, "secret plans")
    assert (await client.get(f"/api/memos/{memo}", headers=ada)).status_code == 200
    # Locked behind the cache's back (raw SQL invalidates nothing): the entry is still there, the policy says no.
    await raw_sql("UPDATE memos SET locked = :locked WHERE id = :id", locked=True, id=memo)
    refused = await client.get(f"/api/memos/{memo}", headers=ada)
    assert refused.status_code == 403
    assert "secret plans" not in refused.text


async def test_a_record_of_another_organization_is_not_found_even_when_cached(
    client: httpx.AsyncClient, shop: ModuleType
):
    one, ada = await make_member("ada@x.io")
    _, bob = await make_member("bob@x.io")
    memo = await add_memo(shop, one, "ada's")
    assert (await client.get(f"/api/memos/{memo}", headers=ada)).status_code == 200
    assert (await client.get(f"/api/memos/{memo}", headers=bob)).status_code == 404


async def test_a_removed_member_is_refused_although_their_result_is_cached(
    client: httpx.AsyncClient, shop: ModuleType
):
    _, ada = await make_member("ada@x.io")
    assert (await client.post("/api/memo-stats", json={}, headers=ada)).status_code == 200
    await raw_sql("DELETE FROM memberships")
    assert (await client.post("/api/memo-stats", json={}, headers=ada)).status_code in (401, 403)


# --- generated list and get (Meta.cached) ----------------------------------------------------------------


async def test_a_cached_list_is_served_until_a_write_invalidates_it(client: httpx.AsyncClient, shop: ModuleType):
    org, ada = await make_member("ada@x.io")
    await add_memo(shop, org, "first")
    def titles(body: dict[str, Any]) -> list[str]:
        return [item["title"] for item in body["items"]]

    assert titles((await client.get("/api/memos", headers=ada)).json()) == ["first"]
    # A row added behind the cache's back is not seen: the list is served from the cache.
    await raw_sql(
        "INSERT INTO memos (title, locked, pin, organization_id, created_at, updated_at) "
        "VALUES ('sneaky', :locked, 'p', :org, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        locked=False,  # bound, never a literal: SQL Server reads a bare false as a column name
        org=org,
    )
    assert titles((await client.get("/api/memos", headers=ada)).json()) == ["first"]
    # A write through the app invalidates it.
    created = await client.post("/api/memos", json={"title": "second"}, headers=ada)
    assert created.status_code == 201
    assert titles((await client.get("/api/memos", headers=ada)).json()) == ["first", "sneaky", "second"]


async def test_updating_a_record_invalidates_its_cached_get(client: httpx.AsyncClient, shop: ModuleType):
    org, ada = await make_member("ada@x.io")
    memo = await add_memo(shop, org, "draft")
    assert (await client.get(f"/api/memos/{memo}", headers=ada)).json()["title"] == "draft"
    assert (await client.patch(f"/api/memos/{memo}", json={"title": "final"}, headers=ada)).status_code == 200
    assert (await client.get(f"/api/memos/{memo}", headers=ada)).json()["title"] == "final"


async def test_a_write_in_another_organization_leaves_this_ones_entries(client: httpx.AsyncClient, shop: ModuleType):
    one, ada = await make_member("ada@x.io")
    two, _ = await make_member("bob@x.io")
    await add_memo(shop, one, "a")
    await client.post("/api/memo-stats", json={}, headers=ada)
    await add_memo(shop, two, "b")
    await client.post("/api/memo-stats", json={}, headers=ada)
    assert shop.CALLS["stats"] == 1


async def test_a_hidden_field_is_never_in_the_cache(app: Bast, client: httpx.AsyncClient, shop: ModuleType):
    org, ada = await make_member("ada@x.io")
    memo = await add_memo(shop, org, "vault", pin="hunter2-hidden-pin")
    assert (await client.get(f"/api/memos/{memo}", headers=ada)).status_code == 200
    assert (await client.get("/api/memos", headers=ada)).status_code == 200
    stored = _entries()
    assert stored  # something was cached
    assert not any(b"hunter2-hidden-pin" in value for value, _ in stored.values())


async def test_errors_are_never_cached(client: httpx.AsyncClient, shop: ModuleType):
    _, ada = await make_member("ada@x.io")
    assert (await client.post("/api/fragile", json={}, headers=ada)).status_code == 500
    assert (await client.post("/api/fragile", json={}, headers=ada)).status_code == 500
    assert shop.CALLS["fragile"] == 2
    assert (await client.get("/api/memos/999", headers=ada)).status_code == 404
    stored = _entries()
    assert not [key for key in stored if ":r:" in key]  # no action result


async def test_an_unreachable_store_still_answers(client: httpx.AsyncClient, shop: ModuleType):
    org, ada = await make_member("ada@x.io")
    await add_memo(shop, org, "a")
    runtime = get_hooks().cache
    assert runtime is not None
    runtime.stores = {"memory": DownStore()}  # pyright: ignore[reportAttributeAccessIssue]
    for _ in range(2):
        answer = await client.post("/api/memo-stats", json={}, headers=ada)
        assert answer.status_code == 200
        assert (await client.get("/api/memos", headers=ada)).status_code == 200
    assert shop.CALLS["stats"] == 2


async def test_a_secret_input_keys_its_own_entry_and_never_appears_in_a_key(
    client: httpx.AsyncClient, shop: ModuleType
):
    _, ada = await make_member("ada@x.io")
    for code in ("wrong-code-5678", "right-code-1234", "wrong-code-5678", "right-code-1234"):
        await client.post("/api/check-code", json={"code": code}, headers=ada)
    answers = [
        (await client.post("/api/check-code", json={"code": code}, headers=ada)).json()
        for code in ("wrong-code-5678", "right-code-1234")
    ]
    assert answers == [{"ok": False}, {"ok": True}]
    assert shop.CALLS["check"] == 2  # once per code
    stored = _entries()
    assert not any("code-" in key for key in stored)
    assert not any(b"code-" in value for value, _ in stored.values())


async def test_a_typed_result_is_the_same_type_on_a_hit(shop: ModuleType):
    from bast._context import Actor
    from bast.actions import registry as actions
    from bast.pipeline import run_action

    org, _ = await make_member("ada@x.io")
    await add_memo(shop, org, "a")
    owner = Actor(type="user", id="1", roles=frozenset({"owner"}))
    first = await run_action(actions["memo_totals"], {}, actor=owner, organization_id=org, via="internal")
    second = await run_action(actions["memo_totals"], {}, actor=owner, organization_id=org, via="internal")
    assert shop.CALLS["totals"] == 1
    for result in (first, second):
        assert isinstance(result, shop.Totals)
        assert result.amount == Decimal("10.50")


async def test_a_bigint_result_is_an_int_on_a_hit(shop: ModuleType):
    from bast._context import Actor
    from bast.actions import registry as actions
    from bast.pipeline import run_action

    org, _ = await make_member("ada@x.io")
    owner = Actor(type="user", id="1", roles=frozenset({"owner"}))
    first = await run_action(actions["memo_big_total"], {}, actor=owner, organization_id=org, via="internal")
    second = await run_action(actions["memo_big_total"], {}, actor=owner, organization_id=org, via="internal")
    assert shop.CALLS["big_total"] == 1
    assert [type(first), type(second)] == [int, int]
    assert first == second == 2**63 - 1


async def _run_twice(shop: ModuleType, name: str) -> list[Any]:
    from bast._context import Actor
    from bast.actions import registry as actions
    from bast.pipeline import run_action

    org, _ = await make_member("ada@x.io")
    owner = Actor(type="user", id="1", roles=frozenset({"owner"}))
    return [await run_action(actions[name], {}, actor=owner, organization_id=org, via="internal") for _ in range(2)]


def _entries() -> dict[str, tuple[bytes, Any]]:
    """The memory store's entries (key: value bytes, expiry)."""
    runtime = get_hooks().cache
    assert runtime is not None
    return cast(dict[str, tuple[bytes, Any]], getattr(runtime.stores["memory"], "_entries"))  # noqa: B009


def _stored_values() -> list[bytes]:
    return [value for value, _ in _entries().values()]


async def test_a_typed_result_that_does_not_match_is_refused_and_never_stored(shop: ModuleType):
    """A refused miss is never stored, so it never becomes a served hit: every call is refused."""
    from bast._context import Actor
    from bast.actions import registry as actions
    from bast.pipeline import run_action
    from bast.serialization import ResultMismatch

    org, _ = await make_member("ada@x.io")
    owner = Actor(type="user", id="1", roles=frozenset({"owner"}))
    for _ in range(2):
        with pytest.raises(ResultMismatch):
            await run_action(actions["dict_for_totals"], {}, actor=owner, organization_id=org, via="internal")
    assert shop.CALLS["dict_for_totals"] == 2
    assert not any(b"undeclared-never-stored" in value for value in _stored_values())


async def test_a_typed_result_is_stored_in_its_declared_shape(shop: ModuleType):
    results = await _run_twice(shop, "wider_result")
    assert shop.CALLS["wider"] == 1
    assert isinstance(results[1], shop.Totals) and results[1].count == 2
    values = _stored_values()
    assert values and not any(b"extra-never-stored" in value or b"internal_note" in value for value in values)


async def test_a_result_that_cannot_be_read_back_is_computed_not_failed(shop: ModuleType):
    results = await _run_twice(shop, "shaped_result")
    assert all(isinstance(result, shop.Shaped) and result.x == 1 for result in results)


async def test_a_typed_result_whose_json_cannot_be_read_back_runs_uncached(
    shop: ModuleType, caplog: pytest.LogCaptureFixture
):
    """A TypedDict with a required key excluded from its dump (Cody L1): its stored JSON could never validate back,
    so it would never hit and log on every call. Decided once per spec, it runs uncached, and nothing is stored."""
    with caplog.at_level(logging.WARNING, logger="bast.cache"):
        results = await _run_twice(shop, "hidden_key_result")
    assert results == [{"count": 3, "token": "tok-excluded"}] * 2
    assert shop.CALLS["hidden_key"] == 2
    assert not any("could not be read back" in record.getMessage() for record in caplog.records), caplog.text
    assert not any(b"tok-excluded" in value or b'"count":3' in value for value in _stored_values())


def test_reads_back_is_false_only_for_a_required_field_left_out() -> None:
    import dataclasses
    from typing import Annotated, NotRequired, TypedDict

    from pydantic import BaseModel, Field

    from bast import Action, Context
    from bast.actions import spec_for
    from bast.cache.actions import reads_back

    class Required(TypedDict):
        token: Annotated[str, Field(exclude=True)]

    class Optional(TypedDict):
        token: NotRequired[Annotated[str, Field(exclude=True)]]

    @dataclasses.dataclass
    class NoDefault:
        token: Annotated[str, Field(exclude=True)]

    @dataclasses.dataclass
    class WithDefault:
        token: str = Field(default="x", exclude=True)

    class ModelRequired(BaseModel):
        token: str = Field(exclude=True)

    class ModelDefault(BaseModel):
        token: str = Field(default="x", exclude=True)

    class Holder(BaseModel):
        inner: list[Required | None]

    def spec(returns: Any) -> Any:
        async def handle(self: Action, ctx: Context) -> Any:
            return None

        handle.__annotations__ = {"ctx": Context, "return": returns}
        return spec_for(type(f"Read{returns.__name__}", (Action,), {"__doc__": "x.", "policy": "public", "mutates": False, "handle": handle}))

    for returns, expected in (
        (Required, False), (Optional, True), (NoDefault, False), (WithDefault, True), (ModelRequired, False),
        (ModelDefault, True), (Holder, False),
    ):
        assert reads_back(spec(returns)) is expected, returns


async def test_a_naive_datetime_is_the_same_on_a_hit_as_on_a_miss(shop: ModuleType, caplog: pytest.LogCaptureFixture):
    """The value form is stored as Pydantic's JSON of the declared type, which reads back as it was: a naive
    datetime stays naive (the doors' `Z` is for clients), and a `NaiveDatetime` field is a hit (Cody M1, round 3)."""
    with caplog.at_level(logging.WARNING, logger="bast.cache"):
        miss, hit = await _run_twice(shop, "stamped_result")
    assert shop.CALLS["stamped"] == 1  # the second call is a hit
    assert hit == miss and hit.at.tzinfo is None and hit.local.tzinfo is None
    assert hit.at < shop.STAMP.replace(year=2027)  # compares with a naive datetime, as the miss does
    assert not any("could not be read back" in record.getMessage() for record in caplog.records), caplog.text


async def test_a_result_holding_a_secret_is_returned_uncached(shop: ModuleType):
    results = await _run_twice(shop, "issue_credentials")
    assert [result.token.get_secret_value() for result in results] == ["tok-secret-never-cached"] * 2
    assert shop.CALLS["credentials"] == 2
    stored = _entries()
    assert not any(b"tok-secret" in value for value, _ in stored.values())


# --- other doors -------------------------------------------------------------------------------------------


async def graphql(client: httpx.AsyncClient, query: str, headers: dict[str, str]) -> dict[str, Any]:
    answer = await client.post("/graphql", json={"query": query}, headers=headers)
    assert answer.status_code == 200, answer.text
    body: dict[str, Any] = answer.json()
    assert "errors" not in body, body
    return body["data"]


async def test_graphql_serves_a_cached_value_result(client: httpx.AsyncClient, shop: ModuleType):
    org, ada = await make_member("ada@x.io")
    await add_memo(shop, org, "a")
    first = await graphql(client, '{ memoStats(prefix: "a") }', ada)
    second = await graphql(client, '{ memoStats(prefix: "a") }', ada)
    assert first == second == {"memoStats": {"count": 1, "org": org}}
    assert shop.CALLS["stats"] == 1


async def test_graphql_runs_a_cached_list_of_records_from_the_records(client: httpx.AsyncClient, shop: ModuleType):
    org, ada = await make_member("ada@x.io")
    await add_memo(shop, org, "a")
    data = await graphql(client, "{ memos { items { title } } }", ada)
    assert data == {"memos": {"items": [{"title": "a"}]}}


async def test_an_audited_read_returning_a_record_without_a_record_parameter_runs_uncached(shop: ModuleType):
    """Its audit entry names the record it returned, which only the result itself says: caching it would lose it."""
    import dataclasses

    from bast.actions import registry as actions
    from bast.cache.actions import FORM_JSON, form_for
    from bast.serialization import dumps

    listing = next(spec for spec in actions.values() if spec.cached is not None and spec.resource is shop.Memo)
    stats = actions["memo_stats"]
    returns_a_memo = dataclasses.replace(stats, output_type=shop.Memo)
    assert form_for(returns_a_memo, dumps) == FORM_JSON
    assert form_for(dataclasses.replace(returns_a_memo, audit_reads=True), dumps) is None
    assert form_for(dataclasses.replace(listing, audit_reads=True), dumps) == FORM_JSON  # a Page: no record id


def test_unusual_input_types_still_digest():
    from datetime import timedelta

    from pydantic import BaseModel, HttpUrl

    from bast.cache.actions import input_digest_source

    class Odd(BaseModel):
        url: HttpUrl
        wait: timedelta

    one = input_digest_source(Odd(url=HttpUrl("https://a.example/x"), wait=timedelta(seconds=5)))
    two = input_digest_source(Odd(url=HttpUrl("https://a.example/y"), wait=timedelta(seconds=5)))
    assert one != two
