"""Soft delete (17tnw2bu95x): `soft_delete()`, `restore()` and `force_delete()`, what plain `delete()` does under
each `delete_mode`, new references to a deleted tenant row, unique values and public ids held by deleted rows.

`delete()` reads `get_settings().delete_mode` when it runs: `soft` soft-deletes a `SoftDelete` model, `hard`
hard-deletes it. A model without the mixin always hard-deletes. The explicit methods ignore the mode.
"""

import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import event

from bast import Model, SoftDelete, field
from bast._context import context, open_context, system
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, PolicyDenied
from bast.models import registry
from bast.models.table_schema import Index
from bast.organizations import Organization
from bast.settings import Settings
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
SYSTEM = system("test")
LIVE_ONLY = {"postgresql": "is_deleted = false", "sqlite": "is_deleted = 0", "mssql": "is_deleted = 0"}


def _no_partial_unique_indexes() -> bool:
    """MySQL and MariaDB refuse a partial unique index when its table is created."""
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("BAST_TEST_DATABASE_URL") or "sqlite"
    return url.startswith(("mysql", "mariadb"))


@pytest.fixture
def models() -> Iterator[dict[str, Any]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class SwItem(SoftDelete):
            sku: str = field(max_length=20, unique=True)

            class Meta:
                global_model = True

        class SwTicket(SoftDelete):
            uid: uuid.UUID = field(unique=True, default=uuid.uuid4, read_only=True)
            title: str = field(max_length=50)

            class Meta:
                global_model = True
                public_id = "uid"

        class SwPlain(Model):
            name: str = field(max_length=50)

            class Meta:
                global_model = True

        class SwShop(SoftDelete):
            name: str = field(max_length=50)

        class SwOrder(Model):
            label: str = field(max_length=50)
            shop: SwShop | None

        found: dict[str, Any] = {"item": SwItem, "ticket": SwTicket, "plain": SwPlain, "shop": SwShop, "order": SwOrder}
        if not _no_partial_unique_indexes():

            class SwCode(SoftDelete):
                code: str = field(max_length=20)

                class Meta:
                    global_model = True
                    indexes = [Index("code", unique=True, where=LIVE_ONLY)]

            found["code"] = SwCode
        registry.configure(features=ALL)
        yield found


async def _item(models: dict[str, Any], sku: str = "A1") -> Any:
    async with context(actor=SYSTEM, org=None):
        record = models["item"](sku=sku)
        await record.save()
        return record


async def _flag(model: type[Model], record_id: int) -> bool | None:
    """The row's `is_deleted` straight from the database, None when the row is gone."""
    table = model.__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        return await ctx.session.scalar(sa.select(table.c.is_deleted).where(table.c.id == record_id))


async def _org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug, slug=slug)
        await org.save()
        return org.id


