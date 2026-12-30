"""The audit log: one entry per mutating action, written in its own transaction."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import pytest

from bast.audit import AuditEntry, DatabaseAuditSink, record, redact
from bast.auth.models import User
from bast._context import Actor, context, current_context, system
from bast.database import Database
from bast.hooks import AuditRecord
from bast.organizations import Organization
from tests.support.shop_models import Customer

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
        found = await AuditEntry.for_current_org().get()
    return [entry for entry in found if entry.action != "context"]  # setup contexts' own entries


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
    await write(org, outcome="denied", error="PolicyDenied", record_id=None)
    [entry] = await entries(org)
    assert (entry.outcome, entry.error, entry.record_id) == ("denied", "PolicyDenied", None)


async def test_record_without_organization(database: Database) -> None:
    await write(None, ctx_actor=SYSTEM, action="auth.register")
    async with context(actor=SYSTEM, org=None):
        assert await AuditEntry.for_current_org().get() == []  # org-less entries are not org-readable
        assert await AuditEntry.query().count() == 1


async def test_record_survives_outer_rollback(database: Database) -> None:
    org = await make_org("acme")
    with pytest.raises(RuntimeError):
        async with context(actor=SYSTEM, org=org):
            # Pending, not flushed: SQLite's single writer lock would block record()'s own connection
            # if the outer transaction had already written. Had record() shared this session, its
            # commit would persist the customer.
            ctx = current_context()
            ctx.session.add(Customer(name="Ada", email="ada@example.com"))
            await write(org, outcome="failed", error="RuntimeError")
            raise RuntimeError("action failed")
    async with context(actor=SYSTEM, org=org):
        assert await Customer.query().count() == 0  # the action's write was rolled back
    [entry] = await entries(org)  # the audit row was not
    assert entry.outcome == "failed"


async def test_error_must_be_a_class_name(database: Database) -> None:
    for bad in ("PolicyDenied: nope", "bad token abc", "x\ny", ""):
        with pytest.raises(ValueError):
            await write(None, error=bad)
    await write(None, error="bast.errors.PolicyDenied")


async def test_more_secret_keys_redacted(database: Database) -> None:
    org = await make_org("acme")
    keys = ["Authorization", "api_key", "apiKey", "api-key", "Cookie", "credentials", "private_key",
            "passwd", "session_id"]
    await write(org, inputs={"items": [{k: "v" for k in keys}], "ok": "v"})
    [entry] = await entries(org)
    assert entry.inputs == {"items": [{k: "[redacted]" for k in keys}], "ok": "v"}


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


async def test_audit_entry_records_the_credential(database: Database) -> None:
    sink = DatabaseAuditSink()
    long_name = "n" * 200

    def audit_record(credential: str | None = None, **fields: Any) -> AuditRecord:
        values: dict[str, Any] = {
            "actor": AGENT,
            "organization_id": None,
            "action": "orders.create",
            "via": "tool",
            "record_id": None,
            "inputs": {},
            "outcome": "succeeded",
        }
        return AuditRecord(**(values | fields), credential=credential)

    await sink.record(audit_record("Ada's Claude", action="a.named"))
    await sink.record(audit_record(action="a.plain"))
    await sink.record(audit_record(long_name, action="a.long"))
    async with context(actor=SYSTEM, org=None):
        found = {entry.action: entry.credential for entry in await AuditEntry.where(action__in=["a.named", "a.plain", "a.long"]).get()}
    assert found == {"a.named": "Ada's Claude", "a.plain": None, "a.long": long_name}


async def test_audit_entry_records_the_chunk_count(database: Database) -> None:
    sink = DatabaseAuditSink()
    values: dict[str, Any] = {
        "actor": AGENT,
        "organization_id": None,
        "via": "job",
        "record_id": None,
        "inputs": {},
        "outcome": "succeeded",
    }
    await sink.record(AuditRecord(**values, action="a.chunked", chunks=3))
    await sink.record(AuditRecord(**values, action="a.plain"))
    async with context(actor=SYSTEM, org=None):
        found = {entry.action: entry.chunks for entry in await AuditEntry.where(action__in=["a.chunked", "a.plain"]).get()}
    assert found == {"a.chunked": 3, "a.plain": None}


def test_a_record_with_no_id_is_named_never_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its text may be the app's own, from an extension's `__str__`, and hold what the audit log hides (17tnw2bwxmu)."""

    def printed(self: object) -> str:
        raise AssertionError("the record was printed")

    monkeypatch.setattr(User, "__str__", printed, raising=False)
    monkeypatch.setattr(User, "__repr__", printed, raising=False)
    user = User(email="ada@example.com")
    assert redact({"user": user, "users": [user]}) == {"user": "unsaved User", "users": ["unsaved User"]}
    cast(Any, user).id = 5
    assert redact({"user": user}) == {"user": 5}
    cast(Any, user).id = 0
    assert redact({"user": user}) == {"user": 0}
