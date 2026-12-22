"""`record_event()` (17tnw2bu95x, item 5): a business event (an invitation, an export) in the change log, written in
the caller's transaction. The entry's organization is the context's: another is refused, and a tenant target needs
the context's organization and must belong to it. The five automatic action names are refused, so no app can forge a
row change; other names are 1 to 64 characters, starting with a letter. Values are masked as the automatic entries'."""

import pytest

import bast
from bast._context import Actor, context, system
from bast._redaction import AuditPrivacy
from bast.auth.models import User
from bast.change_log import AUTOMATIC_ACTIONS, ChangeEntry, record_event
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, PolicyDenied
from bast.hooks import get_hooks
from bast.models import Model
from bast.organizations import Organization

SYSTEM = system("test")
USER = Actor(type="user", id="42")


class Boom(Exception):
    pass


class EventTarget(Model):
    """A tenant model (registered at collection, so the `database` fixture builds its table)."""

    name: str


async def _entries() -> list[ChangeEntry]:
    async with context(actor=SYSTEM, org=None):
        return list(await ChangeEntry.query().order_by("id").get())


async def _org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        organization = Organization(name=slug.title(), slug=slug)
        await organization.save()
        return organization.id


async def _user(email: str = "ada@example.test") -> User:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash="x", name="Ada")
        await user.save()
        return user


async def _tenant_row(org: int) -> EventTarget:
    async with context(actor=SYSTEM, org=org):
        row = EventTarget(name="t")
        await row.save()
        return row


def test_exported() -> None:
    assert bast.record_event is record_event
    assert "record_event" in bast.__all__


async def test_records_in_callers_transaction(database: Database) -> None:
    with pytest.raises(Boom):
        async with context(actor=USER, org=None):
            await record_event("export.started")
            raise Boom
    assert await _entries() == []
    async with context(actor=USER, org=None):
        entry = await record_event("export.started", metadata={"rows": 3})
    [stored] = await _entries()
    assert stored.id == entry.id
    assert (stored.action, stored.target_type, stored.target_id, stored.metadata) == ("export.started", "", None, {"rows": 3})
    assert stored.changes == {}


async def test_defaults_to_context_org(database: Database) -> None:
    org = await _org("acme")
    async with context(actor=USER, org=org):
        await record_event("invite.sent")
    [entry] = await _entries()
    assert entry.organization_id == org


async def test_other_org_refused(database: Database) -> None:
    org, other = await _org("acme"), await _org("other")
    async with context(actor=USER, org=org):
        with pytest.raises(PolicyDenied):
            await record_event("invite.sent", organization=other)
    assert await _entries() == []


async def test_explicit_none_for_global_target(database: Database) -> None:
    org = await _org("acme")
    user = await _user()
    async with context(actor=USER, org=org):
        await record_event("password.reset_requested", user, organization=None)
    [entry] = await _entries()
    assert (entry.target_type, entry.target_id, entry.organization_id) == ("users", user.id, None)


async def test_tenant_target_without_context_org_refused(database: Database) -> None:
    row = await _tenant_row(await _org("acme"))
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(PolicyDenied):
            await record_event("member.nudged", row)
    assert await _entries() == []


async def test_tenant_target_of_other_org_refused(database: Database) -> None:
    row = await _tenant_row(await _org("acme"))
    other = await _org("other")
    async with context(actor=USER, org=other):
        with pytest.raises(PolicyDenied):
            await record_event("member.nudged", row)
    assert await _entries() == []


async def test_tenant_target_takes_its_org(database: Database) -> None:
    org = await _org("acme")
    row = await _tenant_row(org)
    async with context(actor=USER, org=org):
        await record_event("member.nudged", row)
    [entry] = await _entries()
    assert (entry.target_type, entry.target_id, entry.organization_id) == ("event_targets", row.id, org)


async def test_tenant_target_refuses_none(database: Database) -> None:
    org = await _org("acme")
    row = await _tenant_row(org)
    async with context(actor=USER, org=org):
        with pytest.raises(PolicyDenied):
            await record_event("member.nudged", row, organization=None)


async def test_unsaved_target_refused(database: Database) -> None:
    async with context(actor=USER, org=None):
        with pytest.raises(InvalidInput, match="saved"):
            await record_event("user.flagged", User(email="x@example.test", password_hash="x", name="X"))


@pytest.mark.parametrize("action", sorted(AUTOMATIC_ACTIONS))
async def test_automatic_action_names_refused(database: Database, action: str) -> None:
    async with context(actor=USER, org=None):
        with pytest.raises(InvalidInput, match="automatic"):
            await record_event(action)


@pytest.mark.parametrize("action", ["", "a" * 65, "a b", "1st", "_x", "é"])
async def test_bad_action_refused(database: Database, action: str) -> None:
    async with context(actor=USER, org=None):
        with pytest.raises(InvalidInput):
            await record_event(action)


@pytest.mark.parametrize("action", ["INVITE_SENT", "CREATE", "a" * 64, "export:csv", "member.role-changed"])
async def test_upper_case_and_long_actions_allowed(database: Database, action: str) -> None:
    async with context(actor=USER, org=None):
        await record_event(action)
    assert [entry.action for entry in await _entries()] == [action]


