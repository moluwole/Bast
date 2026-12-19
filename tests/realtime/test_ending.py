"""Ending connections: the access token's expiry (4440), a revoked or rotated API key or a user signed out
everywhere (4441, at once), a member removed from the organization (4442, at once), and anything else the
periodic re-check finds."""

import asyncio
from typing import Any

import pytest

from bast._context import context, system
from bast.realtime import CloseCode
from bast.testing import TestClient, assert_audited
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
    token = issue_access_token(owner.id, ttl=8)  # room for a slow `auth` on a loaded machine
    async with client.websocket(authenticate=False) as ws:
        assert (await ws.auth(token=token, organization=membership.organization_id))["type"] == "ready"
        assert await ws.closed(timeout=15) == CloseCode.EXPIRED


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


async def test_changing_the_password_closes_the_users_connections_at_once(shop: ShopFactory) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        other = await client.users.create(org="Elsewhere")
        async with client.as_user(owner).websocket() as ws, client.as_user(other).websocket() as bystander:
            changed = await client.as_user(owner).call(
                "change_password",
                {"current_password": "password-for-tests", "new_password": "a-fresh-long-passphrase-9"},
            )
            changed.ok()
            assert await ws.closed(timeout=3) == CloseCode.REVOKED
            assert (await bystander.ping("p"))["type"] == "pong"


async def test_logging_out_closes_that_sessions_connection_at_once_and_keeps_the_others(shop: ShopFactory) -> None:
    """17tnw2bv5tg: logout ends that sign-in's access token, and the user's open connections are re-checked at once:
    the logged-out session's closes, another session of the same user stays."""
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        credentials = {"email": owner.email, "password": "password-for-tests"}
        ended = (await client.anonymous().call("login", credentials)).ok()
        kept = (await client.anonymous().call("login", credentials)).ok()

        def bearer(tokens: dict[str, Any]) -> TestClient:
            return client.with_headers({"Authorization": f"Bearer {tokens['access_token']}"})

        async with bearer(ended).websocket() as ws, bearer(kept).websocket() as other:
            assert (await client.anonymous().call("logout", {"refresh_token": ended["refresh_token"]})).ok() == {"ok": True}
            assert await ws.closed(timeout=3) == CloseCode.REVOKED
            assert (await other.ping("p"))["type"] == "pong"
        async with bearer(ended).websocket(authenticate=False) as refused:
            answer = await refused.auth(token=ended["access_token"])
            assert answer["type"] != "ready", answer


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


async def test_remove_member_closes_the_members_connections_at_once(shop: ShopFactory) -> None:
    from bast.organizations.models import Organization

    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        async with context(actor=system("t"), org=None, label="t"):
            org = await Organization.find(membership.organization_id)
        member = await client.users.create(org=org, role="member")
        async with client.as_user(member).websocket() as ws:
            (await client.as_user(owner).in_org(org).call("remove_member", {"user_id": member.id})).ok()
            assert await ws.closed(timeout=3) == CloseCode.REMOVED


async def test_suspend_member_closes_the_members_connections_at_once(shop: ShopFactory) -> None:
    from bast.organizations.models import Organization

    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        async with context(actor=system("t"), org=None, label="t"):
            org = await Organization.find(membership.organization_id)
        member = await client.users.create(org=org, role="member")
        async with client.as_user(member).websocket() as ws:
            (await client.as_user(owner).in_org(org).call("suspend_member", {"user_id": member.id})).ok()
            assert await ws.closed(timeout=3) == CloseCode.REMOVED
        async with client.as_user(member).websocket(authenticate=False) as ws:
            from bast.auth.tokens import issue_access_token

            answer = await ws.auth(token=issue_access_token(member.id), organization=org.id)
            assert (answer["type"], answer["error"]["code"]) == ("error", "forbidden")


async def test_a_suspended_members_call_is_refused_before_the_close(shop: ShopFactory) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        async with client.as_user(owner).websocket() as ws:
            async with context(actor=system("t"), org=None, label="t"):
                membership.status = "suspended"
                await membership.save()  # by hand: no event, the connection is still open
            assert (await ws.call("announce", {"text": "still here?"}))["error"]["code"] == "forbidden"
            assert await ws.closed(timeout=5) == CloseCode.REMOVED  # the refusal re-checked the caller


async def test_a_removed_members_call_is_refused_before_the_close(shop: ShopFactory) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        async with client.as_user(owner).websocket() as ws:
            async with context(actor=system("t"), org=None, label="t"):
                await membership.delete()  # no event: the connection is still open
            assert (await ws.call("announce", {"text": "still here?"}))["error"]["code"] == "forbidden"
            assert await ws.closed(timeout=5) == CloseCode.REMOVED  # the refusal re-checked the caller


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
        await assert_audited(action="realtime.recheck", outcome="denied", via="websocket", count=1)


