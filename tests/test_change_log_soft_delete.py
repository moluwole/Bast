"""Entries never hold people or organizations back (17tnw2bu95x, item 5): `actor_id` and `organization_id` are plain
values with no foreign key, so force-deleting a user or an organization that has entries succeeds, on every database,
and the entries stay as they were."""

from bast._context import context, system
from bast.auth.models import User
from bast.change_log import ChangeEntry
from bast.database import Database
from bast.models.changes import permit_insert
from bast.organizations import Organization

SYSTEM = system("test")


async def _entry_for(actor_id: str, organization_id: int | None) -> int:
    async with context(actor=SYSTEM, org=None):
        entry = ChangeEntry(
            action="updated", target_type="notes", target_id=1, organization_id=organization_id, actor_type="user",
            actor_id=actor_id, via="internal", changes={"before": {}, "after": {}}, metadata={},
        )
        permit_insert(entry)  # as record_event marks the entries it builds
        await entry.save()
        return entry.id


async def test_force_delete_user_with_entries_succeeds(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        user = User(email="ada@example.test", password_hash="x", name="Ada")
        await user.save()
        user_id = user.id
    entry_id = await _entry_for(str(user_id), None)
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(user_id)).force_delete()
    async with context(actor=SYSTEM, org=None):
        assert await User.with_deleted().where(id=user_id).count() == 0
        entry = await ChangeEntry.find_or_fail(entry_id)
        assert entry.actor_id == str(user_id)


async def test_force_delete_org_with_entries_succeeds(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        organization = Organization(name="Acme", slug="acme")
        await organization.save()
        org_id = organization.id
    entry_id = await _entry_for("1", org_id)
    async with context(actor=SYSTEM, org=None):
        await (await Organization.find_or_fail(org_id)).force_delete()
    async with context(actor=SYSTEM, org=None):
        assert await Organization.with_deleted().where(id=org_id).count() == 0
        entry = await ChangeEntry.find_or_fail(entry_id)
        assert entry.organization_id == org_id
