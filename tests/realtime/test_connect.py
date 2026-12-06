"""The realtime door's connection: origin, authentication in the first message, timeouts and limits, each
ending with its documented close code."""

import asyncio

import pytest

from bast.realtime import PATH, CloseCode
from bast.testing import TestClient
from bast.testing.websocket import WebSocketClosed, WebSocketRejected
from tests.realtime.conftest import ShopFactory


async def test_the_door_is_served_at_realtime(client: TestClient) -> None:
    assert any(getattr(route, "path", None) == PATH for route in client.app.routes)


async def test_a_user_is_ready_in_their_organization(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    async with client.as_user(user).websocket(authenticate=False) as ws:
        org = (await client.as_user(user).call("who_am_i")).ok()["organization_id"]
        ready = await ws.auth(token=await client.as_user(user).websocket_token(), organization=org)
    assert ready == {"type": "ready", "actor": {"type": "user", "id": str(user.id)}, "organization": org}


async def test_the_view_authenticates_itself(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    async with client.as_user(user).websocket() as ws:
        assert ws.ready["actor"] == {"type": "user", "id": str(user.id)}
        assert ws.ready["organization"] is not None


async def test_an_api_key_is_ready_in_its_organization(client: TestClient) -> None:
    org = await client.orgs.create("Keys")
    key = await client.api_keys.create(org=org, role="admin")
    async with client.as_api_key(key).websocket() as ws:
        assert ws.ready == {"type": "ready", "actor": {"type": "api_key", "id": str(key.model.id)}, "organization": org.id}


async def test_no_credential_is_anonymous(client: TestClient) -> None:
    async with client.anonymous().websocket() as ws:
        assert ws.ready == {"type": "ready", "actor": {"type": "anonymous", "id": None}, "organization": None}


async def test_credentials_on_the_handshake_are_ignored(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    token = await client.as_user(user).websocket_token()
    async with client.websocket(headers={"Authorization": f"Bearer {token}"}) as ws:
        assert ws.ready["actor"]["type"] == "anonymous"


async def test_a_bad_token_is_refused_and_closed_4401(client: TestClient) -> None:
    async with client.websocket(authenticate=False) as ws:
        await ws.send_json({"type": "auth", "token": "not-a-token"})
        answer = await ws.receive_json()
        assert answer["type"] == "error" and answer["error"]["code"] == "unauthenticated"
        assert await ws.closed() == CloseCode.UNAUTHENTICATED == 4401


async def test_a_user_outside_the_organization_is_closed_4403(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    other = await client.orgs.create("Other")
    async with client.websocket(authenticate=False) as ws:
        await ws.send_json({"type": "auth", "token": await client.as_user(user).websocket_token(), "organization": other.id})
        assert (await ws.receive_json())["error"]["code"] == "forbidden"
        assert await ws.closed() == CloseCode.FORBIDDEN == 4403


async def test_no_auth_in_time_is_closed_4408(shop: ShopFactory) -> None:
    async with shop(realtime_auth_timeout=0.05) as client, client.websocket(authenticate=False) as ws:
        assert await ws.closed() == CloseCode.TIMEOUT == 4408


async def test_a_first_message_that_is_not_auth_is_closed_4400(client: TestClient) -> None:
    async with client.websocket(authenticate=False) as ws:
        await ws.send_json({"type": "ping"})
        assert (await ws.receive_json())["error"]["code"] == "bad_request"
        assert await ws.closed() == CloseCode.BAD_MESSAGE == 4400


async def test_a_second_auth_is_closed_4400(client: TestClient) -> None:
    async with client.websocket() as ws:
        await ws.send_json({"type": "auth"})
        assert await ws.closed() == 4400


async def test_a_binary_frame_is_closed_4400(client: TestClient) -> None:
    async with client.websocket() as ws:
        await ws.send_bytes(b'{"type": "ping"}')
        assert await ws.closed() == 4400


async def test_a_malformed_message_after_auth_is_answered_not_closed(client: TestClient) -> None:
    async with client.websocket() as ws:
        await ws.send_text("not json")
        answer = await ws.receive_json()
        assert answer == {"type": "error", "id": None, "error": {"code": "bad_request", "message": "The message is not valid JSON", "details": None}}
        assert await ws.ping("p1") == {"type": "pong", "id": "p1"}


async def test_a_message_over_the_limit_is_closed_1009(shop: ShopFactory) -> None:
    async with shop(realtime_max_message_bytes=100) as client, client.websocket() as ws:
        await ws.send_json({"type": "ping", "id": "x" * 60, "pad": "y" * 60})
        assert await ws.closed() == CloseCode.TOO_BIG == 1009


async def test_an_oversized_auth_message_is_closed_1009(shop: ShopFactory) -> None:
    async with shop(realtime_max_message_bytes=100) as client, client.websocket(authenticate=False) as ws:
        await ws.send_json({"type": "auth", "token": "t" * 200})
        assert await ws.closed() == 1009


async def test_an_idle_connection_is_closed_4408_and_pings_keep_it_open(shop: ShopFactory) -> None:
    async with shop(realtime_idle_timeout=0.2) as client, client.websocket() as ws:
        for _ in range(3):
            await asyncio.sleep(0.1)
            assert (await ws.ping())["type"] == "pong"
        assert await ws.closed(timeout=2) == 4408


async def test_connections_per_user_are_limited_4429(shop: ShopFactory) -> None:
    async with shop(realtime_max_connections_per_user=1) as client:
        user = await client.users.create(org="Acme")
        view = client.as_user(user)
        async with view.websocket() as first:
            async with view.websocket(authenticate=False) as second:
                await second.send_json({"type": "auth", "token": await view.websocket_token(), "organization": first.ready["organization"]})
                assert (await second.receive_json())["error"]["code"] == "too_many_connections"
                assert await second.closed() == CloseCode.TOO_MANY_CONNECTIONS == 4429
            assert (await first.ping())["type"] == "pong"
        async with view.websocket() as third:
            assert third.ready["actor"]["id"] == str(user.id)


async def test_anonymous_connections_count_per_address(shop: ShopFactory) -> None:
    async with shop(realtime_max_connections_per_user=1) as client:
        async with client.websocket() as first, client.websocket(authenticate=False, client_address=("10.0.0.2", 1)) as other:
            await other.send_json({"type": "auth"})
            assert (await other.receive_json())["type"] == "ready"
            async with client.websocket(authenticate=False) as second:
                await second.send_json({"type": "auth"})
                await second.receive_json()
                assert await second.closed() == 4429
            assert (await first.ping())["type"] == "pong"


async def test_a_foreign_origin_is_refused_at_the_handshake(client: TestClient) -> None:
    with pytest.raises(WebSocketRejected) as rejected:
        async with client.websocket(headers={"Origin": "https://evil.example"}):
            pass
    assert rejected.value.status == 403


async def test_the_apps_own_origin_and_no_origin_are_accepted(client: TestClient) -> None:
    async with client.websocket(headers={"Origin": "http://127.0.0.1:8000"}) as ws:
        assert ws.ready["type"] == "ready"


async def test_an_origin_cors_allows_is_accepted(shop: ShopFactory) -> None:
    async with shop(cors_allowed_origins=["https://app.example"]) as client:
        async with client.websocket(headers={"Origin": "https://app.example"}) as ws:
            assert ws.ready["type"] == "ready"
        with pytest.raises(WebSocketRejected):
            async with client.websocket(headers={"Origin": "https://evil.example"}):
                pass


async def test_a_closed_socket_raises_on_receive(client: TestClient) -> None:
    async with client.websocket() as ws:
        await ws.send_bytes(b"x")
        await ws.closed()
        with pytest.raises(WebSocketClosed):
            await ws.receive_json()
