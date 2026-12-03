"""The audit log: one entry per mutating action, written in its own transaction."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from bast.audit import AuditEntry, record
from bast.context import Actor, context, system
from bast.db import Database
from bast.tenancy import Organization

SYSTEM = system("test")
AGENT = Actor(type="agent", id="agent-7", roles=frozenset({"support"}))


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def write(org_id: int | None, **overrides: Any) -> None:
    values: dict[str, Any] = {
        "ctx_actor": AGENT,
        "organization_id": org_id,
        "action": "orders.create",
        "via": "tool",
        "record_id": 5,
        "inputs": {"total": "10.00"},
        "outcome": "succeeded",
    }
    values.update(overrides)
    await record(**values)


async def entries(org_id: int | None) -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=org_id):
        return await AuditEntry.for_current_org().get()


async def test_record_writes_entry(database: Database) -> None:
    org = await make_org("acme")
    await write(org)
    [entry] = await entries(org)
    assert entry.actor_type == "agent"
    assert entry.actor_id == "agent-7"
    assert entry.action == "orders.create"
    assert entry.via == "tool"
    assert entry.record_id == 5
    assert entry.inputs == {"total": "10.00"}
    assert entry.outcome == "succeeded"
    assert entry.error is None
    assert entry.organization_id == org


async def test_record_failed_entry_keeps_error(database: Database) -> None:
    org = await make_org("acme")
    await write(org, outcome="denied", error="PolicyDenied: nope", record_id=None)
    [entry] = await entries(org)
    assert (entry.outcome, entry.error, entry.record_id) == ("denied", "PolicyDenied: nope", None)


async def test_record_without_organization(database: Database) -> None:
    await write(None, ctx_actor=SYSTEM, action="auth.register")
    async with context(actor=SYSTEM, org=None):
        assert await AuditEntry.for_current_org().get() == []  # org-less entries are not org-readable
        assert await AuditEntry.query().count() == 1


async def test_record_survives_outer_rollback(database: Database) -> None:
    org = await make_org("acme")
    with pytest.raises(RuntimeError):
        async with context(actor=SYSTEM, org=org):
            await write(org, outcome="failed", error="boom")
            raise RuntimeError("action failed")
    [entry] = await entries(org)
    assert entry.outcome == "failed"


async def test_record_commits_immediately_inside_a_context(database: Database) -> None:
    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        await write(org)
    assert len(await entries(org)) == 1


async def test_sensitive_inputs_redacted(database: Database) -> None:
    org = await make_org("acme")
    await write(org, inputs={"password": "x"})
    [entry] = await entries(org)
    assert entry.inputs == {"password": "[redacted]"}


async def test_redaction_is_recursive_and_case_insensitive(database: Database) -> None:
    org = await make_org("acme")
    await write(
        org,
        inputs={
            "refresh_token": "a",
            "api_secret": "b",
            "newPassword": "c",
            "name": "ok",
            "nested": {"Token": "d", "list": [{"PASSWORD": "e", "keep": 1}, "plain"]},
        },
    )
    [entry] = await entries(org)
    assert entry.inputs == {
        "refresh_token": "[redacted]",
        "api_secret": "[redacted]",
        "newPassword": "[redacted]",
        "name": "ok",
        "nested": {"Token": "[redacted]", "list": [{"PASSWORD": "[redacted]", "keep": 1}, "plain"]},
    }


async def test_non_json_values_are_stringified(database: Database) -> None:
    org = await make_org("acme")
    when = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    async with context(actor=SYSTEM, org=org):
        target = Organization(name="Other", slug="other")
        await target.save()
        target_id = target.id
    await write(org, inputs={"total": Decimal("12.50"), "at": when, "org": target, "tags": {"x"}})
    [entry] = await entries(org)
    assert entry.inputs["total"] == "12.50"
    assert entry.inputs["at"] == when.isoformat()
    assert entry.inputs["org"] == target_id
    assert entry.inputs["tags"] == ["x"]


async def test_unwritable_audit_raises(database: Database) -> None:
    with pytest.raises(ValueError):
        await write(None, outcome="exploded")


async def test_for_current_org_is_scoped(database: Database) -> None:
    a, b = await make_org("a"), await make_org("b")
    await write(a, action="a.one")
    await write(b, action="b.one")
    await write(None, action="none.one")
    assert [e.action for e in await entries(a)] == ["a.one"]
    assert [e.action for e in await entries(b)] == ["b.one"]
    assert await entries(None) == []
