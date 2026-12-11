"""A commit that both changes data and revokes someone's access: the re-check wins. The member removed gets
nothing the same commit changed, on /realtime or over a GraphQL subscription, whichever order the commit made the
changes in, with the memory broker and with Redis; their connections close 4442.

The caller re-check is slowed down (its `resolve` waits), so a delivery that does not wait for it would read the
record as the member's old caller and send it before the close."""

import asyncio
import uuid
from typing import Any

import pytest
from pydantic import SecretStr

from bast import realtime
from bast._context import context, system
from bast.realtime import CloseCode
from bast.testing import TestClient
from bast.testing.websocket import GraphQLSocket, TestWebSocket, WebSocketClosed
from tests.realtime.test_redis import patient_brokers as patient_brokers  # noqa: F401  (autouse: same 5 s brokers)
from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.support import place, runtime, team

_RESOLVE_DELAY = 0.3
"""How long each caller re-check is held up: longer than delivering one record takes here."""


@pytest.fixture(params=["memory", "redis"])
def broker(request: pytest.FixtureRequest) -> dict[str, Any]:
    """The app's broker settings: the memory broker, or Redis (needs `TEST_REDIS_URL`) on a channel of its own."""
    if request.param == "memory":
        return {}
    redis_url: str = request.getfixturevalue("redis_url")
    return {
        "realtime_broker": "redis",
        "redis_url": SecretStr(redis_url),
        "realtime_redis_channel": f"bast:realtime:test:{uuid.uuid4().hex}",
    }


def _slow_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    found = runtime()
    original = found.resolve

    async def slow(*args: Any) -> Any:
        await asyncio.sleep(_RESOLVE_DELAY)
        return await original(*args)

    monkeypatch.setattr(found, "resolve", slow)


async def _rest_until_closed(ws: TestWebSocket, timeout: float = 5.0) -> tuple[list[Any], int]:
    """Every message the /realtime socket gets before it closes, and the close code."""
    received: list[Any] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            received.append(await ws.receive_json(timeout=max(0.0, deadline - loop.time())))
        except WebSocketClosed as closed:
            return received, closed.code


async def _graphql_until_closed(socket: GraphQLSocket, timeout: float = 5.0) -> int:
    """Read the GraphQL socket (each frame to its subscription) until it closes; the close code."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            await socket._pump(max(0.0, deadline - loop.time()))  # pyright: ignore[reportPrivateUsage]
        except WebSocketClosed as closed:
            return closed.code


async def _remove_and_update(client: TestClient, member: Any, order_id: int, *, removal_first: bool) -> None:
    """One commit: rename `member`'s order (published to its record channel, and to GraphQL by the save) and
    remove `member` from the organization, in the order asked."""
    from bast.organizations.models import Membership
    from tests.apps.subscriptionshop import Order

    async with context(actor=system("t"), org=None, label="t"):
        membership = (await Membership.where(user_id=member.id).get())[0]
    organization = membership.organization_id

    async def remove(ctx: Any) -> None:
        await membership.delete()
        ctx.emit("member.removed", {"organization_id": organization, "user_id": member.id, "role": membership.role})

    async def update() -> None:
        order = await Order.find(order_id)
        order.item = "renamed after the removal"
        await order.save()
        realtime.publish_record(order)

    async with context(actor=system("t"), org=organization, label="t") as ctx:
        if removal_first:
            await remove(ctx)
            await update()
        else:
            await update()
            await remove(ctx)


@pytest.mark.parametrize("removal_first", [False, True], ids=["data-then-removal", "removal-then-data"])
async def test_a_member_removed_in_the_commit_that_changes_a_record_gets_none_of_it(
    shop: AppFactory, broker: dict[str, Any], monkeypatch: pytest.MonkeyPatch, removal_first: bool
) -> None:
    async with shop(realtime_recheck_interval=3600, **broker) as client:
        _, member, _ = await team(client)
        order_id = await place(client, member)  # the member's own order: they may read it until removed
        async with (
            client.as_user(member).websocket() as ws,
            client.as_user(member).graphql_socket() as socket,
        ):
            assert (await ws.subscribe(f"orders.{order_id}"))["type"] == "subscribed"
            updates = await socket.subscribe(f"subscription {{ orderUpdated(id: {order_id}) {{ id item }} }}")
            _slow_resolve(monkeypatch)
            await _remove_and_update(client, member, order_id, removal_first=removal_first)
            (received, rest_code), graphql_code = await asyncio.gather(
                _rest_until_closed(ws), _graphql_until_closed(socket)
            )
            assert received == []
            assert rest_code == CloseCode.REMOVED
            assert updates.events == []
            assert graphql_code == CloseCode.REMOVED


async def test_a_member_still_in_the_organization_gets_the_commits_data(
    shop: AppFactory, broker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: the same commit, removing someone else, reaches the member at once, on both doors."""
    async with shop(realtime_recheck_interval=3600, **broker) as client:
        _, member, other = await team(client)
        order_id = await place(client, member)
        async with (
            client.as_user(member).websocket() as ws,
            client.as_user(member).graphql_socket() as socket,
        ):
            assert (await ws.subscribe(f"orders.{order_id}"))["type"] == "subscribed"
            updates = await socket.subscribe(f"subscription {{ orderUpdated(id: {order_id}) {{ id item }} }}")
            _slow_resolve(monkeypatch)
            await _remove_and_update(client, other, order_id, removal_first=True)
            pushed = await ws.next_message(timeout=5.0)
            assert pushed["channel"] == f"orders.{order_id}" and pushed["data"]["item"] == "renamed after the removal"
            assert (await updates.next(timeout=5.0))["data"] == {
                "orderUpdated": {"id": order_id, "item": "renamed after the removal"}
            }


@pytest.mark.parametrize("removal_first", [False, True], ids=["data-then-removal", "removal-then-data"])
async def test_a_commits_re_check_reaches_the_broker_before_its_data(shop: AppFactory, removal_first: bool) -> None:
    """Whatever order the commit made its changes in, the broker gets the re-check first, then its data in the
    order it was made (the GraphQL batch is queued by the save, before `publish_record`)."""
    from tests.subscriptions.conftest import RecordingBroker

    async with shop(realtime_recheck_interval=3600) as client:
        _, member, _ = await team(client)
        order_id = await place(client, member)
        recording = RecordingBroker()
        runtime().broker = recording
        await _remove_and_update(client, member, order_id, removal_first=removal_first)
        assert [message["kind"] for message in recording.messages] == ["recheck", "graphql.batch", "record"]
        assert recording.messages[0]["actor_id"] == str(member.id)


async def test_a_re_check_past_its_bound_costs_the_member_the_publication(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A re-check that has not ended within `event_timeout` (a stalled database) fails closed: its connection
    misses the publication it held up, which is logged, and the others are not held up longer than that."""
    async with shop(realtime_recheck_interval=3600) as client:
        _, member, _ = await team(client)
        order_id = await place(client, member)
        async with client.as_user(member).websocket() as ws:
            assert (await ws.subscribe(f"orders.{order_id}"))["type"] == "subscribed"
            found = runtime()
            monkeypatch.setattr(found, "event_timeout", 0.2)
            stalled = asyncio.Event()

            async def hang(*args: Any) -> Any:
                await stalled.wait()  # never set: every try of the re-check runs past its bound

            monkeypatch.setattr(found, "resolve", hang)
            await _remove_and_update(client, member, order_id, removal_first=True)
            await ws.no_message(wait=1.0)
            assert "re-checks of a changed credential ran past 0.2s" in caplog.text
