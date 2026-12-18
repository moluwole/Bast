"""The change log's table (17tnw2bu95x, item 5): `ChangeEntry` in `bast_changes` is append-only. Bast refuses to
change or delete a saved entry (`save`, `delete`, and an attribute set by hand and flushed), and the database refuses
a raw UPDATE or DELETE (the `bast_changes_no_update` and `bast_changes_no_delete` triggers) on every database the
suite runs on. The test plugin's `empty_tables` still empties it, and leaves the triggers in place."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from bast._context import context, current_context, system
from bast.change_log import APPEND_ONLY, AUTOMATIC_ACTIONS, ChangeEntry
from bast.database import Database
from bast.errors import ConfigurationError
from bast.models.changes import permit_insert
from bast.organizations import Organization
from bast.testing.database import empty_tables

SYSTEM = system("test")


def _entry(**overrides: object) -> ChangeEntry:
    values: dict[str, object] = {
        "action": "updated",
        "target_type": "products",
        "target_id": 7,
        "organization_id": None,
        "actor_type": "user",
        "actor_id": "12",
        "via": "internal",
        "changes": {"before": {"name": "a"}, "after": {"name": "b"}},
        "metadata": {},
    }
    values.update(overrides)
    entry = ChangeEntry(**values)
    permit_insert(entry)  # as record_event marks the entries it builds
    return entry


async def _saved(**overrides: object) -> int:
    async with context(actor=SYSTEM, org=None):
        entry = _entry(**overrides)
        await entry.save()
        return entry.id


def test_names() -> None:
    assert ChangeEntry.__table__.name == "bast_changes"
    assert [trigger.name for trigger in APPEND_ONLY] == ["bast_changes_no_update", "bast_changes_no_delete"]
    assert AUTOMATIC_ACTIONS == frozenset({"created", "updated", "deleted", "soft_deleted", "restored"})


def test_exported_from_bast() -> None:
    import bast

    assert bast.ChangeEntry is ChangeEntry
    assert "ChangeEntry" in bast.__all__


async def test_hand_built_entry_refused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        entry = ChangeEntry(
            action="deleted", target_type="products", target_id=7, organization_id=None, actor_type="user",
            actor_id="999", via="internal", changes={"before": {}, "after": {}}, metadata={},
        )
        with pytest.raises(ConfigurationError, match="written by Bast only"):
            await entry.save()
    assert await _count() == 0


async def test_hand_built_entry_added_to_session_refused(database: Database) -> None:
    with pytest.raises(ConfigurationError, match="written by Bast only"):
        async with context(actor=SYSTEM, org=None) as ctx:
            ctx.session.add(
                ChangeEntry(
                    action="deleted", target_type="products", target_id=7, organization_id=None, actor_type="user",
                    actor_id="999", via="internal", changes={"before": {}, "after": {}}, metadata={},
                )
            )
            await ctx.session.flush()
    assert await _count() == 0


async def _count() -> int:
    async with context(actor=SYSTEM, org=None):
        return len(await ChangeEntry.query().get())


def test_change_entry_not_exposed() -> None:
    assert ChangeEntry.__bast__.expose == ()


async def test_insert_allowed(database: Database) -> None:
    entry_id = await _saved()
    async with context(actor=SYSTEM, org=None):
        stored = await ChangeEntry.find(entry_id)
    assert stored is not None
    assert (stored.action, stored.target_type, stored.target_id, stored.actor_type, stored.actor_id) == (
        "updated", "products", 7, "user", "12"
    )
    assert stored.changes == {"before": {"name": "a"}, "after": {"name": "b"}}
    assert stored.created_at is not None


async def test_save_of_saved_entry_refused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        entry = _entry()
        await entry.save()
        entry.action = "created"
        with pytest.raises(ConfigurationError, match="append-only"):
            await entry.save()
        await current_context().session.refresh(entry)  # drop the refused change, or the commit refuses it again


async def test_delete_refused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        entry = _entry()
        await entry.save()
        with pytest.raises(ConfigurationError, match="append-only"):
            await entry.delete()


async def test_attribute_set_and_flushed_refused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        entry = _entry()
        await entry.save()
        entry.actor_id = None
        with pytest.raises(ConfigurationError, match="append-only"):
            await current_context().session.flush()
        await current_context().session.refresh(entry)


async def test_session_delete_refused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        entry = _entry()
        await entry.save()
        session = current_context().session
        await session.delete(entry)
        with pytest.raises(ConfigurationError, match="append-only"):
            await session.flush()
        session.expunge(entry)


async def test_refused_change_fails_the_commit(database: Database) -> None:
    """A change refused at the flush and left in the session is refused again when the context commits."""
    entry_id = await _saved()
    with pytest.raises(ConfigurationError, match="append-only"):
        async with context(actor=SYSTEM, org=None):
            entry = await ChangeEntry.find(entry_id)
            assert entry is not None
            entry.action = "created"
    async with context(actor=SYSTEM, org=None):
        stored = await ChangeEntry.find(entry_id)
        assert stored is not None and stored.action == "updated"


async def test_raw_update_refused_by_database(database: Database) -> None:
    entry_id = await _saved()
    with pytest.raises(DBAPIError, match="bast_changes is append-only"):
        async with database.engine.begin() as conn:
            await conn.execute(sa.text("UPDATE bast_changes SET actor_id = NULL WHERE id = :id"), {"id": entry_id})
    async with context(actor=SYSTEM, org=None):
        stored = await ChangeEntry.find(entry_id)
    assert stored is not None and stored.actor_id == "12"


async def test_raw_delete_refused_by_database(database: Database) -> None:
    entry_id = await _saved()
    with pytest.raises(DBAPIError, match="bast_changes is append-only"):
        async with database.engine.begin() as conn:
            await conn.execute(sa.text("DELETE FROM bast_changes WHERE id = :id"), {"id": entry_id})
    async with context(actor=SYSTEM, org=None):
        assert await ChangeEntry.find(entry_id) is not None


async def test_sqlite_insert_or_replace_refused(database: Database) -> None:
    if database.engine.dialect.name != "sqlite":
        pytest.skip("INSERT OR REPLACE is SQLite's")
    entry_id = await _saved()
    with pytest.raises(DBAPIError, match="bast_changes is append-only"):
        async with database.engine.begin() as conn:
            await conn.execute(
                sa.text(
                    "INSERT OR REPLACE INTO bast_changes (id, created_at, action, target_type, actor_type, via, changes,"
                    " metadata) VALUES (:id, CURRENT_TIMESTAMP, 'rewritten', 'x', 'user', 'internal', '{}', '{}')"
                ),
                {"id": entry_id},
            )
    async with context(actor=SYSTEM, org=None):
        entry = await ChangeEntry.find(entry_id)
    assert entry is not None and entry.action == "updated"


async def _org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        organization = Organization(name=slug.title(), slug=slug)
        await organization.save()
        return organization.id


async def test_for_current_org(database: Database) -> None:
    first, second = await _org("acme"), await _org("globex")
    mine = await _saved(organization_id=first)
    await _saved(organization_id=second)
    await _saved(organization_id=None)
    async with context(actor=SYSTEM, org=first):
        assert [entry.id for entry in await ChangeEntry.for_current_org().get()] == [mine]
    async with context(actor=SYSTEM, org=None):
        assert await ChangeEntry.for_current_org().get() == []


async def test_for_record(database: Database) -> None:
    organization_id = await _org("acme")
    first = await _saved(target_type="organizations", target_id=organization_id, action="created")
    await _saved(target_type="organizations", target_id=organization_id + 1)
    second = await _saved(target_type="organizations", target_id=organization_id, action="updated")
    await _saved(target_type="products", target_id=organization_id)
    async with context(actor=SYSTEM, org=None):
        organization = await Organization.find(organization_id)
        assert organization is not None
        assert [entry.id for entry in await ChangeEntry.for_record(organization).get()] == [first, second]


async def test_empty_tables_clears_changes_and_keeps_triggers(database: Database, tmp_path: Path) -> None:
    await _saved()
    await _saved()
    await empty_tables(database.engine, allowed_root=tmp_path)
    async with context(actor=SYSTEM, org=None):
        assert await ChangeEntry.query().count() == 0
    entry_id = await _saved()
    with pytest.raises(DBAPIError, match="bast_changes is append-only"):
        async with database.engine.begin() as conn:
            await conn.execute(sa.text("DELETE FROM bast_changes WHERE id = :id"), {"id": entry_id})
