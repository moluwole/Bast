"""`assert_audited`, `assert_not_audited` and `captured_events`: through the auth test app with `audit`
(tests/apps/testing_auth_app.py), and the job shop for a built-in event."""

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Actor, Bast, Settings, context, on, system
from bast.testing import TestClient
from bast.testing.asserts import CapturedEvents, assert_audited, assert_not_audited, captured_events
from tests.testing.conftest import AUTH_APP_MODULE, built_app


@pytest.fixture
async def audit_client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    features = ("database", "auth", "organizations", "audit", "mcp")
    async with built_app(AUTH_APP_MODULE, features, tmp_path, settings) as built, TestClient(built) as c:
        yield c


@pytest.fixture
async def shop_app(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    settings = settings.model_copy(update={"queue_driver": "memory"})
    async with built_app("tests.apps.jobshop", ("database", "auth", "audit", "jobs"), tmp_path, settings) as built:
        yield built


# --- audit -------------------------------------------------------------------------------------------


async def test_assert_audited_finds_rest_call_with_actor_and_via(audit_client: TestClient) -> None:
    ada = await audit_client.users.create(email="ada@example.test", org="Acme")
    key = await audit_client.api_keys.create(org=(await audit_client.orgs.create("Beta")), role="member")
    (await audit_client.as_user(ada).call("write_memo", {"text": "hi"}, via="rest")).ok()
    (await audit_client.as_api_key(key).call("write_memo", {"text": "yo"}, via="rest")).ok()

    entries = await assert_audited(action="write_memo", actor=ada, via="rest")
    assert [(e.actor_type, e.actor_id) for e in entries] == [("user", str(ada.id))]
    await assert_audited(action="write_memo", actor=key, via="rest", count=1)
    await assert_audited(action="write_memo", count=2)
    await assert_audited(action="write_memo", actor=ada, org=entries[0].organization_id)
    await assert_audited(action="write_memo", actor=Actor(type="user", id=str(ada.id)), via="rest")
    await assert_audited(action="write_memo", actor=ada, record_id=entries[0].record_id, count=1)


async def test_assert_audited_denied_outcome(audit_client: TestClient) -> None:
    (await audit_client.anonymous().call("write_memo", {"text": "hi"}, via="rest")).failed_with("forbidden")

    await assert_audited(action="write_memo", outcome="denied", via="rest")
    with pytest.raises(AssertionError):
        await assert_audited(action="write_memo")  # nothing succeeded


async def test_assert_audited_failure_shows_entries(audit_client: TestClient) -> None:
    ada = await audit_client.users.create(email="ada@example.test", org="Acme")
    (await audit_client.as_user(ada).call("write_memo", {"text": "hi"}, via="rest")).ok()

    with pytest.raises(AssertionError) as raised:
        await assert_audited(action="write_memo", actor=system("nobody"), via="graphql")
    text = str(raised.value)
    assert "write_memo" in text
    assert "actor" in text and "via" in text
    assert "via=rest" in text and f"user:{ada.id}" in text  # what was found
    assert "via (wanted 'graphql')" in text

    with pytest.raises(AssertionError, match="no entries"):
        await assert_audited(action="never_ran")
    with pytest.raises(AssertionError, match="exactly 2"):
        await assert_audited(action="write_memo", count=2)


async def test_assert_not_audited(audit_client: TestClient) -> None:
    ada = await audit_client.users.create(email="ada@example.test", org="Acme")
    await assert_not_audited(action="write_memo")
    (await audit_client.as_user(ada).call("write_memo", {"text": "hi"}, via="rest")).ok()

    await assert_not_audited(action="write_memo", via="graphql")
    await assert_not_audited(action="write_memo", outcome="denied")
    with pytest.raises(AssertionError, match="not to be audited"):
        await assert_not_audited(action="write_memo", actor=ada)


# --- events ------------------------------------------------------------------------------------------


async def test_captured_events_records_action_event_and_handlers_still_run(database: Any) -> None:
    seen: list[Any] = []

    @on("order.approved")
    async def handler(payload: Any) -> None:
        seen.append(payload)

    with captured_events() as events:
        async with context(actor=system("t"), org=1) as ctx:
            ctx.emit("order.approved", {"id": 1})
            ctx.emit("order.shipped", {"id": 1})
    assert events.names == ["order.approved", "order.shipped"]
    assert events.payloads("order.approved") == [{"id": 1}]
    assert seen == [{"id": 1}]
    async with context(actor=system("t"), org=1) as ctx:  # captured no more once the block ended
        ctx.emit("order.approved", {"id": 2})
    assert events.names == ["order.approved", "order.shipped"]


async def test_assert_emitted_where_and_count(database: Any) -> None:
    with captured_events() as events:
        async with context(actor=system("t"), org=1) as ctx:
            for n in (1, 2, 2):
                ctx.emit("tick", {"n": n})
    assert events.assert_emitted("tick") == {"n": 2}  # the last
    assert events.assert_emitted("tick", where=lambda p: p["n"] == 1) == {"n": 1}
    events.assert_emitted("tick", where=lambda p: p["n"] == 2, count=2)
    events.assert_not_emitted("tock")
    with pytest.raises(AssertionError, match="tick") as raised:
        events.assert_emitted("tick", where=lambda p: p["n"] == 9)
    assert "found 0" in str(raised.value) and "3 emitted" in str(raised.value)
    with pytest.raises(AssertionError, match="exactly 1"):
        events.assert_emitted("tick", count=1)
    with pytest.raises(AssertionError, match="tock"):
        events.assert_emitted("tock")
    with pytest.raises(AssertionError, match="tick"):
        events.assert_not_emitted("tick")


async def test_captured_events_stops_when_the_block_raises(database: Any) -> None:
    with pytest.raises(RuntimeError):
        with captured_events() as events:
            raise RuntimeError("boom")
    async with context(actor=system("t"), org=1) as ctx:
        ctx.emit("late", 1)
    assert events.names == []


async def test_captured_events_include_builtin_events(shop_app: Bast) -> None:
    shop = sys.modules["tests.apps.jobshop"]
    with captured_events() as events:
        async with context(actor=system("t"), org=None):
            await shop.RecordRun.dispatch(label="x")
    assert events.names == ["bast.jobs.queue"]
    assert isinstance(events, CapturedEvents)


@pytest.mark.parametrize("via", ["rest", "graphql", "tool", "internal"])
async def test_a_caller_refused_while_resolving_is_audited_through_every_door(audit_client: TestClient, via: Any) -> None:
    """A member of one organization claiming another is refused before the action runs, and the doors
    audit that refusal: the internal door of the client does too, so an audit assertion reads the same."""
    acme = await audit_client.orgs.create("Acme")
    other = await audit_client.orgs.create("Other")
    ada = await audit_client.users.create(email="ada@example.test", org=acme)

    refused = await audit_client.as_user(ada, acme).in_org(other).call("write_memo", {"text": "hi"}, via=via)

    assert refused.failed_with("forbidden"), refused
    [entry] = await assert_audited(action="write_memo", outcome="denied", via=via, actor=ada, count=1)
    assert entry.error == "PolicyDenied" and entry.organization_id is None
    forged = audit_client.with_headers({"Authorization": "Bearer not-a-token"})
    assert (await forged.call("write_memo", {"text": "hi"}, via=via)).failed_with("unauthenticated")
    await assert_audited(action="write_memo", outcome="denied", via=via, count=2)
