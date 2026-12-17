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

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(_RESOLVE_DELAY)
        return await original(*args, **kwargs)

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


async def _membership(user: Any) -> Any:
    from bast.organizations.models import Membership

    async with context(actor=system("t"), org=None, label="t"):
        return (await Membership.where(user_id=user.id).get())[0]


async def _rename(organization: int, order_id: int, item: str) -> None:
    from tests.apps.subscriptionshop import Order

    async with context(actor=system("t"), org=organization, label="t"):
        order = await Order.find(order_id)
        order.item = item
        await order.save()
        realtime.publish_record(order)


@pytest.mark.parametrize("revoke_first", [False, True], ids=["data-then-revoke", "revoke-then-data"])
async def test_an_api_key_revoked_in_the_commit_that_changes_a_record_gets_none_of_it(
    shop: AppFactory, broker: dict[str, Any], monkeypatch: pytest.MonkeyPatch, revoke_first: bool
) -> None:
    """The credential path (`CREDENTIALS_CHANGED`, as `revoke_api_key` emits it): the key's connections close 4441
    with none of the commit's change. The action commits on its own, so the test deletes the key and emits the
    action's event itself, in a commit that also changes the record."""
    from bast.events import CREDENTIALS_CHANGED

    async with shop(realtime_recheck_interval=3600, **broker) as client:
        from tests.apps.subscriptionshop import Order  # the app's own, once built

        owner, _, _ = await team(client)
        order_id = await place(client, owner)
        organization = (await _membership(owner)).organization_id
        key = await client.api_keys.create(org=organization, role="owner")  # reads every order of the organization
        async with (
            client.as_api_key(key).websocket() as ws,
            client.as_api_key(key).graphql_socket() as socket,
        ):
            assert (await ws.subscribe(f"orders.{order_id}"))["type"] == "subscribed"
            updates = await socket.subscribe(f"subscription {{ orderUpdated(id: {order_id}) {{ id item }} }}")
            _slow_resolve(monkeypatch)
            async with context(actor=system("t"), org=organization, label="t") as ctx:

                async def revoke() -> None:
                    await key.model.delete()
                    ctx.emit(CREDENTIALS_CHANGED, {"actor_type": "api_key", "actor_id": str(key.model.id)})

                if revoke_first:
                    await revoke()
                order = await Order.find(order_id)
                order.item = "renamed after the revocation"
                await order.save()
                realtime.publish_record(order)
                if not revoke_first:
                    await revoke()
            (received, rest_code), graphql_code = await asyncio.gather(
                _rest_until_closed(ws), _graphql_until_closed(socket)
            )
            assert received == [] and updates.events == []
            assert rest_code == graphql_code == CloseCode.REVOKED


