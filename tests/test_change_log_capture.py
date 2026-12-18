"""Automatic capture (17tnw2bu95x, item 5): every flush of a model that opts in with `bast.ChangeLogged` writes one
`ChangeEntry` per row it creates, changes or deletes, in the flush's own transaction. Only the keys that changed are
kept, `created_at` and `updated_at` never, and hidden fields and secrets are masked. The actor, the door and the
caller are the flushing context's. A tenant row's entry carries its organization, a global row's none. A model that
does not opt in costs no statement; raw SQL is not captured."""

import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

import bast
from bast import Bast, Settings
from bast._context import ANONYMOUS, Actor, context, system
from bast.change_log import ChangeEntry
from bast.database import engine as bast_db
from bast.errors import ConfigurationError, MissingContextError
from bast.models import Model, field, registry
from bast.organizations import Organization
from tests.support.rate_limits import SECRET

SYSTEM = system("test")
USER = Actor(type="user", id="42")
FEATURES = ("database", "auth", "organizations", "audit")

type Build = Callable[..., Any]


class Models:
    item: Any = None
    thing: Any = None
    plain: Any = None


def define() -> None:
    class Item(bast.ChangeLogged):
        name: str
        price: Decimal = Decimal("0")
        code: str | None = field(hidden=True, default=None)

    class Thing(bast.ChangeLogged):
        label: str

        class Meta:
            global_model = True

    class Plain(Model):
        label: str

        class Meta:
            global_model = True

    Models.item, Models.thing, Models.plain = Item, Thing, Plain


@pytest.fixture
async def build(tmp_path: Path, fresh_process: None) -> AsyncIterator[Build]:
    define()

    @asynccontextmanager
    async def make(features: tuple[str, ...] = FEATURES) -> AsyncIterator[Bast]:
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/capture.db"
        app = Bast(features=features, settings=Settings(database_url=url, app_key=SECRET))
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        try:
            yield app
        finally:
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await app.database.engine.dispose()
            bast_db.reset()

    yield make


async def _organization(slug: str = "acme") -> int:
    async with context(actor=SYSTEM, org=None):
        organization = Organization(name=slug.title(), slug=slug)
        await organization.save()
        return organization.id


async def _entries() -> list[ChangeEntry]:
    async with context(actor=SYSTEM, org=None):
        return list(await ChangeEntry.query().order_by("id").get())


async def _item(org: int, **values: Any) -> int:
    async with context(actor=USER, org=org):
        item = Models.item(**{"name": "Widget", "price": Decimal("1.50"), **values})
        await item.save()
        return item.id