async def test_masks_metadata_and_diff(database: Database) -> None:
    async with context(actor=USER, org=None):
        await record_event(
            "api_key.rotated",
            before={"token": "old-secret", "label": "ci"},
            after={"token": "new-secret", "label": "ci"},
            metadata={"note": "rotated", "nested": {"password": "p4ss"}, "invite_link": "https://x/y"},
        )
    [entry] = await _entries()
    assert entry.changes == {"before": {"token": "[redacted]"}, "after": {"token": "[redacted]"}}
    assert entry.metadata == {"note": "rotated", "nested": {"password": "[redacted]"}, "invite_link": "[redacted]"}


async def test_target_hidden_field_masked(database: Database) -> None:
    user = await _user()
    async with context(actor=USER, org=None):
        await record_event("user.password_changed", user, before={"password_hash": "a"}, after={"password_hash": "b"})
    [entry] = await _entries()
    assert entry.changes == {"before": {"password_hash": "[redacted]"}, "after": {"password_hash": "[redacted]"}}


async def test_read_only_context_refused(database: Database) -> None:
    async with context(actor=USER, org=None) as ctx:
        ctx.read_only = True
        with pytest.raises(ConfigurationError):
            await record_event("report.viewed")
        ctx.read_only = False
    assert await _entries() == []


async def test_records_actor_address_agent(database: Database) -> None:
    async with context(actor=USER, org=None) as ctx:
        ctx.client_address = "203.0.113.9"
        ctx.user_agent = "EventTest/1.0"
        await record_event("export.started")
    [entry] = await _entries()
    assert (entry.actor_type, entry.actor_id, entry.via) == ("user", "42", "internal")
    assert (entry.client_address, entry.user_agent) == ("203.0.113.0", "EventTest/1.0")  # truncated by default


async def test_log_line(database: Database, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    with caplog.at_level(logging.INFO, logger="bast.changes"):
        async with context(actor=USER, org=None):
            await record_event("export.started", metadata={"file": "secret-plans.csv"})
    lines = [record.getMessage() for record in caplog.records if record.name == "bast.changes"]
    assert lines == [
        "change action=export.started target_type= target_id=None organization_id=None actor_type=user actor_id=42"
    ]
    assert "secret-plans" not in caplog.text


@pytest.mark.parametrize("action", [["invite.sent"], {"a": 1}, 7, None])
async def test_action_not_a_string_refused(database: Database, action: object) -> None:
    async with context(actor=USER, org=None):
        with pytest.raises(InvalidInput):
            await record_event(action)  # pyright: ignore[reportArgumentType]


async def test_non_finite_numbers_kept_by_name(database: Database) -> None:
    async with context(actor=USER, org=None):
        await record_event("import.scored", metadata={"score": float("nan"), "top": float("inf"), "deep": [float("-inf")]})
    [entry] = await _entries()
    assert entry.metadata == {"score": "nan", "top": "inf", "deep": ["-inf"]}


@pytest.mark.parametrize("value", [b"raw", object(), {1, 2}])
async def test_values_that_are_not_json_refused(database: Database, value: object) -> None:
    async with context(actor=USER, org=None):
        with pytest.raises(InvalidInput, match="JSON"):
            await record_event("import.started", metadata={"value": value})
        with pytest.raises(InvalidInput, match="JSON"):
            await record_event("import.started", after={"value": value})
    assert await _entries() == []


async def test_long_value_kept_as_its_length(database: Database) -> None:
    async with context(actor=USER, org=None):
        await record_event("import.started", metadata={"note": "x" * 10_001, "short": "y" * 10_000})
    [entry] = await _entries()
    assert entry.metadata == {"note": "[10,001 characters]", "short": "y" * 10_000}


async def test_long_user_agent_and_address_cut_to_their_columns(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Kept whole (AUDIT_CLIENT_ADDRESS=keep), a value longer than the column is cut to it.
    monkeypatch.setattr(get_hooks(), "audit_privacy", AuditPrivacy(client_address="keep"))
    async with context(actor=USER, org=None) as ctx:
        ctx.user_agent = "A" * 300
        ctx.client_address = "b" * 60
        await record_event("export.started")
    [entry] = await _entries()
    assert entry.user_agent == "A" * 256
    assert entry.client_address == "b" * 45


async def test_for_record_of_global_row_keeps_other_orgs_events_out(database: Database) -> None:
    acme, other = await _org("acme"), await _org("other")
    user = await _user()
    async with context(actor=USER, org=acme):
        await record_event("plan.discussed", user, metadata={"note": "acme private"})
    async with context(actor=USER, org=other):
        await record_event("plan.discussed", user)
        seen_by_other = await ChangeEntry.for_record(user).get()
    async with context(actor=USER, org=acme):
        seen_by_acme = await ChangeEntry.for_record(user).get()
    async with context(actor=SYSTEM, org=None):
        seen_by_system = await ChangeEntry.for_record(user).get()
    created = [entry.organization_id for entry in seen_by_system if entry.action == "plan.discussed"]
    assert sorted(created) == sorted([acme, other])
    assert [entry.organization_id for entry in seen_by_other if entry.action == "plan.discussed"] == [other]
    assert [entry.organization_id for entry in seen_by_acme if entry.action == "plan.discussed"] == [acme]
