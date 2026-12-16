"""Actions run over the realtime door go through the same pipeline as over REST: the same caller steps,
organization, policy, transaction, audit (`via="websocket"`), rate limits and action middleware, and the
same answers, refusals included."""

from typing import Any

import pytest

from bast import ActionCall, Bast
from bast.audit import AuditEntry
from bast.testing import TestClient, assert_audited
from bast.testing.websocket import connect
from tests.realtime.conftest import FEATURES, SHOP, ShopFactory
from tests.testing.conftest import built_app


def _error(answer: dict[str, Any]) -> str:
    assert answer["type"] == "error", answer
    return answer["error"]["code"]


async def test_a_call_answers_what_rest_answers(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    view = client.as_user(user)
    rest = (await view.call("where_am_i")).ok()
    async with view.websocket() as ws:
        answer = await ws.call("where_am_i")
    assert answer == {"type": "result", "id": "c1", "data": rest}


async def test_a_mutating_call_commits_and_answers_the_record(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    async with client.as_user(user).websocket() as ws:
        answer = await ws.call("place_order", {"item": "tea"})
    assert answer["data"]["item"] == "tea"
    got = await client.as_user(user).call("get_order", {"order_id": answer["data"]["id"]})
    assert got.ok()["item"] == "tea"


@pytest.mark.parametrize(
    ("who", "action", "inputs", "code"),
    [
        ("member", "admin_only", {}, "forbidden"),
        ("anonymous", "place_order", {"item": "x"}, "forbidden"),
        ("anonymous", "where_am_i", {}, "forbidden"),
        ("member", "place_order", {}, "validation_error"),
        ("member", "place_order", {"item": 5}, "validation_error"),
        ("member", "place_order", {"item": "x", "extra": 1}, "validation_error"),
        ("member", "get_order", {"order_id": 999999}, "not_found"),
    ],
)
async def test_a_call_refused_over_rest_is_refused_over_websocket(
    client: TestClient, who: str, action: str, inputs: dict[str, Any], code: str
) -> None:
    owner = await client.users.create(org="Acme")
    orgs = await client.as_user(owner).call("where_am_i")
    org = orgs.ok()["organization_id"]
    member = await client.users.create(org=await _org(client, org), role="member")
    view = client.anonymous() if who == "anonymous" else client.as_user(member)
    over_rest = await view.call(action, inputs)
    assert over_rest.failed_with(code)
    async with view.websocket() as ws:
        answer = await ws.call(action, inputs)
    assert _error(answer) == code
    assert answer["error"]["message"] == over_rest.message
    assert answer["error"]["details"] == over_rest.details


async def _org(client: TestClient, org_id: int) -> Any:
    from bast.organizations.models import Organization
    from bast._context import context, system

    async with context(actor=system("t"), org=None, label="t"):
        return await Organization.find(org_id)


async def test_a_read_only_call_opens_a_read_only_request_session(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As REST and MCP do: a read-only action's request session starts read-only (one round trip less on PostgreSQL).
    from bast.hooks import get_hooks

    provider = get_hooks().session
    assert provider is not None
    original = provider.request
    asked: list[bool] = []

    def request(*, read_only: bool = False) -> Any:
        asked.append(read_only)
        return original(read_only=read_only)

    monkeypatch.setattr(provider, "request", request)
    user = await client.users.create(org="Acme")
    async with client.as_user(user).websocket() as ws:
        asked.clear()  # the connect's own caller lookup
        await ws.call("where_am_i")
        await ws.call("place_order", {"item": "tea"})
    assert asked == [True, False]


async def test_an_unknown_or_internal_action_is_not_found(client: TestClient) -> None:
    async with client.websocket() as ws:
        assert _error(await ws.call("no_such_action")) == "not_found"
        assert _error(await ws.call("hidden")) == "not_found"


async def test_an_unexpected_error_shows_nothing(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    async with client.as_user(user).websocket() as ws:
        answer = await ws.call("boom")
    assert answer["error"] == {"code": "internal_error", "message": "Internal server error", "details": None}


async def test_every_mutating_call_writes_one_audit_entry_via_websocket(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    async with client.as_user(user).websocket() as ws:
        answer = await ws.call("place_order", {"item": "tea"})
    await assert_audited(action="place_order", via="websocket", actor=user, record_id=answer["data"]["id"], count=1)


async def test_a_refused_call_is_audited_as_denied_via_websocket(client: TestClient) -> None:
    owner = await client.users.create(org="Acme")
    org = (await client.as_user(owner).call("where_am_i")).ok()["organization_id"]
    member = await client.users.create(org=await _org(client, org), role="member")
    async with client.as_user(member).websocket() as ws:
        await ws.call("admin_only")
    await assert_audited(action="admin_only", outcome="denied", via="websocket", actor=member, count=1)


async def test_reads_are_not_audited(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    async with client.as_user(user).websocket() as ws:
        await ws.call("where_am_i")
    from bast._context import context, system

    async with context(actor=system("t"), org=None, label="t"):
        assert await AuditEntry.where(action="where_am_i").get() == []


async def test_a_call_runs_in_the_connections_organization(client: TestClient) -> None:
    user = await client.users.create(org="First")
    second = await client.orgs.create("Second")
    from bast._context import context, system
    from bast.organizations.models import Membership

    async with context(actor=system("t"), org=None, label="t"):
        await Membership(user_id=user.id, organization_id=second.id, role="member").save()
    async with client.as_user(user, org=second).websocket() as ws:
        assert ws.ready["organization"] == second.id
        assert (await ws.call("where_am_i"))["data"]["organization_id"] == second.id
        placed = await ws.call("place_order", {"item": "tea"})
    from tests.apps.realtimeshop import Order

    async with context(actor=system("t"), org=second.id, label="t"):
        order = await Order.find(placed["data"]["id"])
    assert getattr(order, "organization_id") == second.id


async def test_a_public_action_runs_in_no_organization_as_over_rest(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    async with client.as_user(user).websocket() as ws:
        answer = await ws.call("who_am_i")
    assert answer["data"]["organization_id"] is None
    assert answer["data"]["id"] == str(user.id)


async def test_each_call_resolves_the_caller_again(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    from bast._context import context, system
    from bast.organizations.models import Membership

    async with client.as_user(user).websocket() as ws:
        assert (await ws.call("where_am_i"))["type"] == "result"
        async with context(actor=system("t"), org=None, label="t"):
            for membership in await Membership.where(user_id=user.id).get():
                await membership.delete()
        assert _error(await ws.call("where_am_i")) == "forbidden"


async def test_rate_limits_apply_over_websocket(shop: ShopFactory) -> None:
    async with shop(features=(*FEATURES, "rate_limits")) as client:
        user = await client.users.create(org="Acme")
        async with client.as_user(user).websocket() as ws:
            assert (await ws.call("limited"))["type"] == "result"
            refused = await ws.call("limited")
    assert _error(refused) == "rate_limited"
    assert isinstance(refused["error"]["details"]["retry_after"], int)


async def test_the_test_client_calls_through_the_websocket_door(client: TestClient) -> None:
    user = await client.users.create(org="Acme")
    view = client.as_user(user)
    assert (await view.call("where_am_i", via="websocket")).ok() == (await view.call("where_am_i")).ok()
    refused = await client.anonymous().call("place_order", {"item": "x"}, via="websocket")
    assert refused.failed_with("forbidden") and refused.via == "websocket"


async def test_action_and_request_middleware_see_websocket_calls(tmp_path: Any, settings: Any, fresh_process: None) -> None:
    calls: list[tuple[str, str]] = []
    scopes: list[tuple[str, str]] = []

    async def record_call(call: ActionCall, call_next: Any) -> Any:
        calls.append((call.action, call.via))
        return await call_next()

    class RecordScope:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            scopes.append((scope["type"], scope.get("path", "")))
            await self.app(scope, receive, send)

    configured = settings.model_copy(update={"realtime_broker": "memory"})
    import sys

    sys.modules.pop(SHOP, None)
    from bast.testing.database import create_tables, drop_tables, test_database_url

    configured = configured.model_copy(update={"database_url": test_database_url(tmp_path)})
    app = Bast(modules=[SHOP], features=FEATURES, settings=configured, middleware=[RecordScope], action_middleware=[record_call])
    await create_tables(app.database.engine)
    try:
        async with TestClient(app) as client:
            async with client.websocket() as ws:
                await ws.call("who_am_i")
    finally:
        await drop_tables(app.database.engine)
        await app.database.engine.dispose()
    assert ("who_am_i", "websocket") in calls
    assert ("websocket", "/realtime") in scopes
    assert built_app  # the shared helper is the usual way; this test needs middleware it does not take


async def test_websocket_door_needs_the_feature(shop: ShopFactory) -> None:
    async with shop(features=("database", "auth", "organizations", "audit")) as client:
        with pytest.raises(LookupError, match="realtime"):
            async with client.websocket():
                pass
        from bast.testing.websocket import WebSocketRejected

        with pytest.raises((WebSocketRejected, Exception)):
            async with connect(client.app, "/realtime"):
                pass


async def test_an_action_taking_uploads_is_refused(client: TestClient) -> None:
    import dataclasses

    runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
    assert runtime is not None
    spec = runtime.specs["who_am_i"]
    runtime.specs["who_am_i"] = dataclasses.replace(spec, upload_params={"file": object()})  # pyright: ignore[reportArgumentType]
    async with client.websocket() as ws:
        answer = await ws.call("who_am_i")
    assert answer["error"]["code"] == "unsupported_media_type"


async def test_a_credential_refused_at_auth_is_audited_as_the_connection(client: TestClient) -> None:
    async with client.websocket(authenticate=False) as ws:
        assert (await ws.auth(token="not-a-token"))["error"]["code"] == "unauthenticated"
    await assert_audited(action="realtime.connect", outcome="denied", via="websocket", count=1)
    async with client.websocket(authenticate=False) as ws:  # no credential: no attempt, nothing written
        assert (await ws.auth())["type"] == "ready"
    await assert_audited(action="realtime.connect", outcome="denied", via="websocket", count=1)


async def test_a_typed_result_answers_the_declared_shape(client: TestClient) -> None:
    """An action declared to return a TypedDict: the undeclared key is absent, and the record held in it
    leaves without its hidden field, as REST answers it."""
    rest = (await client.anonymous().call("show_crate")).ok()
    async with client.anonymous().websocket() as ws:
        answer = await ws.call("show_crate")
    assert answer["type"] == "result", answer
    assert answer["data"] == rest
    assert set(answer["data"]) == {"crate"}
    assert answer["data"]["crate"]["label"] == "tea"
    assert "seal" not in answer["data"]["crate"] and "wax-seal" not in str(answer)


async def test_a_dict_returned_for_a_model_is_refused_and_leaks_nothing(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    async with client.anonymous().websocket() as ws:
        answer = await ws.call("miscount_tally")
    assert _error(answer) == "internal_error"
    for text in (str(answer), caplog.text):
        assert "leaked_key" not in text and "inferred-value" not in text
