"""GraphQL subscriptions over `graphql-transport-ws` at /graphql: the handshake, `connection_init` and its
credential, the messages and their close codes, per-subscription limits, and what a subscription holds in the
Hub while it runs."""

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast.graphql import PATH
from bast.hooks import get_hooks
from bast.realtime import CloseCode
from bast.realtime.graphql_ws import parse_init
from bast.realtime.protocol import Auth, ProtocolError
from bast.testing import TestClient
from bast.testing.websocket import TestWebSocket, WebSocketClosed, WebSocketRejected, connect
from tests.subscriptions.conftest import FEATURES, AppFactory
from tests.testing.conftest import built_app

SUBPROTOCOL = "graphql-transport-ws"
CREATED = "subscription { noteCreated { id text } }"


@pytest.fixture
async def client(served: AppFactory) -> AsyncIterator[TestClient]:
    async with served() as running:
        yield running


@asynccontextmanager
async def socket(
    client: TestClient, *, path: str = PATH, subprotocols: Sequence[str] = (SUBPROTOCOL,)
) -> AsyncIterator[TestWebSocket]:
    async with connect(client.app, path, subprotocols=subprotocols) as ws:
        yield ws


async def init(ws: TestWebSocket, payload: Any = None) -> dict[str, Any]:
    """Send `connection_init` (with `payload` unless None); the server's answer."""
    await ws.send_json({"type": "connection_init"} if payload is None else {"type": "connection_init", "payload": payload})
    return await ws.receive_json()


@asynccontextmanager
async def acked(client: TestClient) -> AsyncIterator[TestWebSocket]:
    """A socket acked as an owner of a new organization."""
    org = await client.orgs.create("Acme")
    user = await client.users.create(org=org, role="owner")
    token = await client.as_user(user, org).websocket_token()
    async with socket(client) as ws:
        assert (await init(ws, {"token": token, "organization": org.id}))["type"] == "connection_ack"
        yield ws


async def subscribe(ws: TestWebSocket, id: str, query: str = CREATED, variables: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"query": query}
    if variables is not None:
        payload["variables"] = variables
    await ws.send_json({"id": id, "type": "subscribe", "payload": payload})


async def pong(ws: TestWebSocket) -> None:
    """A ping answered: everything the server sent before it has been sent."""
    await ws.send_json({"type": "ping"})
    assert await ws.receive_json() == {"type": "pong"}


def hub_holders(key: str) -> set[Any]:
    runtime = get_hooks().realtime
    assert runtime is not None
    return runtime.hub.subscribers(key)


