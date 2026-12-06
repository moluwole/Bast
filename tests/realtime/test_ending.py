"""Ending connections: the access token's expiry (4440), a revoked or rotated API key or a user signed out
everywhere (4441, at once), a member removed from the organization (4442, at once), and anything else the
periodic re-check finds."""

import asyncio
from typing import Any

import pytest

from bast._context import context, system
from bast.realtime import CloseCode
from bast.testing import TestClient
from tests.realtime.conftest import ShopFactory


def _runtime(client: TestClient) -> Any:
    runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
    assert runtime is not None
    return runtime


async def _membership(user: Any) -> Any:
    from bast.organizations.models import Membership

    async with context(actor=system("t"), org=None, label="t"):
        return (await Membership.where(user_id=user.id).get())[0]


async def _member(client: TestClient) -> Any:
    """A plain member of a new organization (whose owner is someone else)."""
    from bast.organizations.models import Organization

    owner = await client.users.create(org="Acme")
    membership = await _membership(owner)
    async with context(actor=system("t"), org=None, label="t"):
        org = await Organization.find(membership.organization_id)
    return await client.users.create(org=org, role="member")


async def test_a_connection_closes_when_its_token_expires(client: TestClient) -> None:
    from bast.auth.tokens import issue_access_token

    owner = await client.users.create(org="Acme")
    membership = await _membership(owner)
    token = issue_access_token(owner.id, ttl=1)
    async with client.websocket(authenticate=False) as ws:
        assert (await ws.auth(token=token, organization=membership.organization_id))["type"] == "ready"
        assert await ws.closed(timeout=4) == CloseCode.EXPIRED


async def test_a_revoked_api_key_closes_its_connections_at_once(shop: ShopFactory) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        key = await client.api_keys.create(org=membership.organization_id)
        async with client.as_api_key(key).websocket() as ws:
            (await client.as_user(owner).call("revoke_api_key", {"id": key.model.id})).ok()
            assert await ws.closed(timeout=3) == CloseCode.REVOKED


async def test_a_rotated_api_key_closes_its_connections_at_once(shop: ShopFactory) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        key = await client.api_keys.create(org=membership.organization_id)
        async with client.as_api_key(key).websocket() as ws:
            (await client.as_user(owner).call("rotate_api_key", {"id": key.model.id})).ok()
            assert await ws.closed(timeout=3) == CloseCode.REVOKED


async def test_signing_out_everywhere_closes_the_users_connections_at_once(shop: ShopFactory) -> None:
    from bast.auth.actions import _sign_out_everywhere  # pyright: ignore[reportPrivateUsage]

    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        other = await client.users.create(org="Elsewhere")
        async with client.as_user(owner).websocket() as ws, client.as_user(other).websocket() as bystander:
            async with context(actor=system("t"), org=None, label="t") as ctx:
                assert await _sign_out_everywhere(ctx, owner.id)
            assert await ws.closed(timeout=3) == CloseCode.REVOKED
            assert (await bystander.ping("p"))["type"] == "pong"


async def test_a_removed_member_is_closed_at_once(shop: ShopFactory) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        async with client.as_user(owner).websocket() as ws:
            async with context(actor=system("t"), org=None, label="t") as ctx:
                await membership.delete()
                ctx.emit(
                    "member.removed",
                    {"organization_id": membership.organization_id, "user_id": owner.id, "role": "owner"},
                )
            assert await ws.closed(timeout=3) == CloseCode.REMOVED


async def test_the_periodic_re_check_finds_the_rest(shop: ShopFactory) -> None:
    async with shop(realtime_recheck_interval=0.2) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        async with client.as_user(owner).websocket() as ws:
            async with context(actor=system("t"), org=None, label="t"):
                await membership.delete()  # by hand: no event
            assert await ws.closed(timeout=3) == CloseCode.REMOVED


async def test_a_deactivated_account_is_closed_revoked(shop: ShopFactory) -> None:
    from bast.auth.models import User

    async with shop(realtime_recheck_interval=0.2) as client:
        owner = await client.users.create(org="Acme")
        async with client.as_user(owner).websocket() as ws:
            async with context(actor=system("t"), org=None, label="t"):
                user = await User.find(owner.id)
                assert user is not None
                user.is_active = False
                await user.save()
            assert await ws.closed(timeout=3) == CloseCode.REVOKED


async def test_a_re_check_that_cannot_run_keeps_the_connection(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with shop(realtime_recheck_interval=0.1) as client:
        owner = await client.users.create(org="Acme")
        async with client.as_user(owner).websocket() as ws:
            runtime = _runtime(client)
            checked = asyncio.Event()

            async def down(headers: object) -> None:
                checked.set()
                raise RuntimeError("database down")

            monkeypatch.setattr(runtime, "resolve", down)
            await asyncio.wait_for(checked.wait(), 3)
            assert (await ws.ping("p"))["type"] == "pong"


async def test_an_ordinary_refusal_does_not_close_a_valid_connection(client: TestClient) -> None:
    member = await _member(client)
    async with client.as_user(member).websocket() as ws:
        for _ in range(3):
            assert (await ws.call("admin_only"))["error"]["code"] == "forbidden"
        await asyncio.sleep(0.1)
        assert (await ws.ping("p"))["type"] == "pong"


async def test_a_refused_call_re_checks_at_most_once_at_a_time(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    member = await _member(client)
    async with client.as_user(member).websocket() as ws:
        runtime = _runtime(client)
        calls = 0
        original = runtime.resolve

        async def counted(headers: object) -> object:
            nonlocal calls
            calls += 1
            return await original(headers)

        monkeypatch.setattr(runtime, "resolve", counted)
        for _ in range(10):
            await ws.call("admin_only")
        await asyncio.sleep(0.1)
        assert calls <= 1


async def test_closing_does_not_wait_for_a_long_call(client: TestClient) -> None:
    async with client.websocket() as ws:
        await ws.send_json({"type": "call", "id": "c1", "action": "nap", "input": {"seconds": 30}})
        await asyncio.sleep(0.05)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await _runtime(client).shut_down()
        assert loop.time() - started < 3
        assert await ws.closed() == CloseCode.GOING_AWAY


async def test_a_subscription_the_caller_may_no_longer_hold_is_dropped(shop: ShopFactory) -> None:
    async with shop(realtime_recheck_interval=0.2) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        async with client.as_user(owner).websocket() as ws:
            assert (await ws.subscribe("alerts"))["type"] == "subscribed"
            assert (await ws.subscribe("lobby"))["type"] == "subscribed"
            async with context(actor=system("t"), org=None, label="t"):
                membership.role = "member"
                await membership.save()
            assert await ws.receive_json(timeout=3) == {"type": "unsubscribed", "id": None, "channel": "alerts"}
            await ws.no_message(wait=0.5)