async def test_a_member_removed_in_the_commit_that_publishes_a_topic_and_an_event_gets_neither(
    shop: AppFactory, broker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Data that is not re-read waits too: a topic publication on /realtime and a GraphQL JSON event."""
    realtime.channel("alerts", policy="alerts.read")
    async with shop(realtime_recheck_interval=3600, **broker) as client:
        owner, _, _ = await team(client)  # `alerts.read` needs the owner role
        membership = await _membership(owner)
        async with (
            client.as_user(owner).websocket() as ws,
            client.as_user(owner).graphql_socket() as socket,
        ):
            assert (await ws.subscribe("alerts"))["type"] == "subscribed"
            alerts = await socket.subscribe("subscription { alertsRaised }")
            _slow_resolve(monkeypatch)
            async with context(actor=system("t"), org=membership.organization_id, label="t") as ctx:
                realtime.publish("alerts", {"text": "after the removal"})
                ctx.emit("alerts.raised", {"text": "after the removal"})
                await membership.delete()
                ctx.emit("member.removed", {"organization_id": membership.organization_id, "user_id": owner.id, "role": "owner"})
            (received, rest_code), graphql_code = await asyncio.gather(
                _rest_until_closed(ws), _graphql_until_closed(socket)
            )
            assert received == [] and alerts.events == []
            assert rest_code == graphql_code == CloseCode.REMOVED


async def test_the_members_connection_in_another_organization_still_gets_its_data(
    shop: AppFactory, broker: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removed from one organization, the member's connection in another one is not held: its publication arrives."""
    from bast.organizations.models import Membership

    async with shop(realtime_recheck_interval=3600, **broker) as client:
        _, member, _ = await team(client)
        removed_from = (await _membership(member)).organization_id
        other = await client.orgs.create("Elsewhere")
        async with context(actor=system("t"), org=None, label="t"):
            await Membership(user_id=member.id, organization_id=other.id, role="member").save()
        theirs = (await client.as_user(member).in_org(other).call("place_order", {"item": "tea"})).ok()["id"]
        async with client.as_user(member).in_org(other).websocket() as ws:
            assert (await ws.subscribe(f"orders.{theirs}"))["type"] == "subscribed"
            _slow_resolve(monkeypatch)
            async with context(actor=system("t"), org=None, label="t") as ctx:
                await (await Membership.where(user_id=member.id, organization_id=removed_from).get())[0].delete()
                ctx.emit("member.removed", {"organization_id": removed_from, "user_id": member.id, "role": "member"})
            await _rename(other.id, theirs, "still theirs")
            pushed = await ws.next_message(timeout=5.0)
            assert pushed["channel"] == f"orders.{theirs}" and pushed["data"]["item"] == "still theirs"


async def test_a_stalled_re_check_holds_delivery_up_once_and_costs_only_its_connection(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A re-check that has not ended within `event_timeout` of the change (a stalled database) fails closed: its
    connection gets no publication while it runs, logged once. Publications wait for it only within that bound:
    another subscriber of the same channel gets three of them, one after another, in about one bound, not three."""
    bound = 1.0
    async with shop(realtime_recheck_interval=3600) as client:
        owner, member, _ = await team(client)
        order_id = await place(client, member)
        organization = (await _membership(member)).organization_id
        async with client.as_user(member).websocket() as stalled, client.as_user(owner).websocket() as healthy:
            for ws in (stalled, healthy):
                assert (await ws.subscribe(f"orders.{order_id}"))["type"] == "subscribed"
            found = runtime()
            monkeypatch.setattr(found, "event_timeout", bound)
            never = asyncio.Event()

            async def hang(*args: Any, **kwargs: Any) -> Any:
                await never.wait()  # every try of the re-check runs past its bound

            monkeypatch.setattr(found, "resolve", hang)
            loop = asyncio.get_running_loop()
            started = loop.time()
            await _remove_and_update(client, member, order_id, removal_first=True)
            for n in (2, 3):
                await _rename(organization, order_id, f"rename {n}")
            for _ in range(3):  # each push re-reads the record: the three may all carry the last rename
                assert (await healthy.next_message(timeout=5.0))["channel"] == f"orders.{order_id}"
            assert loop.time() - started < 2 * bound  # held up once, not once per publication
            await stalled.no_message(wait=0.5)
            assert caplog.text.count("re-checks of a changed credential ran past") == 1


async def test_a_re_check_that_errors_costs_its_connection_publications_until_one_succeeds(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A re-check after a change that ends with an error that is no refusal keeps the connection (as before) but
    fails closed: it gets nothing until a later re-check resolves the caller; then it gets publications again."""
    async with shop(realtime_recheck_interval=3600) as client:
        _, member, _ = await team(client)
        order_id = await place(client, member)
        membership = await _membership(member)
        async with client.as_user(member).websocket() as ws:
            assert (await ws.subscribe(f"orders.{order_id}"))["type"] == "subscribed"
            (connection,) = [c for c in runtime().live if c.caller.actor.id == str(member.id)]
            found = runtime()
            original = found.resolve

            async def broken(*args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("caller step bug")

            monkeypatch.setattr(found, "resolve", broken)
            async with context(actor=system("t"), org=membership.organization_id, label="t") as ctx:
                # announced as removed, but still a member: only the error decides what happens
                ctx.emit("member.removed", {"organization_id": membership.organization_id, "user_id": member.id, "role": "member"})
            await _rename(membership.organization_id, order_id, "while unresolved")
            await ws.no_message(wait=0.5)
            assert connection.unresolved and not connection.closing
            assert "Re-checking a realtime connection's caller failed" in caplog.text
            monkeypatch.setattr(found, "resolve", original)
            assert await connection.recheck()
            await _rename(membership.organization_id, order_id, "resolved again")
            pushed = await ws.next_message(timeout=5.0)
            assert pushed["data"]["item"] == "resolved again"


async def test_a_connection_whose_re_check_ended_unresolved_is_forgotten_when_it_closes(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kept out of publications while unresolved, then gone: nothing is kept for it (and delivery is back on the
    path that waits for nothing)."""
    async with shop(realtime_recheck_interval=3600) as client:
        _, member, _ = await team(client)
        membership = await _membership(member)
        found = runtime()

        async def broken(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("caller step bug")

        async with client.as_user(member).websocket() as ws:
            assert (await ws.ping("p"))["type"] == "pong"
            (connection,) = [c for c in found.live if c.caller.actor.id == str(member.id)]
            monkeypatch.setattr(found, "resolve", broken)
            async with context(actor=system("t"), org=membership.organization_id, label="t") as ctx:
                ctx.emit("member.removed", {"organization_id": membership.organization_id, "user_id": member.id, "role": "member"})

            def unresolved() -> bool:
                change = found.changing.get(connection)
                return change is not None and change.task is None

            loop = asyncio.get_running_loop()
            deadline = loop.time() + 3
            while not unresolved():
                assert loop.time() < deadline
                await asyncio.sleep(0.01)
        deadline = loop.time() + 3
        while connection in found.live:
            assert loop.time() < deadline
            await asyncio.sleep(0.01)
        assert found.changing == {}


async def test_another_change_does_not_push_a_running_re_checks_bound_back(
    shop: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changes arriving while a stalled re-check runs keep its first bound: delivery is held up once."""
    bound = 1.0
    async with shop(realtime_recheck_interval=3600) as client:
        _, member, _ = await team(client)
        async with client.as_user(member).websocket() as ws:
            assert (await ws.ping("p"))["type"] == "pong"
            found = runtime()
            (connection,) = [c for c in found.live if c.caller.actor.id == str(member.id)]
            monkeypatch.setattr(found, "event_timeout", bound)
            never = asyncio.Event()

            async def hang(*args: Any, **kwargs: Any) -> Any:
                await never.wait()

            monkeypatch.setattr(found, "resolve", hang)
            recheck = {"kind": "recheck", "actor_type": "user", "actor_id": str(member.id), "organization": None}
            await found.receive(recheck)
            first = found.changing[connection].deadline
            await asyncio.sleep(bound / 2)
            await found.receive(recheck)
            assert found.changing[connection].deadline == first