async def test_a_re_check_that_cannot_run_keeps_the_connection(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with shop(realtime_recheck_interval=0.1) as client:
        owner = await client.users.create(org="Acme")
        async with client.as_user(owner).websocket() as ws:
            runtime = _runtime(client)
            checked = asyncio.Event()

            async def down(*args: Any, **kwargs: Any) -> None:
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


async def _slow_resolve(client: TestClient, monkeypatch: pytest.MonkeyPatch, delay: float) -> list[int]:
    runtime = _runtime(client)
    original = runtime.resolve
    calls: list[int] = []

    async def slow(*args: Any, **kwargs: Any) -> object:
        calls.append(1)
        await asyncio.sleep(delay)
        return await original(*args, **kwargs)

    monkeypatch.setattr(runtime, "resolve", slow)
    return calls


async def test_a_refused_call_starts_one_re_check_at_a_time(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.realtime import connection as connection_module

    member = await _member(client)
    async with client.as_user(member).websocket() as ws:
        runtime = _runtime(client)
        original = runtime.resolve
        calls: list[int] = []
        release = asyncio.Event()

        async def held(*args: Any, **kwargs: Any) -> object:
            calls.append(1)
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(runtime, "resolve", held)
        monkeypatch.setattr(connection_module, "_RECHECK_SPACING_SECONDS", 0.0)  # only "one at a time" counts
        for _ in range(10):  # all while the first re-check is held
            assert (await ws.call("admin_only"))["error"]["code"] == "forbidden"
        assert len(calls) == 1
        release.set()
        async with asyncio.timeout(3):
            while runtime.hub.connections()[0]._rechecking is not None and not runtime.hub.connections()[0]._rechecking.done():  # pyright: ignore[reportPrivateUsage]
                await asyncio.sleep(0.01)
        await ws.call("admin_only")  # the first has ended: another
        assert len(calls) == 2


async def test_refused_calls_re_check_at_most_once_a_second(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    member = await _member(client)
    async with client.as_user(member).websocket() as ws:
        calls = await _slow_resolve(client, monkeypatch, 0.0)
        for _ in range(5):
            await ws.call("admin_only")
        await asyncio.sleep(0.05)
        assert 1 <= len(calls) <= 2  # 2 only if the five calls took over a second (a loaded machine)


async def test_a_revocation_during_a_re_check_is_not_missed(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        key = await client.api_keys.create(org=membership.organization_id, role="member")
        async with client.as_api_key(key).websocket() as ws:
            calls = await _slow_resolve(client, monkeypatch, 0.5)
            assert (await ws.call("admin_only"))["error"]["code"] == "forbidden"  # starts a re-check: still valid
            await asyncio.sleep(0.05)
            assert calls
            (await client.as_user(owner).call("revoke_api_key", {"id": key.model.id})).ok()
            assert await ws.closed(timeout=3) == CloseCode.REVOKED


async def test_a_re_check_past_the_tokens_expiry_closes_expired(client: TestClient) -> None:
    import time

    owner = await client.users.create(org="Acme")
    async with client.as_user(owner).websocket() as ws:
        runtime = _runtime(client)
        (connection,) = runtime.hub.connections()
        connection.expires_at = int(time.time()) - 1
        connection.headers = connection.headers.mutablecopy()
        connection.headers["authorization"] = "Bearer not-a-token"
        await connection.recheck()
        assert await ws.closed() == CloseCode.EXPIRED


def test_access_token_expiry_reads_only_a_whole_number() -> None:
    import jwt

    from bast.auth.tokens import access_token_expiry

    assert access_token_expiry("garbage") is None
    assert access_token_expiry(jwt.encode({"exp": True}, "k", algorithm="HS256")) is None  # pyright: ignore[reportUnknownMemberType]
    assert access_token_expiry(jwt.encode({"exp": 1700000000}, "k", algorithm="HS256")) == 1700000000  # pyright: ignore[reportUnknownMemberType]


def _database_down() -> Exception:
    from sqlalchemy.exc import OperationalError

    return OperationalError("SELECT 1", {}, ConnectionRefusedError("database down"))


@pytest.mark.parametrize(
    "failure",
    [_database_down, lambda: TimeoutError("pool timeout"), lambda: RuntimeError("unexpected")],
    ids=["database-error", "timeout", "unexpected-error"],
)
async def test_a_demoted_member_whose_re_check_failed_gets_no_owner_only_event(
    shop: ShopFactory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Any
) -> None:
    from bast import policies

    async with shop(realtime_recheck_interval=3600) as client:
        owner = await client.users.create(org="Acme")
        membership = await _membership(owner)
        async with client.as_user(owner).websocket() as ws:
            assert (await ws.subscribe("alerts"))["type"] == "subscribed"  # `alerts.read`: the owner role
            assert (await ws.subscribe("lobby"))["type"] == "subscribed"  # checked after `alerts`: still allowed
            (connection,) = _runtime(client).hub.connections()
            original = policies.check
            failures = [failure()]

            async def once(*args: Any, **kwargs: Any) -> None:
                if failures:
                    raise failures.pop()
                await original(*args, **kwargs)

            monkeypatch.setattr(policies, "check", once)
            async with context(actor=system("t"), org=None, label="t"):
                membership.role = "member"
                await membership.save()
            await connection.recheck()  # roles changed; the `alerts` check fails once
            monkeypatch.setattr(policies, "check", original)
            assert not failures and "owner" not in connection.caller.actor.roles
            assert await ws.receive_json(timeout=3) == {"type": "unsubscribed", "id": None, "channel": "alerts"}
            assert set(connection.subscriptions) == {"lobby"}  # the failed one dropped, the other kept
            assert "Re-checking a realtime subscription failed; it is dropped" in caplog.text
            await connection.recheck()  # roles unchanged since: no later re-check would have caught it
            assert (await ws.call("announce", {"text": "owner-only secret"}))["type"] == "result"
            await ws.no_message(wait=0.5)  # no `message` carrying the alert, before or after