async def until(predicate: Any, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "timed out"
        await asyncio.sleep(0.01)


# --- the handshake --------------------------------------------------------------------------------


async def test_no_subprotocol_is_refused_4406(client: TestClient) -> None:
    for offered in ((), ("graphql-ws",)):
        async with socket(client, subprotocols=offered) as ws:  # accepted first, so a real client sees the code
            assert ws.subprotocol is None
            with pytest.raises(WebSocketClosed) as closed:
                await ws.receive_json()
        assert closed.value.code == CloseCode.SUBPROTOCOL == 4406
        assert closed.value.reason == "Subprotocol not acceptable"
    runtime = get_hooks().realtime
    assert runtime is not None and not runtime.live and runtime._pending_total == 0  # pyright: ignore[reportPrivateUsage]


async def test_a_foreign_origin_is_refused_before_the_subprotocol(client: TestClient) -> None:
    with pytest.raises(WebSocketRejected) as refused:
        async with connect(client.app, PATH, headers={"Origin": "https://evil.example"}):
            pass
    assert refused.value.status == 403


def websocket_paths(client: TestClient) -> list[str]:
    from starlette.routing import WebSocketRoute

    return [route.path for route in client.app.routes if isinstance(route, WebSocketRoute)]


async def test_the_route_is_served_with_a_subscription_type(client: TestClient) -> None:
    assert PATH in websocket_paths(client)


async def test_no_route_without_realtime(served: AppFactory) -> None:
    async with served(features=("database", "auth", "organizations", "audit")) as client:
        assert PATH not in websocket_paths(client)


async def test_no_route_without_a_subscription(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory"})
    async with built_app("tests.apps.realtimeshop", FEATURES, tmp_path, configured) as app, TestClient(app) as client:
        assert client.app.graphql_schema.subscription is None
        assert websocket_paths(client) == ["/realtime"]
        with pytest.raises(WebSocketRejected):
            async with socket(client):
                pass


async def test_http_graphql_is_unchanged(client: TestClient) -> None:
    assert (await client.graphql("{ __typename }"))["data"] == {"__typename": "Query"}


@pytest.mark.parametrize(
    "accept",
    [None, "application/json", 'multipart/mixed;subscriptionSpec="1.0", application/json', "text/event-stream"],
)
async def test_a_subscription_over_http_is_refused(client: TestClient, accept: str | None) -> None:
    headers = {} if accept is None else {"Accept": accept}
    for document in ("subscription { alertRaised }", "subscription Named { noteCreated { id } }"):
        response = await client.anonymous().rest.post(PATH, json={"query": document}, headers=headers)
        assert response.headers["content-type"].startswith("application/json"), response.text
        body = response.json()
        assert body.get("data") is None, body
        assert body["errors"] == [
            {"message": "Subscriptions are served over WebSocket at /graphql.", "extensions": {"code": "bad_request"}}
        ]
    # A query naming a subscription field nowhere, or a mutation, is unaffected.
    assert (await client.graphql("query { __typename }"))["data"] == {"__typename": "Query"}


# --- connection_init ------------------------------------------------------------------------------


async def test_connection_init_with_token_is_acked(client: TestClient) -> None:
    org = await client.orgs.create("Acme")
    user = await client.users.create(org=org, role="owner")
    token = await client.as_user(user, org).websocket_token()
    async with socket(client) as ws:
        assert ws.subprotocol == SUBPROTOCOL
        ack = await init(ws, {"token": token, "organization": org.id})
    assert ack == {
        "type": "connection_ack",
        "payload": {"actor": {"type": "user", "id": str(user.id)}, "organization": org.id},
    }


async def test_connection_init_with_graphiql_headers_is_acked(client: TestClient) -> None:
    org = await client.orgs.create("Acme")
    user = await client.users.create(org=org, role="owner")
    token = await client.as_user(user, org).websocket_token()
    header = client.app.settings.organization_header
    async with socket(client) as ws:
        ack = await init(ws, {"Authorization": f"Bearer {token}", header: str(org.id), "X-Unknown": "ignored"})
    assert ack["payload"] == {"actor": {"type": "user", "id": str(user.id)}, "organization": org.id}
    async with socket(client) as ws:
        ack = await init(ws, {"authorization": f"Bearer {token}", header.upper(): str(org.id)})
    assert ack["payload"]["organization"] == org.id


async def test_an_api_key_is_acked(client: TestClient) -> None:
    org = await client.orgs.create("Keys")
    key = await client.api_keys.create(org=org, role="admin")
    for payload in ({"api_key": key.secret}, {"X-API-Key": key.secret}):
        async with socket(client) as ws:
            ack = await init(ws, payload)
        assert ack["payload"] == {"actor": {"type": "api_key", "id": str(key.model.id)}, "organization": org.id}


async def test_no_payload_is_anonymous(client: TestClient) -> None:
    for payload in (None, {}):
        async with socket(client) as ws:
            ack = await init(ws, payload)
        assert ack == {"type": "connection_ack", "payload": {"actor": {"type": "anonymous", "id": None}, "organization": None}}


async def test_a_token_in_the_url_is_ignored(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    token = await client.as_user(user).websocket_token()
    async with socket(client, path=f"{PATH}?token={token}") as ws:
        ack = await init(ws)
    assert ack["payload"]["actor"] == {"type": "anonymous", "id": None}


async def test_a_bad_token_closes_4401(client: TestClient) -> None:
    from bast.testing import assert_audited

    async with socket(client) as ws:
        await ws.send_json({"type": "connection_init", "payload": {"token": "not-a-token"}})
        with pytest.raises(WebSocketClosed) as closed:  # nothing before the close: no error frame before ack
            await ws.receive_json()
    assert closed.value.code == CloseCode.UNAUTHENTICATED == 4401
    await assert_audited(action="realtime.connect", outcome="denied", via="websocket", count=1)


async def test_a_foreign_organization_closes_4403(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    other = await client.orgs.create("Other")
    token = await client.as_user(user).websocket_token()
    async with socket(client) as ws:
        await ws.send_json({"type": "connection_init", "payload": {"token": token, "organization": other.id}})
        with pytest.raises(WebSocketClosed) as closed:
            await ws.receive_json()
    assert closed.value.code == CloseCode.FORBIDDEN == 4403


async def test_a_suspended_member_closes_4403_as_a_non_member_does(client: TestClient) -> None:
    from bast._context import context, system
    from bast.organizations import Membership

    user = await client.users.create(org="Acme")
    other = await client.orgs.create("Other")
    async with context(actor=system("t"), org=None, label="t"):
        membership = (await Membership.where(user_id=user.id).get())[0]
        membership.status = "suspended"
        await membership.save()
    token = await client.as_user(user).websocket_token()
    codes: list[int] = []
    for organization in (membership.organization_id, other.id):  # suspended in one, never a member of the other
        async with socket(client) as ws:
            await ws.send_json({"type": "connection_init", "payload": {"token": token, "organization": organization}})
            with pytest.raises(WebSocketClosed) as closed:
                await ws.receive_json()
            codes.append(closed.value.code)
    assert codes == [CloseCode.FORBIDDEN, CloseCode.FORBIDDEN]


@pytest.mark.parametrize(
    "payload",
    [
        {"token": "a", "Authorization": "Bearer a"},
        {"token": "a", "api_key": "b"},
        {"Authorization": "Bearer a", "X-API-Key": "b"},
        {"api_key": "a", "x-api-key": "a"},
        {"organization": 1, "X-Organization": "1"},
        {"Authorization": "Basic YTpi"},
        {"X-Organization": "acme"},
        {"organization": "1"},
        {"token": 5},
        "not an object",
    ],
)
async def test_a_bad_init_payload_closes_4400(client: TestClient, payload: Any) -> None:
    async with socket(client) as ws:
        await ws.send_json({"type": "connection_init", "payload": payload})
        assert await ws.closed() == CloseCode.BAD_MESSAGE == 4400


def test_parse_init_reads_both_spellings() -> None:
    assert parse_init(None, "X-Organization") == Auth(None, None, None)
    assert parse_init({"token": "t", "organization": 3}, "X-Organization") == Auth("t", None, 3)
    assert parse_init({"AUTHORIZATION": "bearer t", "x-organization": "3"}, "X-Organization") == Auth("t", None, 3)
    assert parse_init({"X-Api-Key": "k", "Other": 1}, "X-Organization") == Auth(None, "k", None)
    assert parse_init({"X-Tenant": "4"}, "X-Tenant") == Auth(None, None, 4)
    with pytest.raises(ProtocolError):
        parse_init({"X-Organization": "0"}, "X-Organization")


async def test_no_init_in_time_closes_4408(served: AppFactory) -> None:
    async with served(realtime_auth_timeout=0.05) as client, socket(client) as ws:
        assert await ws.closed() == CloseCode.TIMEOUT == 4408


async def test_a_ping_before_init_is_answered(client: TestClient) -> None:
    async with socket(client) as ws:
        await ws.send_json({"type": "ping"})
        assert await ws.receive_json() == {"type": "pong"}
        assert (await init(ws))["type"] == "connection_ack"


async def test_a_second_init_closes_4429(client: TestClient) -> None:
    async with socket(client) as ws:
        await init(ws)
        await ws.send_json({"type": "connection_init"})
        assert await ws.closed() == 4429


async def test_subscribe_before_ack_closes_4401(client: TestClient) -> None:
    async with socket(client) as ws:
        await subscribe(ws, "a")
        assert await ws.closed() == CloseCode.UNAUTHENTICATED == 4401


@pytest.mark.parametrize(
    "sent",
    [
        "not json",
        '["a list"]',
        '{"type": "next", "id": "a", "payload": {}}',
        '{"type": "subscribe", "id": "a"}',
        '{"type": "subscribe", "payload": {"query": "subscription { noteCreated { id } }"}}',
        '{"type": "subscribe", "id": "a", "payload": {"query": 5}}',
        '{"type": "subscribe", "id": "a", "payload": {"query": "x", "variables": []}}',
        '{"type": "complete"}',
    ],
)
async def test_a_bad_message_after_ack_closes_4400(client: TestClient, sent: str) -> None:
    async with socket(client) as ws:
        await init(ws)
        await ws.send_text(sent)
        assert await ws.closed() == 4400


@pytest.mark.parametrize("depth", [65, 300, 1025, 30_000])
async def test_a_message_nested_past_the_cap_closes_4400(client: TestClient, depth: int) -> None:
    # REQUEST_MAX_JSON_DEPTH (64), before the message is decoded: its variables never reach coercion.
    async with socket(client) as ws:
        await init(ws)
        deep = "[" * depth + "]" * depth
        await ws.send_text('{"type": "subscribe", "id": "a", "payload": {"query": "' + CREATED + '", "variables": {"v": ' + deep + "}}}")
        assert await ws.closed() == 4400


async def test_a_connection_init_nested_past_the_cap_closes_4400(client: TestClient) -> None:
    async with socket(client) as ws:
        await ws.send_text('{"type": "connection_init", "payload": {"token": ' + "[" * 100 + "]" * 100 + "}}")
        assert await ws.closed() == 4400


async def test_a_message_at_the_cap_is_served(client: TestClient) -> None:
    async with socket(client) as ws:
        await init(ws)
        deep = "[" * 60 + "]" * 60  # {"payload": {"variables": {"v": …}}}: three levels above it, 63 in all
        await ws.send_text('{"type": "subscribe", "id": "a", "payload": {"query": "' + CREATED + '", "variables": {"v": ' + deep + "}}}")
        await pong(ws)


async def test_a_binary_frame_closes_4400(client: TestClient) -> None:
    async with socket(client) as ws:
        await init(ws)
        await ws.send_bytes(b'{"type": "ping"}')
        assert await ws.closed() == 4400


# --- subscriptions --------------------------------------------------------------------------------


async def test_a_subscription_holds_its_hub_key_until_complete(client: TestClient) -> None:
    async with acked(client) as ws:
        await subscribe(ws, "a")
        await until(lambda: len(hub_holders("gql/model/notes/created")) == 1)
        (connection,) = hub_holders("gql/model/notes/created")
        assert connection.subscriptions == set()  # never a realtime push
        await ws.send_json({"id": "a", "type": "complete"})
        await until(lambda: not hub_holders("gql/model/notes/created"))
        await pong(ws)  # no `complete` back for a client's own complete


async def test_model_and_event_subscriptions_hold_their_keys(client: TestClient) -> None:
    async with acked(client) as ws:
        await subscribe(ws, "a", "subscription { noteUpdated { id } }")
        await subscribe(ws, "b", "subscription { alertRaised }")
        await until(lambda: bool(hub_holders("gql/model/notes/updated")) and bool(hub_holders("gql/event/alert.raised")))


async def test_an_id_scoped_subscription_holds_its_record_key(client: TestClient) -> None:
    from bast._context import context, system
    from tests.apps.subscriptioncapture import Note  # the app's models exist only once it is built

    org = await client.orgs.create("Acme")
    user = await client.users.create(org=org, role="owner")
    async with context(actor=system("setup"), org=org.id, label="setup"):
        note = Note(text="a")
        await note.save()
    token = await client.as_user(user, org).websocket_token()
    async with socket(client) as ws:
        await init(ws, {"token": token, "organization": org.id})
        await subscribe(ws, "a", "subscription($id: Int) { noteUpdated(id: $id) { id } }", {"id": note.id})
        await until(lambda: bool(hub_holders(f"gql/model/notes/updated/{note.id}")))
        assert not hub_holders("gql/model/notes/updated")
        await ws.send_json({"id": "a", "type": "complete"})
        await until(lambda: not hub_holders(f"gql/model/notes/updated/{note.id}"))


async def test_complete_before_the_check_passes_holds_nothing(client: TestClient) -> None:
    async with acked(client) as ws:
        await subscribe(ws, "a")
        await ws.send_json({"id": "a", "type": "complete"})  # handled before the subscribe check can finish
        await pong(ws)
        await asyncio.sleep(0.05)
        assert not hub_holders("gql/model/notes/created")
        await subscribe(ws, "a")  # and the id is free
        await until(lambda: bool(hub_holders("gql/model/notes/created")))


async def test_closing_the_socket_releases_every_key(client: TestClient) -> None:
    async with acked(client) as ws:
        await subscribe(ws, "a")
        await subscribe(ws, "b", "subscription { alertRaised }")
        await until(lambda: bool(hub_holders("gql/model/notes/created")) and bool(hub_holders("gql/event/alert.raised")))
    assert not hub_holders("gql/model/notes/created")
    assert not hub_holders("gql/event/alert.raised")
    runtime = get_hooks().realtime
    assert runtime is not None and not runtime.live


async def test_a_duplicate_id_closes_4409(client: TestClient) -> None:
    async with acked(client) as ws:
        await subscribe(ws, "a")
        await subscribe(ws, "a")
        assert await ws.closed() == CloseCode.DUPLICATE_ID == 4409


async def test_an_id_may_be_reused_after_complete(client: TestClient) -> None:
    async with acked(client) as ws:
        await subscribe(ws, "a")
        await until(lambda: bool(hub_holders("gql/model/notes/created")))
        await ws.send_json({"id": "a", "type": "complete"})
        await subscribe(ws, "a", "subscription { alertRaised }")
        await until(lambda: bool(hub_holders("gql/event/alert.raised")))
        assert not hub_holders("gql/model/notes/created")
        await pong(ws)


async def test_complete_for_an_unknown_id_is_ignored(client: TestClient) -> None:
    async with acked(client) as ws:
        await ws.send_json({"id": "nope", "type": "complete"})
        await pong(ws)


async def test_an_invalid_document_answers_error_bad_request(client: TestClient) -> None:
    async with acked(client) as ws:
        await subscribe(ws, "a", "subscription { nope }")
        answer = await ws.receive_json()
        assert answer["type"] == "error" and answer["id"] == "a"
        assert [error["extensions"]["code"] for error in answer["payload"]] == ["bad_request"]
        await subscribe(ws, "a")  # the id is free again
        await until(lambda: bool(hub_holders("gql/model/notes/created")))


async def test_a_query_over_the_socket_is_refused(client: TestClient) -> None:
    async with acked(client) as ws:
        await subscribe(ws, "q", "{ __typename }")
        answer = await ws.receive_json()
        assert answer["type"] == "error" and answer["id"] == "q"
        assert answer["payload"][0]["extensions"]["code"] == "bad_request"


async def test_a_refused_subscription_answers_next_then_complete(client: TestClient) -> None:
    async with acked(client) as ws:
        await subscribe(ws, "s", "subscription { secretLeaked }")
        answer = await ws.receive_json()
        assert answer["type"] == "next" and answer["id"] == "s"
        assert answer["payload"]["data"] is None
        assert [error["extensions"]["code"] for error in answer["payload"]["errors"]] == ["forbidden"]
        assert await ws.receive_json() == {"id": "s", "type": "complete"}
        assert not hub_holders("gql/event/secret.leaked")


async def test_too_many_subscriptions_answer_bad_request(served: AppFactory) -> None:
    async with served(graphql_max_subscriptions=1) as client, acked(client) as ws:
        await subscribe(ws, "a")
        await subscribe(ws, "b")
        answer = await ws.receive_json()
        assert answer["type"] == "error" and answer["id"] == "b"
        assert answer["payload"][0]["extensions"] == {"code": "bad_request"}
        assert "1" in answer["payload"][0]["message"]


def padded(size: int, query: str = CREATED) -> str:
    """`query` padded with trailing spaces to exactly `size` UTF-8 bytes."""
    assert len(query.encode()) <= size
    return query + " " * (size - len(query.encode()))


def count_subscribe_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every document handed to the schema's `subscribe` (which parses and validates it), from now on."""
    runtime = get_hooks().realtime
    assert runtime is not None and runtime.graphql_schema is not None
    schema = runtime.graphql_schema
    seen: list[str] = []
    original = schema.subscribe

    async def spy(query: str, *args: Any, **kwargs: Any) -> Any:
        seen.append(query)
        return await original(query, *args, **kwargs)

    monkeypatch.setattr(schema, "subscribe", spy)
    return seen


async def test_a_document_at_the_size_cap_is_served(served: AppFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    async with served(graphql_max_subscription_document_bytes=200) as client, acked(client) as ws:
        seen = count_subscribe_calls(monkeypatch)
        await subscribe(ws, "a", padded(200))
        await until(lambda: bool(hub_holders("gql/model/notes/created")))
        assert len(seen) == 1


async def test_a_document_over_the_size_cap_answers_bad_request_unvalidated(
    served: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with served(graphql_max_subscription_document_bytes=200) as client, acked(client) as ws:
        seen = count_subscribe_calls(monkeypatch)
        await subscribe(ws, "a", padded(201))
        answer = await ws.receive_json()
        assert answer["type"] == "error" and answer["id"] == "a"
        assert answer["payload"][0]["extensions"] == {"code": "bad_request"}
        assert "200" in answer["payload"][0]["message"]
        await pong(ws)
        assert seen == []  # never parsed nor validated
        assert not hub_holders("gql/model/notes/created")
        await subscribe(ws, "a")  # the connection and the id are kept
        await until(lambda: bool(hub_holders("gql/model/notes/created")))


async def test_the_size_cap_counts_utf8_bytes(served: AppFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    query = "subscription { noteCreated { id } } # " + "é" * 60  # 98 characters, 158 bytes
    async with served(graphql_max_subscription_document_bytes=120) as client, acked(client) as ws:
        seen = count_subscribe_calls(monkeypatch)
        await subscribe(ws, "a", query)
        answer = await ws.receive_json()
        assert answer["type"] == "error" and answer["payload"][0]["extensions"] == {"code": "bad_request"}
        assert seen == []


async def test_the_default_size_cap_is_8_kib(served: AppFactory) -> None:
    assert Settings.model_fields["graphql_max_subscription_document_bytes"].default == 8192
    async with served() as client, acked(client) as ws:
        await subscribe(ws, "a", padded(8192))
        await until(lambda: bool(hub_holders("gql/model/notes/created")))
        await subscribe(ws, "b", padded(8193))
        answer = await ws.receive_json()
        assert answer["type"] == "error" and answer["payload"][0]["extensions"] == {"code": "bad_request"}


async def test_subscribing_too_fast_answers_rate_limited(served: AppFactory) -> None:
    async with served(graphql_max_subscriptions=100) as client, acked(client) as ws:
        for n in range(30):
            await subscribe(ws, f"s{n}")
        answer = await ws.receive_json()
        assert answer["type"] == "error"
        assert answer["payload"][0]["extensions"] == {"code": "rate_limited"}


async def test_a_realtime_connection_cannot_hold_a_graphql_key(client: TestClient) -> None:
    async with client.anonymous().websocket() as ws:
        answer = await ws.subscribe("gql/model/notes/created")
    assert answer["type"] == "error"
    assert not hub_holders("gql/model/notes/created")


# --- ping / pong ----------------------------------------------------------------------------------


async def test_ping_pong_both_ways(served: AppFactory) -> None:
    async with served(realtime_idle_timeout=0.6) as client, socket(client) as ws:
        await init(ws)
        await pong(ws)
        assert await ws.receive_json(timeout=2) == {"type": "ping"}  # after half the idle timeout of silence
        await ws.send_json({"type": "pong"})  # counts as a message
        assert await ws.receive_json(timeout=2) == {"type": "ping"}  # once per silence
        assert await ws.closed(timeout=2) == CloseCode.TIMEOUT
