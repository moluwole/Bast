"""The read-only contexts GraphQL subscription delivery opens bound each statement (`open_context(
statement_timeout=...)`) a little past the event bound: `Realtime.statement_timeout`, `event_timeout` plus half a
second. An event's relation loads are shared by its receiver group and shielded, so the event's own bound (`busy`)
does not stop their statement: the database does, and the relation-load slot (`Realtime.graphql_slots`) and the
pool connection are freed then, not when a stalled database finally answers. Group re-reads, record-existence
checks and JSON policy checks are bounded the same way.

The stalled statements run on whatever `TEST_DATABASE_URL` names; SQLite has none (tests/support/stall.py)."""

import asyncio
import time
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

import pytest
from sqlalchemy import text

from bast.testing import TestClient
from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.support import graphql, place, runtime, team, until
from tests.support.stall import stalled_read

BOUND = 0.3
SLACK = 4.0
"""How far past the statement bound a slot may come back (SQL Server rounds up to whole seconds; a loaded host)."""


@pytest.fixture
async def client(shop: AppFactory) -> AsyncIterator[TestClient]:
    async with shop() as running:
        yield running


def _stall_sql() -> str:
    from bast.database import get_database

    sql = stalled_read(get_database().engine.dialect)
    if sql is None:
        pytest.skip("SQLite has no statement timeout (documented)")
    return sql


async def _stalls() -> None:
    from bast._context import current_context

    await current_context().session.execute(text(_stall_sql()))


def test_the_statement_bound_is_a_little_past_the_event_bound(client: TestClient) -> None:
    assert runtime().statement_timeout == runtime().event_timeout + 0.5 == 5.5


async def test_a_stalled_relation_load_frees_its_slot_near_the_bound(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.models import persistence

    _stall_sql()
    _, buyer, _ = await team(client)
    original = persistence.load_related

    async def stalls(records: Any, name: str) -> Any:
        if name == "lines":
            await _stalls()  # a statement the database is slow to answer
        return await original(records, name)

    monkeypatch.setattr(persistence, "load_related", stalls)
    monkeypatch.setattr(runtime(), "event_timeout", BOUND)
    slots = runtime().graphql_slots
    free = slots._value  # pyright: ignore[reportPrivateUsage]
    async with graphql(client, buyer) as socket:
        slow = await socket.subscribed("subscription { orderCreated { lines { sku } } }")
        await place(client, buyer, skus=["A"])
        started = time.monotonic()
        ended = await socket.frame(timeout=10)
        assert ended["id"] == slow and ended["type"] == "error", ended
        assert [error["extensions"]["code"] for error in ended["payload"]] == ["busy"]
        # The event bound ended the subscription; the shielded load's statement went on until the database
        # stopped it: then its slot is free again, long before the stalled statement would have answered.
        await until(lambda: slots._value == free, timeout=runtime().statement_timeout + SLACK)  # pyright: ignore[reportPrivateUsage]
        assert time.monotonic() - started < runtime().statement_timeout + SLACK


def _orders_get() -> Any:
    return next(
        spec for spec in runtime().specs.values()
        if spec.crud_op == "get" and spec.resource is not None and spec.resource.__bast__.plural == "orders"
    )


async def _placed(client: TestClient) -> tuple[Any, int, int]:
    """An order placed by a member of a new organization: (the member as an actor, organization id, order id)."""
    from bast._context import Actor

    org = await client.orgs.create("Acme")
    buyer = await client.users.create(org=org, role="member")
    return Actor(type="user", id=str(buyer.id), roles=frozenset({"member"})), org.id, await place(client, buyer)


async def test_a_stalled_group_re_read_is_stopped_near_the_bound(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.realtime import runtime as runtime_module

    _stall_sql()
    reader, org, order = await _placed(client)

    async def stalls(*args: Any) -> None:
        await _stalls()

    monkeypatch.setattr(runtime_module.policies, "check", stalls)  # runs in the re-read's own context
    monkeypatch.setattr(runtime(), "event_timeout", BOUND)
    started = time.monotonic()
    try:
        await asyncio.wait_for(runtime()._read_record(_orders_get(), reader, org, order), 20)  # pyright: ignore[reportPrivateUsage]
    except TimeoutError:
        pytest.fail("the stalled statement was not stopped")
    except Exception as stopped:  # the database's own refusal of the statement, and nothing else
        from sqlalchemy.exc import DBAPIError

        from bast.database.session import is_statement_timeout

        assert isinstance(stopped, DBAPIError) and is_statement_timeout(stopped.orig), stopped
    assert time.monotonic() - started < runtime().statement_timeout + SLACK


async def test_every_delivery_context_asks_for_the_bound(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Group re-reads, record-existence checks and JSON policy checks: each a read-only context of its own."""
    from contextlib import asynccontextmanager

    from bast.realtime import runtime as runtime_module
    from tests.apps.subscriptionshop import Order

    reader, org, order = await _placed(client)
    asked: list[float | None] = []
    original = runtime_module.open_context

    @asynccontextmanager
    async def spy(**kwargs: Any) -> AsyncGenerator[Any]:
        asked.append(kwargs.get("statement_timeout"))
        async with original(**kwargs) as ctx:
            yield ctx

    monkeypatch.setattr(runtime_module, "open_context", spy)
    found = runtime()
    assert await found._read_record(_orders_get(), reader, org, order) is not None  # pyright: ignore[reportPrivateUsage]
    assert await found._exists(Order, org, order)  # pyright: ignore[reportPrivateUsage]
    await found._allowed("alerts.read", reader, org)  # pyright: ignore[reportPrivateUsage]
    assert asked == [found.statement_timeout] * 3, asked


async def test_a_load_the_database_stopped_is_busy_for_who_still_waits(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subscriber whose own event bound has not passed yet (here: a statement bound well inside it) gets the
    stopped load as `busy`, retryable, not as an internal error."""
    from bast.models import persistence
    from bast.realtime.runtime import Realtime

    _stall_sql()
    _, buyer, _ = await team(client)
    original = persistence.load_related

    async def stalls(records: Any, name: str) -> Any:
        if name == "lines":
            await _stalls()
        return await original(records, name)

    monkeypatch.setattr(persistence, "load_related", stalls)
    monkeypatch.setattr(Realtime, "statement_timeout", property(lambda self: BOUND))
    async with graphql(client, buyer) as socket:
        id = await socket.subscribed("subscription { orderCreated { lines { sku } } }")
        await place(client, buyer, skus=["A"])
        frame = await socket.frame(timeout=10)
        assert frame["id"] == id and frame["type"] == "next", frame
        assert [error["extensions"]["code"] for error in frame["payload"]["errors"]] == ["busy"], frame
