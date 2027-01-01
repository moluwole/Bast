"""The realtime door's connection: origin, authentication in the first message, timeouts and limits, each
ending with its documented close code."""

import asyncio

import pytest

from bast.json_depth import too_deep_message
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


TOO_DEEP = too_deep_message(64)


@pytest.mark.parametrize("depth", [65, 300, 1025, 30_000])
async def test_a_message_nested_past_the_cap_is_answered_not_closed(client: TestClient, depth: int) -> None:
    # REQUEST_MAX_JSON_DEPTH (64): refused before it is decoded, like a message that is not JSON.
    async with client.websocket() as ws:
        await ws.send_text('{"type": "call", "id": "c1", "action": "place_order", "input": {"item": ' + "[" * depth + "]" * depth + "}}")
        answer = await ws.receive_json()
        assert answer == {"type": "error", "id": None, "error": {"code": "bad_request", "message": TOO_DEEP, "details": None}}
        assert await ws.ping("p1") == {"type": "pong", "id": "p1"}


async def test_a_message_at_the_cap_is_served(client: TestClient) -> None:
    async with client.websocket() as ws:
        answer = await ws.call("place_order", {"item": _nested(61)})
        assert answer["error"]["code"] == "validation_error"  # parsed and run: `item` is a string


async def test_an_auth_message_nested_past_the_cap_is_closed_4400(client: TestClient) -> None:
    async with client.websocket(authenticate=False) as ws:
        await ws.send_text('{"type": "auth", "token": ' + "[" * 100 + "]" * 100 + "}")
        assert await ws.closed() == CloseCode.BAD_MESSAGE == 4400


def _nested(depth: int) -> list[object]:
    value: list[object] = []
    for _ in range(depth - 1):
        value = [value]
    return value


async def test_a_message_over_the_limit_is_closed_1009(shop: ShopFactory) -> None:
    async with shop(realtime_max_message_bytes=100) as client, client.websocket() as ws:
        await ws.send_json({"type": "ping", "id": "x" * 60, "pad": "y" * 60})
        assert await ws.closed() == CloseCode.TOO_BIG == 1009


async def test_an_oversized_auth_message_is_closed_1009(shop: ShopFactory) -> None:
    async with shop(realtime_max_message_bytes=100) as client, client.websocket(authenticate=False) as ws:
        await ws.send_json({"type": "auth", "token": "t" * 200})
        assert await ws.closed() == 1009


async def test_an_idle_connection_is_closed_4408_and_pings_keep_it_open(shop: ShopFactory) -> None:
    async with shop(realtime_idle_timeout=1.0) as client, client.websocket() as ws:
        for _ in range(3):  # 1.5 s in all, past the timeout: only the pings kept it open
            await asyncio.sleep(0.5)
            assert (await ws.ping())["type"] == "pong"
        assert await ws.closed(timeout=5) == 4408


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


@pytest.mark.parametrize("header", ["X-API-Key", "X-Organization"])
async def test_other_credential_headers_on_the_handshake_are_ignored(client: TestClient, header: str) -> None:
    org = await client.orgs.create("Keys")
    key = await client.api_keys.create(org=org, role="admin")
    value = key.secret if header == "X-API-Key" else str(org.id)
    async with client.websocket(headers={header: value}) as ws:
        assert ws.ready == {"type": "ready", "actor": {"type": "anonymous", "id": None}, "organization": None}


async def test_origin_null_is_refused(client: TestClient) -> None:
    with pytest.raises(WebSocketRejected):
        async with client.websocket(headers={"Origin": "null"}):
            pass


async def test_a_wildcard_cors_setting_does_not_open_the_door_to_every_origin(shop: ShopFactory) -> None:
    async with shop(cors_allowed_origins=["*"]) as client:
        with pytest.raises(WebSocketRejected):
            async with client.websocket(headers={"Origin": "https://evil.example"}):
                pass


async def test_a_client_leaving_releases_its_place(shop: ShopFactory) -> None:
    async with shop(realtime_max_connections_per_user=1) as client:
        user = await client.users.create(org="Acme")
        view = client.as_user(user)
        async with view.websocket() as ws:
            await ws.send_json({"type": "ping"})  # an answer still queued when the client goes
        for _ in range(3):
            async with view.websocket() as again:
                assert (await again.ping())["type"] == "pong"


async def test_shutdown_closes_every_connection_1001(shop: ShopFactory) -> None:
    from bast.realtime.runtime import Realtime

    async with shop() as client:
        async with client.websocket() as ready, client.websocket(authenticate=False) as waiting:
            runtimes = [r for r in client.app._hooks.lifespans if isinstance(getattr(r, "__self__", None), Realtime)]  # pyright: ignore[reportPrivateUsage]
            runtime: Realtime = runtimes[0].__self__  # pyright: ignore[reportFunctionMemberAccess, reportAttributeAccessIssue]
            await runtime.shut_down()
            assert await ready.closed() == CloseCode.GOING_AWAY
            assert await waiting.closed() == CloseCode.GOING_AWAY