async def test_delete_soft_deletes_under_soft_and_hard_deletes_under_hard(
    models: dict[str, Any], database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = models["item"]
    soft, hard = await _item(models, "S1"), await _item(models, "H1")
    monkeypatch.setattr(settings, "delete_mode", "soft")
    async with context(actor=SYSTEM, org=None):
        await (await item.find_or_fail(soft.id)).delete()
    assert await _flag(item, soft.id) is True
    monkeypatch.setattr(settings, "delete_mode", "hard")  # read when delete() runs, not when the class was made
    async with context(actor=SYSTEM, org=None):
        await (await item.find_or_fail(hard.id)).delete()
    assert await _flag(item, hard.id) is None


async def test_plain_model_delete_is_hard_under_soft(
    models: dict[str, Any], database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = models["plain"]
    monkeypatch.setattr(settings, "delete_mode", "soft")
    async with context(actor=SYSTEM, org=None):
        record = plain(name="gone")
        await record.save()
        await record.delete()
    async with context(actor=SYSTEM, org=None) as ctx:
        assert await ctx.session.scalar(sa.select(sa.func.count()).select_from(plain.__table__)) == 0


@pytest.mark.parametrize("mode", ["soft", "hard"])
async def test_soft_delete_restore_force_delete_always_work_whatever_the_mode(
    models: dict[str, Any], database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    item = models["item"]
    monkeypatch.setattr(settings, "delete_mode", mode)
    record = await _item(models)
    async with context(actor=SYSTEM, org=None):
        found = await item.find_or_fail(record.id)
        await found.soft_delete()
        assert found.is_deleted is True
    assert await _flag(item, record.id) is True
    async with context(actor=SYSTEM, org=None):
        assert await item.find(record.id) is None
        found = await item.with_deleted().where(id=record.id).first()
        assert found is not None
        await found.restore()
        assert found.is_deleted is False
    assert await _flag(item, record.id) is False
    async with context(actor=SYSTEM, org=None):
        await (await item.find_or_fail(record.id)).force_delete()
    assert await _flag(item, record.id) is None


async def test_force_delete_hard_deletes_a_soft_deleted_row(models: dict[str, Any], database: Database) -> None:
    item = models["item"]
    record = await _item(models)
    async with context(actor=SYSTEM, org=None):
        await record.soft_delete()
    async with context(actor=SYSTEM, org=None):
        found = await item.only_deleted().where(id=record.id).first()
        await found.force_delete()
    assert await _flag(item, record.id) is None


async def test_repeat_soft_delete_and_restore_of_live_row_write_nothing_and_emit_nothing(
    models: dict[str, Any], database: Database
) -> None:
    item = models["item"]
    record = await _item(models)
    statements: list[str] = []

    def seen(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if statement.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")) and "sw_items" in statement:
            statements.append(statement)

    sync = database.engine.sync_engine
    event.listen(sync, "before_cursor_execute", seen)
    try:
        async with context(actor=SYSTEM, org=None) as ctx:
            live = await item.find_or_fail(record.id)
            await live.restore()  # a live row: nothing to restore
            assert statements == [] and ctx.published_changes == set()
            await live.soft_delete()
            assert len(statements) == 1
            await live.soft_delete()  # already deleted: nothing more
            assert len(statements) == 1
        async with context(actor=SYSTEM, org=None):
            again = await item.only_deleted().where(id=record.id).first()
            await again.soft_delete()
        assert len(statements) == 1
        assert ctx.published_changes == set()  # the events themselves: tests/subscriptions/test_soft_delete_events.py
    finally:
        event.remove(sync, "before_cursor_execute", seen)


async def test_soft_delete_of_an_unsaved_row_is_refused(models: dict[str, Any], database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput, match="has not been saved, so it cannot be deleted"):
            await models["item"](sku="new").soft_delete()


@pytest.mark.parametrize("mode", ["soft", "hard"])
@pytest.mark.parametrize("method", ["delete", "soft_delete", "restore"])
async def test_an_unsaved_instance_of_another_organization_is_denied_not_unsaved(
    models: dict[str, Any], database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch, mode: str, method: str
) -> None:
    monkeypatch.setattr(settings, "delete_mode", mode)
    mine, theirs = await _org("mine"), await _org("theirs")
    async with context(actor=SYSTEM, org=mine):
        foreign = models["shop"](name="theirs", organization_id=theirs)
        with pytest.raises(PolicyDenied):
            await getattr(foreign, method)()


async def test_soft_delete_is_refused_in_a_read_only_context(models: dict[str, Any], database: Database) -> None:
    record = await _item(models)
    with pytest.raises(ConfigurationError):
        async with open_context(
            actor=SYSTEM, org=None, via="internal", label="t", defer_events=False, read_only=True, audit_writes=False
        ):
            found = await models["item"].find_or_fail(record.id)
            await found.soft_delete()
    assert await _flag(models["item"], record.id) is False


async def test_a_new_reference_to_a_soft_deleted_tenant_row_is_refused(models: dict[str, Any], database: Database) -> None:
    shop, order = models["shop"], models["order"]
    org = await _org("acme")
    async with context(actor=SYSTEM, org=org):
        closed, open_ = shop(name="closed"), shop(name="open")
        await closed.save()
        await open_.save()
        kept = order(label="before", shop_id=closed.id)
        await kept.save()
        await closed.soft_delete()
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(InvalidInput, match="shop_id: no SwShop with id"):
            await order(label="new", shop_id=closed.id).save()
    async with context(actor=SYSTEM, org=org):
        moved = await order.find_or_fail(kept.id)
        moved.label = "renamed"  # its reference to the deleted shop is not new, so it is not checked
        await moved.save()
        await order(label="fine", shop_id=open_.id).save()
    async with context(actor=SYSTEM, org=org):
        await (await shop.with_deleted().where(id=closed.id).first()).restore()
    async with context(actor=SYSTEM, org=org):
        await order(label="after restore", shop_id=closed.id).save()


async def test_plain_unique_value_stays_taken_after_soft_delete(models: dict[str, Any], database: Database) -> None:
    item = models["item"]
    record = await _item(models, "TAKEN")
    async with context(actor=SYSTEM, org=None):
        await record.soft_delete()
    with pytest.raises(InvalidInput, match="conflicts with existing data"):
        async with context(actor=SYSTEM, org=None):
            await item(sku="TAKEN").save()
    async with context(actor=SYSTEM, org=None):
        await (await item.only_deleted().where(id=record.id).first()).restore()  # a restore can never collide
    assert await _flag(item, record.id) is False


async def test_partial_unique_index_frees_the_value(models: dict[str, Any], database: Database) -> None:
    if "code" not in models:
        pytest.skip("MySQL and MariaDB have no partial indexes, so they refuse a partial unique one")
    code = models["code"]
    async with context(actor=SYSTEM, org=None):
        first = code(code="REUSED")
        await first.save()
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=None):
            await code(code="REUSED").save()  # both live: refused
    async with context(actor=SYSTEM, org=None):
        await first.soft_delete()
    async with context(actor=SYSTEM, org=None):
        await code(code="REUSED").save()  # the deleted row no longer holds it
    with pytest.raises(InvalidInput, match="conflicts with existing data"):
        async with context(actor=SYSTEM, org=None):
            await (await code.only_deleted().where(id=first.id).first()).restore()  # now it collides


async def test_public_id_of_a_soft_deleted_row_is_not_found_and_never_reused(
    models: dict[str, Any], database: Database
) -> None:
    ticket = models["ticket"]
    async with context(actor=SYSTEM, org=None):
        record = ticket(title="old")
        await record.save()
        uid = record.uid
        await record.soft_delete()
    async with context(actor=SYSTEM, org=None):
        assert await ticket.find_by_public_id(uid) is None
    with pytest.raises(InvalidInput, match="conflicts with existing data"):
        async with context(actor=SYSTEM, org=None):
            await ticket(title="clash", uid=uid).save()
