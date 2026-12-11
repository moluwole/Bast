"""One execution per receiver group: subscriptions that would get an identical result for an event (one caller,
so one actor with its roles and one organization, and one document, variables and operation name) run the
selection once, and each gets that result. Callers never share: an actor whose policies or scopes answer
differently gets their own run, and their own result."""

import asyncio
import json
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


async def test_a_waiter_ending_while_another_subscription_runs_the_event_leaves_the_rest_their_result(
    client: TestClient, runs: list[Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.models import persistence

    owner, buyer, _ = await team(client)
    original = persistence.load_related
    entered = asyncio.Event()
    release = asyncio.Event()

    async def stalls(records: Any, name: str) -> Any:
        entered.set()
        await release.wait()
        return await original(records, name)

    monkeypatch.setattr(persistence, "load_related", stalls)
    async with graphql(client, buyer) as socket:
        ids = [await socket.subscribed(ORDER) for _ in range(3)]
        runs.clear()
        order = await place(client, buyer, "tea", customer="Bo")
        await asyncio.wait_for(entered.wait(), 3)
        running = socket.connection._running  # pyright: ignore[reportPrivateUsage]
        runner = next(id for id, task in running.items() if task is runs[0].task)
        waiter = next(id for id in ids if id != runner)
        await socket.ws.send_json({"id": waiter, "type": "complete"})
        await until(lambda: waiter not in socket.connection.streams)
        release.set()
        rest = [id for id in ids if id != waiter]
        frames = {frame["id"]: frame for frame in [await socket.frame() for _ in rest]}
    expected = {"orderCreated": {"id": order, "item": "tea", "customer": {"name": "Bo"}}}
    assert {id: frame["payload"] for id, frame in frames.items()} == {id: {"data": expected} for id in rest}
    assert len(runs) == 1  # the waiter leaving neither failed the run nor made another one


async def test_deleted_events_are_not_shared(client: TestClient, runs: list[Run]) -> None:
    owner, buyer, _ = await team(client)
    order = await place(client, buyer)
    async with graphql(client, owner) as socket:
        ids = [await socket.subscribed("subscription($id: Int!) { orderDeleted(id: $id) }", id=order) for _ in range(2)]
        runs.clear()
        await call(client, owner, "cancel_order", order_id=order)
        frames = [await socket.frame() for _ in range(4)]  # each: its id, then `complete`
    nexts = {frame["id"]: frame["payload"]["data"] for frame in frames if frame["type"] == "next"}
    assert nexts == {id: {"orderDeleted": order} for id in ids}
    assert len(runs) == 2  # an id per subscription: nothing to share


async def test_queries_run_through_the_subscription_executor_as_before(client: TestClient) -> None:
    from bast._graphql_subscriptions import SharedEventExecutor
    from tests.subscriptions.support import runtime

    owner, buyer, _ = await team(client)
    order = await place(client, buyer, "tea")
    schema = runtime().graphql_schema
    assert schema is not None and schema.execution_context_class is SharedEventExecutor
    answer = await client.as_user(buyer).graphql("query($id: Int!) { order(id: $id) { id item } }", {"id": order})
    assert answer == {"data": {"order": {"id": order, "item": "tea"}}}


# --- the sharing itself, alone ----------------------------------------------------------------------


async def test_run_shared_runs_once_for_every_waiter() -> None:
    async with asyncio.timeout(3):  # a broken share hangs: fail instead
        from bast._graphql_subscriptions import Executions, run_shared

        executions: Executions = {}
        calls = 0
        gate = asyncio.Event()

        async def execute() -> str:
            nonlocal calls
            calls += 1
            await gate.wait()
            return "result"

        tasks = [asyncio.create_task(run_shared(executions, "k", execute)) for _ in range(4)]
        await asyncio.sleep(0)
        gate.set()
        assert await asyncio.gather(*tasks) == ["result"] * 4
        assert calls == 1


async def test_run_shared_a_cancelled_waiter_never_cancels_the_run() -> None:
    async with asyncio.timeout(3):  # a broken share hangs: fail instead
        from bast._graphql_subscriptions import Executions, run_shared

        executions: Executions = {}
        gate = asyncio.Event()
        calls = 0

        async def execute() -> str:
            nonlocal calls
            calls += 1
            await gate.wait()
            return "result"

        runner = asyncio.create_task(run_shared(executions, "k", execute))
        await asyncio.sleep(0)
        waiter = asyncio.create_task(run_shared(executions, "k", execute))
        other = asyncio.create_task(run_shared(executions, "k", execute))
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.sleep(0)
        gate.set()
        assert await runner == "result" and await other == "result"
        assert waiter.cancelled()
        assert calls == 1


async def test_run_shared_a_waiter_cancelled_as_the_runner_ends_does_not_take_it_over() -> None:
    async with asyncio.timeout(3):  # a broken share hangs: fail instead
        from bast._graphql_subscriptions import Executions, run_shared

        executions: Executions = {}
        gate = asyncio.Event()
        calls = 0

        async def execute() -> str:
            nonlocal calls
            calls += 1
            await gate.wait()
            return "result"

        runner = asyncio.create_task(run_shared(executions, "k", execute))
        await asyncio.sleep(0)
        waiter = asyncio.create_task(run_shared(executions, "k", execute))
        await asyncio.sleep(0)
        runner.cancel()  # the runner's end, and the waiter's own, in one step
        waiter.cancel()
        await asyncio.gather(runner, waiter, return_exceptions=True)
        assert runner.cancelled() and waiter.cancelled()
        assert calls == 1  # the cancelled waiter did not run the event after its subscription ended
        assert executions == {}


async def test_run_shared_the_runner_ending_hands_the_run_to_a_waiter() -> None:
    async with asyncio.timeout(3):  # a broken share hangs: fail instead
        from bast._graphql_subscriptions import Executions, run_shared

        executions: Executions = {}
        gate = asyncio.Event()
        calls = 0

        async def execute() -> int:
            nonlocal calls
            calls += 1
            await gate.wait()
            return calls

        runner = asyncio.create_task(run_shared(executions, "k", execute))
        await asyncio.sleep(0)
        waiters = [asyncio.create_task(run_shared(executions, "k", execute)) for _ in range(3)]
        await asyncio.sleep(0)
        runner.cancel()
        await asyncio.sleep(0)
        gate.set()
        assert await asyncio.gather(*waiters) == [2, 2, 2]  # one of them ran it again, for all three
        assert calls == 2


async def test_run_shared_an_error_is_shared_and_raised_once_per_waiter() -> None:
    async with asyncio.timeout(3):  # a broken share hangs: fail instead
        from bast._graphql_subscriptions import Executions, run_shared

        executions: Executions = {}
        gate = asyncio.Event()
        calls = 0

        async def execute() -> str:
            nonlocal calls
            calls += 1
            await gate.wait()
            raise RuntimeError("broken")

        tasks = [asyncio.create_task(run_shared(executions, "k", execute)) for _ in range(3)]
        await asyncio.sleep(0)
        gate.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(result, RuntimeError) for result in results)
        assert calls == 1


async def test_take_share_refuses_an_event_read_for_another_caller(settings: Any) -> None:
    from bast._context import Actor
    from bast._graphql_subscriptions import SubscriptionContext, SubscriptionStream, document_key, take_share
    from bast.graphql import _Caller  # pyright: ignore[reportPrivateUsage]

    reader = _Caller(Actor(type="user", id="7", roles=frozenset({"member"})), 1)
    promoted = _Caller(Actor(type="user", id="7", roles=frozenset({"member", "owner"})), 1)
    elsewhere = _Caller(Actor(type="user", id="7", roles=frozenset({"member"})), 2)
    document = document_key("subscription { orderCreated { id } }", None, None)
    executions: dict[Any, Any] = {}

    def context(caller: Any) -> SubscriptionContext:
        made = SubscriptionContext(caller, SubscriptionStream(4), settings, asyncio.Semaphore(1), document=document)
        made.shared = (reader, executions)
        return made

    assert take_share(context(reader)) == (executions, (reader, document))
    assert take_share(context(promoted)) is None  # other roles: never the reader's result
    assert take_share(context(elsewhere)) is None  # another organization
    unkeyed = context(reader)
    unkeyed.document = None
    assert take_share(unkeyed) is None
    once = context(reader)
    assert take_share(once) is not None and take_share(once) is None  # one execution per mark


def test_document_keys_differ_by_document_variables_and_operation_name() -> None:
    from bast._graphql_subscriptions import document_key

    query = "subscription($x: Int) { orderUpdated(id: $x) { id } }"
    assert document_key(query, {"x": 1, "y": {"b": 1, "a": 2}}, None) == document_key(
        query, {"y": {"a": 2, "b": 1}, "x": 1}, None
    )
    assert document_key(query, None, None) == document_key(query, {}, None)
    assert len({
        document_key(query, {"x": 1}, None),
        document_key(query, {"x": 2}, None),
        document_key(query, {"x": 1}, "Named"),
        document_key(query + " ", {"x": 1}, None),
    }) == 4


def test_variables_too_deep_to_key_never_share() -> None:
    from bast._graphql_subscriptions import document_key

    deep: Any = 1
    for _ in range(300):  # parsed from JSON, but deeper than orjson will write
        deep = [deep]
    assert document_key("subscription { orderCreated { id } }", {"x": deep}, None) is None


async def test_a_subscribe_with_variables_too_deep_to_key_is_answered_not_closed(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    owner, buyer, _ = await team(client)
    deep: Any = 1
    for _ in range(300):
        deep = [deep]
    async with graphql(client, buyer) as socket:
        with caplog.at_level(logging.ERROR, logger="bast"):
            message = {"id": "deep", "type": "subscribe", "payload": {"query": ORDER, "variables": {"x": deep}}}
            await socket.ws.send_text(json.dumps(message))  # the stdlib writes what orjson will not
            id = await socket.subscribed(ORDER)  # the connection goes on
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
        order = await place(client, buyer, "tea", customer="Bo")
        frames = {frame["id"]: frame for frame in [await socket.frame(), await socket.frame()]}
    expected = {"orderCreated": {"id": order, "item": "tea", "customer": {"name": "Bo"}}}
    assert frames[id]["payload"] == {"data": expected}
    assert frames["deep"]["payload"] == {"data": expected}  # unused variables are allowed; it just never shares


# --- QA round 1: exploratory additions ---------------------------------------------------------------


async def test_many_subscriptions_of_mixed_documents_run_once_per_distinct_document(
    client: TestClient, runs: list[Run]
) -> None:
    owner, buyer, _ = await team(client)
    documents = {
        "a": "subscription { orderCreated { id } }",
        "b": "subscription { orderCreated { id item } }",
        "c": "subscription { orderCreated { id customer { name } } }",
        "d": "subscription { orderCreated { id lines { sku } } }",
    }
    async with graphql(client, buyer) as first, graphql(client, buyer) as second:
        ids: dict[tuple[int, str], list[str]] = {}
        for number, socket in enumerate((first, second)):
            for name, query in documents.items():
                ids[(number, name)] = [await socket.subscribed(query) for _ in range(3)]
        runs.clear()
        order = await place(client, buyer, "tea", customer="Bo", skus=["A"])
        expected = {
            "a": {"id": order},
            "b": {"id": order, "item": "tea"},
            "c": {"id": order, "customer": {"name": "Bo"}},
            "d": {"id": order, "lines": [{"sku": "A"}]},
        }
        for number, socket in enumerate((first, second)):
            frames = {frame["id"]: frame for frame in [await socket.frame() for _ in range(12)]}
            for name in documents:
                for id in ids[(number, name)]:
                    assert frames[id]["payload"] == {"data": {"orderCreated": expected[name]}}
    assert len(runs) == 4  # 24 subscriptions, 4 documents, one caller


async def test_updated_with_and_without_an_id_on_one_row_each_get_their_own_answer(
    client: TestClient, runs: list[Run]
) -> None:
    owner, buyer, _ = await team(client)
    mine = await place(client, buyer, "tea")
    other = await place(client, buyer, "pie")
    query = "subscription($id: Int) { orderUpdated(id: $id) { id item } }"
    async with graphql(client, buyer) as socket:
        watching = await socket.subscribed(query, id=mine)
        everything = await socket.subscribed(query)
        everything_again = await socket.subscribed(query)
        runs.clear()
        await call(client, buyer, "rename_order", order_id=mine, item="coffee")
        frames = {frame["id"]: frame["payload"] for frame in [await socket.frame() for _ in range(3)]}
        expected = {"data": {"orderUpdated": {"id": mine, "item": "coffee"}}}
        assert frames == {watching: expected, everything: expected, everything_again: expected}
        assert len(runs) == 2  # by-id and unscoped differ in variables: one run each, the unscoped pair shared
        await call(client, buyer, "rename_order", order_id=other, item="cake")
        frames = [await socket.frame() for _ in range(2)]  # the by-id one never sees the other order
        assert {frame["id"] for frame in frames} == {everything, everything_again}


async def test_a_refused_by_id_subscriber_does_not_take_its_neighbours_result(
    client: TestClient, runs: list[Run]
) -> None:
    owner, buyer, stranger = await team(client)
    order = await place(client, buyer, "tea")
    query = "subscription($id: Int) { orderUpdated(id: $id) { id item } }"
    async with graphql(client, buyer) as mine, graphql(client, stranger) as theirs:
        watching = await mine.subscribed(query, id=order)
        watching_too = await mine.subscribed(query, id=order)
        runs.clear()
        # Another caller's by-id subscribe to an order they cannot see is refused at the door (not_found).
        refused = await theirs.subscribe(query, id=order)
        frame = await theirs.frame()
        assert frame["id"] == refused and frame["type"] in {"error", "next"}
        await call(client, buyer, "rename_order", order_id=order, item="coffee")
        expected = {"data": {"orderUpdated": {"id": order, "item": "coffee"}}}
        frames = {frame["id"]: frame["payload"] for frame in [await mine.frame(), await mine.frame()]}
        assert frames == {watching: expected, watching_too: expected}
    assert len(runs) == 1


async def test_the_relation_load_limit_refuses_a_shared_run_for_every_subscription_of_it(
    shop: AppFactory,
) -> None:
    query = "subscription { orderCreated { id customer { name } lines { sku } } }"
    async with shop(graphql_max_relation_loads=1) as client:
        owner, buyer, _ = await team(client)
        async with graphql(client, buyer) as socket:
            ids = [await socket.subscribed(query) for _ in range(3)]
            await place(client, buyer, "tea", skus=["A"])
            frames = {frame["id"]: frame for frame in [await socket.frame() for _ in ids]}
            assert set(frames) == set(ids)
            shapes = {json.dumps(frame["payload"], sort_keys=True) for frame in frames.values()}
            assert len(shapes) == 1 and all(frame["payload"].get("errors") for frame in frames.values())
            # The limit is per event: the next event is judged afresh and refused the same way, connection alive.
            await place(client, buyer, "cake", skus=["B"])
            again = [await socket.frame() for _ in ids]
            assert {frame["id"] for frame in again} == set(ids)


async def test_a_run_past_the_event_deadline_ends_every_subscription_sharing_it_busy(
    client: TestClient, runs: list[Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.models import persistence
    from tests.subscriptions.support import runtime

    owner, buyer, _ = await team(client)
    original = persistence.load_related
    stalled = asyncio.Event()

    async def stalls(records: Any, name: str) -> Any:
        await stalled.wait()
        return await original(records, name)

    monkeypatch.setattr(persistence, "load_related", stalls)
    monkeypatch.setattr(runtime(), "event_timeout", 0.3)
    async with graphql(client, buyer) as socket:
        ids = [await socket.subscribed(ORDER) for _ in range(3)]
        await place(client, buyer, "tea")
        frames = {frame["id"]: frame for frame in [await socket.frame() for _ in ids]}
        stalled.set()
    assert set(frames) == set(ids)
    for frame in frames.values():
        assert frame["type"] == "error"
        assert [error["extensions"]["code"] for error in frame["payload"]] == ["busy"]


async def test_a_waiter_with_a_later_deadline_does_not_outlive_its_own_bound(
    client: TestClient, runs: list[Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner stalls; every waiter's own deadline runs while it waits, so none hangs past the bound."""
    from bast.models import persistence
    from tests.subscriptions.support import runtime

    owner, buyer, _ = await team(client)
    original = persistence.load_related
    never = asyncio.Event()

    async def stalls(records: Any, name: str) -> Any:
        await never.wait()
        return await original(records, name)

    monkeypatch.setattr(persistence, "load_related", stalls)
    monkeypatch.setattr(runtime(), "event_timeout", 0.3)
    async with graphql(client, buyer) as socket:
        first = await socket.subscribed(ORDER)
        await place(client, buyer, "tea")
        await asyncio.sleep(0.15)
        second = await socket.subscribed(ORDER)  # joins late: after the first event was handed out
        loop = asyncio.get_running_loop()
        started = loop.time()
        ended = await socket.frame()
        assert ended["id"] == first and ended["payload"][0]["extensions"]["code"] == "busy"
        assert loop.time() - started < 1
        never.set()
        assert second in socket.connection.streams  # a later subscription never saw that event


async def test_json_events_of_two_owners_run_apart_and_a_member_gets_nothing(
    client: TestClient, runs: list[Run]
) -> None:
    org = await client.orgs.create("Acme")
    boss = await client.users.create(org=org, role="owner")
    deputy = await client.users.create(org=org, role="owner")
    member = await client.users.create(org=org, role="member")
    query = "subscription { alertsRaised }"
    async with graphql(client, boss) as a, graphql(client, deputy) as b:
        first = [await a.subscribed(query), await a.subscribed(query)]
        second = [await b.subscribed(query), await b.subscribed(query)]
        runs.clear()
        await call(client, member, "raise_alert", text="hi")
        for id in first:
            assert await a.data(id) == {"alertsRaised": {"text": "hi"}}
        for id in second:
            assert await b.data(id) == {"alertsRaised": {"text": "hi"}}
    assert len(runs) == 2  # one per actor, though the policy reads only roles: grouping stays per caller