async def test_an_unexpected_error_while_authenticating_closes_1011(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.realtime.runtime import Realtime

    async def fail(self: Realtime, headers: object, **kwargs: object) -> None:
        raise RuntimeError("secret")

    monkeypatch.setattr(Realtime, "resolve", fail)
    async with client.websocket(authenticate=False) as ws:
        await ws.send_json({"type": "auth"})
        assert (await ws.receive_json())["error"] == {"code": "internal_error", "message": "Internal server error", "details": None}
        assert await ws.closed() == 1011


async def test_an_unexpected_error_handling_a_message_closes_1011(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.realtime import connection

    def broken(text: str | bytes) -> object:
        raise RuntimeError("secret")

    async with client.websocket() as ws:
        monkeypatch.setattr(connection, "parse", broken)
        await ws.send_json({"type": "ping"})
        assert await ws.closed() == 1011


async def test_a_client_too_slow_to_read_is_closed_1013(shop: ShopFactory) -> None:
    async with shop(realtime_send_queue=2) as client, client.websocket() as ws:
        # The test client never blocks a send, so stand a stalled socket in: the writer never finishes one.
        from bast.realtime.connection import Connection

        connection = next(iter(_connections(client)))
        stall = asyncio.Event()

        async def stalled(text: str) -> None:
            await stall.wait()

        connection._ws.send_text = stalled  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
        for _ in range(4):
            connection.send(b'{"type":"pong","id":null}')
        assert connection.closing
        assert isinstance(connection, Connection)
        assert await ws.closed(timeout=5) == CloseCode.SLOW_CLIENT


def _connections(client: TestClient) -> list[object]:
    from bast.realtime.runtime import Realtime

    for lifespan in client.app._hooks.lifespans:  # pyright: ignore[reportPrivateUsage]
        owner = getattr(lifespan, "__self__", None)
        if isinstance(owner, Realtime):
            return list(owner.live)
    return []


def test_hub_counts_and_forgets() -> None:
    from bast.realtime.hub import Hub

    hub = Hub(1)
    class Held:
        subscriptions: set[str] = set()

    first, second = Held(), Held()
    assert hub.admit(("user", "1"), first)  # pyright: ignore[reportArgumentType]
    assert not hub.admit(("user", "1"), second)  # pyright: ignore[reportArgumentType]
    hub.remove(("user", "2"), first)  # pyright: ignore[reportArgumentType]  # an unknown key: nothing happens
    hub.remove(("user", "1"), first)  # pyright: ignore[reportArgumentType]
    assert hub.connections() == []
    assert hub.admit(("user", "1"), second)  # pyright: ignore[reportArgumentType]


async def test_a_connection_opened_during_shutdown_is_closed_1001(shop: ShopFactory) -> None:
    async with shop() as client:
        runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
        assert runtime is not None
        await runtime.shut_down()
        async with client.websocket(authenticate=False) as ws:  # accepted, then closed: a code the client sees
            assert await ws.closed() == CloseCode.GOING_AWAY


async def test_sockets_not_yet_authenticated_are_capped_per_address(shop: ShopFactory) -> None:
    async with shop(realtime_max_pending_per_address=2) as client:
        async with client.websocket(authenticate=False), client.websocket(authenticate=False) as second:
            with pytest.raises(WebSocketRejected) as rejected:
                async with client.websocket(authenticate=False):
                    pass
            assert rejected.value.status == 429
            async with client.websocket(client_address=("10.0.0.9", 1)) as elsewhere:  # another address
                assert elsewhere.ready["type"] == "ready"
            assert (await second.auth())["type"] == "ready"  # authenticated: no longer pending
            async with client.websocket() as third:
                assert third.ready["type"] == "ready"


async def test_sockets_not_yet_authenticated_are_capped_per_process(shop: ShopFactory) -> None:
    async with shop(realtime_max_pending=1) as client:
        async with client.websocket(authenticate=False):
            with pytest.raises(WebSocketRejected) as rejected:
                async with client.websocket(authenticate=False, client_address=("10.0.0.9", 1)):
                    pass
            assert rejected.value.status == 429


async def test_anonymous_connections_count_per_ipv6_64(shop: ShopFactory) -> None:
    async with shop(realtime_max_connections_per_user=1) as client:
        async with client.websocket(client_address=("2001:db8::1", 1)):
            async with client.websocket(authenticate=False, client_address=("2001:db8::2", 1)) as same_64:
                await same_64.send_json({"type": "auth"})
                await same_64.receive_json()
                assert await same_64.closed() == CloseCode.TOO_MANY_CONNECTIONS


async def test_named_origins_are_accepted_beside_a_wildcard(shop: ShopFactory) -> None:
    async with shop(cors_allowed_origins=["*", "https://app.example"]) as client:
        async with client.websocket(headers={"Origin": "https://app.example"}) as ws:
            assert ws.ready["type"] == "ready"
        with pytest.raises(WebSocketRejected):
            async with client.websocket(headers={"Origin": "https://evil.example"}):
                pass