class Statements:
    def __init__(self, app: Bast) -> None:
        self.sent: list[str] = []
        self._engine = app.database.engine.sync_engine
        sa.event.listen(self._engine, "before_cursor_execute", self._seen)

    def _seen(self, conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        self.sent.append(statement)

    def close(self) -> None:
        sa.event.remove(self._engine, "before_cursor_execute", self._seen)


async def test_create_writes_created(build: Build) -> None:
    async with build():
        org = await _organization()
        item_id = await _item(org)
        [entry] = await _entries()
    assert (entry.action, entry.target_type, entry.target_id, entry.organization_id) == ("created", "items", item_id, org)
    assert (entry.actor_type, entry.actor_id, entry.via) == ("user", "42", "internal")
    assert "before" not in entry.changes
    after = entry.changes["after"]
    assert after["id"] == item_id
    assert after["name"] == "Widget"
    assert Decimal(str(after["price"])) == Decimal("1.50")
    assert after["organization_id"] == org
    assert after["code"] == "[redacted]"  # a hidden field is masked whatever it holds, None included
    assert "created_at" not in after and "updated_at" not in after
    assert entry.metadata == {}


async def test_create_masks_hidden_field(build: Build) -> None:
    async with build():
        org = await _organization()
        await _item(org, code="S3CRET")
        [entry] = await _entries()
    assert entry.changes["after"]["code"] == "[redacted]"
    assert "S3CRET" not in str(entry.changes)


async def test_update_writes_changed_keys_only(build: Build) -> None:
    async with build():
        org = await _organization()
        item_id = await _item(org)
        async with context(actor=USER, org=org):
            item = await Models.item.find_or_fail(item_id)
            item.name = "Gadget"
            await item.save()
        entries = await _entries()
    assert [entry.action for entry in entries] == ["created", "updated"]
    assert entries[1].changes == {"before": {"name": "Widget"}, "after": {"name": "Gadget"}}
    assert (entries[1].target_id, entries[1].organization_id) == (item_id, org)


async def test_save_without_change_writes_nothing(build: Build) -> None:
    async with build():
        org = await _organization()
        item_id = await _item(org)
        async with context(actor=USER, org=org):
            item = await Models.item.find_or_fail(item_id)
            item.name = "Widget"  # the same value
            await item.save()
            await item.save()
        assert [entry.action for entry in await _entries()] == ["created"]


async def test_only_updated_at_writes_nothing(build: Build) -> None:
    async with build():
        org = await _organization()
        item_id = await _item(org)
        async with context(actor=USER, org=org):
            item = await Models.item.find_or_fail(item_id)
            item.updated_at = item.updated_at.replace(year=2001)
            await item.save()
        assert [entry.action for entry in await _entries()] == ["created"]


async def test_hard_delete_writes_deleted_with_full_before(build: Build) -> None:
    async with build():
        org = await _organization()
        item_id = await _item(org, code="S3CRET")
        async with context(actor=USER, org=org):
            await (await Models.item.find_or_fail(item_id)).delete()
        entries = await _entries()
    deleted = entries[-1]
    assert (deleted.action, deleted.target_id, deleted.organization_id) == ("deleted", item_id, org)
    assert "after" not in deleted.changes
    before = deleted.changes["before"]
    assert (before["id"], before["name"], before["code"]) == (item_id, "Widget", "[redacted]")
    assert Decimal(str(before["price"])) == Decimal("1.50")


async def test_global_model_entry_has_no_organization(build: Build) -> None:
    async with build():
        org = await _organization()
        async with context(actor=USER, org=org):
            await Models.thing(label="x").save()
        [entry] = await _entries()
    assert (entry.action, entry.target_type, entry.organization_id) == ("created", "things", None)


async def test_tenant_entry_has_its_organization(build: Build) -> None:
    async with build():
        first = await _organization("first")
        second = await _organization("second")
        await _item(first)
        await _item(second)
        assert [entry.organization_id for entry in await _entries()] == [first, second]


async def test_one_flush_many_rows_each_gets_one_entry(build: Build) -> None:
    async with build():
        org = await _organization()
        changed = await _item(org, name="changed")
        gone = await _item(org, name="gone")
        async with context(actor=USER, org=org) as ctx:
            one = Models.item(name="one")
            two = Models.item(name="two")
            ctx.session.add_all([one, two])
            (await Models.item.find_or_fail(changed)).name = "renamed"
            await ctx.session.delete(await Models.item.find_or_fail(gone))
            await ctx.session.flush()
            created = {one.id, two.id}
        entries = (await _entries())[2:]
    assert sorted((entry.action, entry.target_id) for entry in entries) == sorted(
        [("created", one_id) for one_id in created] + [("updated", changed), ("deleted", gone)]
    )
    assert len(entries) == 4


async def test_update_of_expired_record_records_saved_before(build: Build) -> None:
    # A global model: saving an expired tenant record is refused before the flush (its organization is not in memory).
    async with build() as app:
        async with context(actor=USER, org=None):
            thing = Models.thing(label="old")
            await thing.save()
        async with context(actor=USER, org=None) as ctx:
            thing = await Models.thing.find_or_fail(thing.id)
            ctx.session.expire(thing)
            thing.label = "new"
            statements = Statements(app)
            try:
                await thing.save()
            finally:
                statements.close()
        updated = (await _entries())[-1]
    assert updated.changes == {"before": {"label": "old"}, "after": {"label": "new"}}
    # One SELECT reads the saved label (SQLAlchemy's own reload of the expired id for its UPDATE is another).
    assert sum(statement.lstrip().startswith("SELECT things.label") for statement in statements.sent) == 1


async def test_setting_expired_attribute_does_not_load(build: Build) -> None:
    async with build() as app:
        org = await _organization()
        item_id = await _item(org)
        async with context(actor=USER, org=org) as ctx:
            item = await Models.item.find_or_fail(item_id)
            ctx.session.expire(item)
            statements = Statements(app)
            try:
                item.name = "x"
            finally:
                statements.close()
            assert statements.sent == []
            ctx.session.expunge(item)


async def test_delete_of_expired_record_records_full_before(build: Build) -> None:
    async with build():
        org = await _organization()
        item_id = await _item(org)
        async with context(actor=USER, org=org) as ctx:
            item = await Models.item.find_or_fail(item_id)
            ctx.session.expire(item, ["name", "price"])
            await item.delete()
        deleted = (await _entries())[-1]
    assert deleted.action == "deleted"
    assert deleted.changes["before"]["name"] == "Widget"
    assert Decimal(str(deleted.changes["before"]["price"])) == Decimal("1.50")


async def test_write_without_context_refused(build: Build) -> None:
    async with build() as app:
        session = app.database.session()
        try:
            session.add(Models.thing(label="x"))
            with pytest.raises(MissingContextError):
                await session.flush()
        finally:
            await session.rollback()
            await session.close()


async def _statements_of_plain_save(app: Bast) -> int:
    async with context(actor=USER, org=None):
        plain = Models.plain(label="a")
        await plain.save()
        statements = Statements(app)
        try:
            plain.label = "b"
            await plain.save()
        finally:
            statements.close()
    return len(statements.sent)


async def test_plain_model_flush_sends_no_extra_statement(build: Build) -> None:
    async with build() as app:
        with_capture = await _statements_of_plain_save(app)
        entries = await _entries()
    assert entries == []
    assert with_capture == 1  # the UPDATE only


@pytest.mark.parametrize(
    ("actor", "expected"),
    [
        (USER, ("user", "42")),
        (Actor(type="api_key", id="key-7"), ("api_key", "key-7")),
        (system("dispatch"), ("system", "dispatch")),
        (ANONYMOUS, ("anonymous", None)),
    ],
)
async def test_actor_recorded_exactly(build: Build, actor: Actor, expected: tuple[str, str | None]) -> None:
    async with build():
        async with context(actor=actor, org=None):
            await Models.thing(label="x").save()
        [entry] = await _entries()
    assert (entry.actor_type, entry.actor_id) == expected


async def test_raw_sql_not_captured(build: Build) -> None:
    async with build():
        org = await _organization()
        await _item(org)
        async with context(actor=USER, org=org) as ctx:
            table = Models.item.__table__
            await ctx.session.execute(sa.update(table).values(name="raw"))
        assert [entry.action for entry in await _entries()] == ["created"]


async def test_log_line_ids_only(build: Build, caplog: pytest.LogCaptureFixture) -> None:
    async with build():
        org = await _organization()
        with caplog.at_level(logging.INFO, logger="bast.changes"):
            item_id = await _item(org, name="Visible", code="S3CRET")
    lines = [record.getMessage() for record in caplog.records if record.name == "bast.changes"]
    assert lines == [
        f"change action=created target_type=items target_id={item_id} organization_id={org} "
        "actor_type=user actor_id=42"
    ]
    assert "Visible" not in caplog.text and "S3CRET" not in caplog.text


async def test_change_logged_needs_audit_feature(build: Build) -> None:
    with pytest.raises(ConfigurationError, match="Item is ChangeLogged, which needs the audit feature"):
        async with build(("database", "auth", "organizations")):
            pass


def test_change_entry_cannot_opt_in(fresh_process: None) -> None:
    from bast.models.changes import AppendOnly

    with pytest.raises(ConfigurationError, match="append-only"):

        class Ledger(bast.ChangeLogged, AppendOnly):  # pyright: ignore[reportUnusedClass]
            amount: int

            class Meta:
                global_model = True


def test_exported() -> None:
    from bast.models import ChangeLogged

    assert bast.ChangeLogged is ChangeLogged
    assert "ChangeLogged" in bast.__all__
