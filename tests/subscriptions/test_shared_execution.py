"""One execution per receiver group: subscriptions that would get an identical result for an event (one caller,
so one actor with its roles and one organization, and one document, variables and operation name) run the
selection once, and each gets that result. Callers never share: an actor whose policies or scopes answer
differently gets their own run, and their own result."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Any

import pytest
from graphql import OperationType
from graphql.execution.executor import Executor

from bast.testing import TestClient
from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.support import call, graphql, place, team, until


@pytest.fixture
async def client(shop: AppFactory) -> AsyncIterator[TestClient]:
    async with shop() as running:
        yield running


@dataclass(frozen=True)
class Run:
    """One execution of a subscription event: its root value (a `_Row`, or a JSON event's data) and the task
    that ran it (the subscription's own)."""

    root: Any
    task: "asyncio.Task[Any] | None"


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[Run]:
    """Every subscription event's execution (graphql-core's `execute_operation` for a subscription operation)
    while the test runs."""
    seen: list[Run] = []
    original = Executor.execute_operation

    def counted(self: Executor, serially: bool | None = None) -> Any:
        if self.operation.operation is OperationType.SUBSCRIPTION:
            seen.append(Run(self.root_value, asyncio.current_task()))
        return original(self, serially)

    monkeypatch.setattr(Executor, "execute_operation", counted)
    return seen


ORDER = "subscription { orderCreated { id item customer { name } } }"


async def test_identical_subscriptions_of_one_caller_run_once_per_event(client: TestClient, runs: list[Run]) -> None:
    owner, buyer, _ = await team(client)
    async with graphql(client, buyer) as first, graphql(client, buyer) as second:
        mine = [await first.subscribed(ORDER), await first.subscribed(ORDER)]
        theirs = [await second.subscribed(ORDER)]
        runs.clear()
        order = await place(client, buyer, "tea", customer="Bo")
        expected = {"orderCreated": {"id": order, "item": "tea", "customer": {"name": "Bo"}}}
        for id in mine:
            assert await first.data(id) == expected
        assert await second.data(theirs[0]) == expected
    assert len(runs) == 1  # three subscriptions, two connections, one caller: one run


async def test_each_event_runs_once_more(client: TestClient, runs: list[Run]) -> None:
    owner, buyer, _ = await team(client)
    async with graphql(client, buyer) as socket:
        ids = [await socket.subscribed(ORDER) for _ in range(3)]
        runs.clear()
        for item in ("tea", "cake"):
            await place(client, buyer, item)
            for _ in ids:
                assert (await socket.frame())["payload"]["data"]["orderCreated"]["item"] == item
    assert len(runs) == 2  # one per event, never one result reused for the next event


async def test_different_variables_documents_or_operation_names_run_apart(client: TestClient, runs: list[Run]) -> None:
    owner, buyer, _ = await team(client)
    with_item = "subscription($x: Boolean!) { orderCreated { id item @include(if: $x) } }"
    named = "subscription Named { orderCreated { id } } subscription Other { orderCreated { item } }"
    async with graphql(client, buyer) as socket:
        shown = [await socket.subscribed(with_item, x=True), await socket.subscribed(with_item, x=True)]
        hidden = await socket.subscribed(with_item, x=False)
        bare = await socket.subscribed("subscription { orderCreated { id } }")
        socket.count += 1
        other = f"s{socket.count}"
        await socket.ws.send_json(
            {"id": other, "type": "subscribe", "payload": {"query": named, "operationName": "Other"}}
        )
        await until(lambda: other in socket.connection.streams and socket.connection.streams[other].ready.is_set())
        runs.clear()
        order = await place(client, buyer, "tea")
        frames = {frame["id"]: frame["payload"]["data"] for frame in [await socket.frame() for _ in range(5)]}
    assert frames == {
        shown[0]: {"orderCreated": {"id": order, "item": "tea"}},
        shown[1]: {"orderCreated": {"id": order, "item": "tea"}},
        hidden: {"orderCreated": {"id": order}},
        bare: {"orderCreated": {"id": order}},
        other: {"orderCreated": {"item": "tea"}},
    }
    assert len(runs) == 4  # the two identical ones share; every other document, variables or name runs alone


async def test_callers_whose_policies_differ_never_share_a_result(
    client: TestClient, runs: list[Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import policies

    owner, buyer, _ = await team(client)

    def owners_only(actor: Any, record: Any) -> bool:
        return "owner" in actor.roles

    monkeypatch.setitem(policies._policies, "customers.get", owners_only)  # pyright: ignore[reportPrivateUsage]
    query = "subscription { orderCreated { id customer { name } } }"
    async with graphql(client, owner) as boss, graphql(client, buyer) as socket:
        seen = [await boss.subscribed(query), await boss.subscribed(query)]
        theirs = [await socket.subscribed(query), await socket.subscribed(query)]
        runs.clear()
        order = await place(client, buyer, customer="Bo")
        for id in seen:
            assert await boss.data(id) == {"orderCreated": {"id": order, "customer": {"name": "Bo"}}}
        for id in theirs:
            received = await socket.frame()
            assert received["id"] == id and received["payload"]["data"] == {"orderCreated": {"id": order, "customer": None}}
    assert len(runs) == 2  # one per caller: the buyer never gets the owner's customer, nor the owner the buyer's null
    assert {run.root.caller.actor.id for run in runs} == {str(owner.id), str(buyer.id)}


async def test_one_user_with_other_roles_on_another_connection_runs_apart(
    client: TestClient, runs: list[Run]
) -> None:
    owner, buyer, _ = await team(client)
    async with graphql(client, buyer) as before, graphql(client, buyer) as after:
        old = await before.subscribed(ORDER)
        # As a re-check that found new roles leaves this connection, while the other still runs as before.
        caller = after.connection.caller
        after.connection.caller = replace(caller, actor=replace(caller.actor, roles=caller.actor.roles | {"owner"}))
        new = await after.subscribed(ORDER)
        runs.clear()
        order = await place(client, buyer, "tea", customer="Bo")
        expected = {"orderCreated": {"id": order, "item": "tea", "customer": {"name": "Bo"}}}
        assert await before.data(old) == expected
        assert await after.data(new) == expected
    assert len(runs) == 2  # one user, two sets of roles: two receiver groups, two runs
    assert sorted("owner" in run.root.caller.actor.roles for run in runs) == [False, True]


async def test_organizations_never_share_a_result(client: TestClient, runs: list[Run]) -> None:
    owner_a, _, _ = await team(client, "A")
    owner_b, _, _ = await team(client, "B")
    query = "subscription { orderCreated { id } }"
    async with graphql(client, owner_a) as a, graphql(client, owner_b) as b:
        in_a = await a.subscribed(query)
        in_b = await b.subscribed(query)
        runs.clear()
        order_b = await place(client, owner_b)
        assert await b.data(in_b) == {"orderCreated": {"id": order_b}}
        order_a = await place(client, owner_a)
        assert await a.data(in_a) == {"orderCreated": {"id": order_a}}  # B's order never came first
    assert len(runs) == 2
    assert [run.root.caller.organization_id for run in runs] == [
        b.connection.caller.organization_id, a.connection.caller.organization_id,
    ]


async def test_json_events_run_once_per_receiver_group(client: TestClient, runs: list[Run]) -> None:
    owner, _, _ = await team(client)
    async with graphql(client, owner) as socket:
        ids = [await socket.subscribed("subscription { alertsRaised }") for _ in range(3)]
        runs.clear()
        await call(client, owner, "raise_alert", text="hi")
        for id in ids:
            assert await socket.data(id) == {"alertsRaised": {"text": "hi"}}
    assert len(runs) == 1


async def test_a_subscription_ended_while_running_the_shared_event_leaves_the_others_their_result(
    client: TestClient, runs: list[Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.models import persistence

    owner, buyer, _ = await team(client)
    original = persistence.load_related
    entered = asyncio.Event()
    release = asyncio.Event()

    async def stalls_once(records: Any, name: str) -> Any:
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await original(records, name)

    monkeypatch.setattr(persistence, "load_related", stalls_once)
    async with graphql(client, buyer) as socket:
        ids = [await socket.subscribed(ORDER) for _ in range(3)]
        runs.clear()
        order = await place(client, buyer, "tea", customer="Bo")
        await asyncio.wait_for(entered.wait(), 3)
        # The subscription whose task runs the shared execution ends (its client's `complete`).
        running = socket.connection._running  # pyright: ignore[reportPrivateUsage]
        owner_id = next(id for id, task in running.items() if task is runs[0].task)
        await socket.ws.send_json({"id": owner_id, "type": "complete"})
        await until(lambda: owner_id not in socket.connection.streams)
        release.set()
        rest = [id for id in ids if id != owner_id]
        frames = {frame["id"]: frame for frame in [await socket.frame() for _ in rest]}
    expected = {"orderCreated": {"id": order, "item": "tea", "customer": {"name": "Bo"}}}
    assert {id: frame["payload"] for id, frame in frames.items()} == {id: {"data": expected} for id in rest}

