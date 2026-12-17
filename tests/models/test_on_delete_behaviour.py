"""ON DELETE through `Model.delete()` (17tnw2bu798, gap G33), on the test database.

PostgreSQL, MySQL and MariaDB run the foreign key's own action. On SQLite (whose foreign keys Bast does not
enforce) and SQL Server (whose DDL leaves the clause out) Bast runs it in the delete's flush. On every database a
child already loaded in the session is fixed up: a set_null reference reads None, a cascaded child leaves the
session.
"""

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.exc import PendingRollbackError

from bast import Model, field
from bast._context import context, system
from bast.database import Database
from bast.errors import InvalidInput, NotFound, PolicyDenied
from bast.models import on_delete, registry
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
SYSTEM = system("t")


class Shapes:
    """The model set: a global user, two set_null stamps from an abstract base, a self-referencing cascade, a
    cascade to the folder, a restrict and a default (no action) reference to the doc, and a lone model."""

    def __init__(self) -> None:
        class OdbUser(Model):
            name: str

            class Meta:
                global_model = True

        class OdbStamped(Model, abstract=True):
            created_by: OdbUser | None = field(on_delete="set_null")
            updated_by: OdbUser | None = field(on_delete="set_null")

        class OdbFolder(OdbStamped):
            name: str
            parent: "OdbFolder | None" = field(on_delete="cascade")

            class Meta:
                global_model = True

        class OdbDoc(OdbStamped):
            title: str
            folder: OdbFolder | None = field(on_delete="cascade")

            class Meta:
                global_model = True

        class OdbPin(Model):
            note: str
            doc: OdbDoc | None = field(on_delete="restrict")

            class Meta:
                global_model = True

        class OdbRemark(Model):
            note: str
            doc: OdbDoc | None

            class Meta:
                global_model = True

        class OdbLone(Model):
            name: str

            class Meta:
                global_model = True

        class OdbProject(Model):  # a tenant parent and its tenant child
            name: str

        class OdbTask(Model):
            name: str
            project: OdbProject | None = field(on_delete="set_null")

        class OdbStep(Model):  # a tenant cascade child of the tenant parent
            title: str
            project: OdbProject | None = field(on_delete="cascade")

        registry.configure(features=ALL)
        self.Project, self.Task, self.Step = OdbProject, OdbTask, OdbStep
        self.User, self.Folder, self.Doc = OdbUser, OdbFolder, OdbDoc
        self.Pin, self.Remark, self.Lone = OdbPin, OdbRemark, OdbLone
        self.all: list[type[Model]] = [OdbUser, OdbFolder, OdbDoc, OdbPin, OdbRemark, OdbLone, OdbProject, OdbTask, OdbStep]


@pytest.fixture
def models() -> Iterator[Shapes]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield Shapes()


@pytest.fixture
async def m(database: Database, models: Shapes) -> AsyncIterator[Shapes]:
    tables = [model.__table__ for model in models.all]
    async with database.engine.begin() as conn:
        await conn.run_sync(lambda sync: registry.metadata.create_all(sync, tables=tables))
    try:
        yield models
    finally:
        async with database.engine.begin() as conn:
            await conn.run_sync(lambda sync: registry.metadata.drop_all(sync, tables=tables))


def _on_sqlite(database: Database) -> bool:
    return database.engine.dialect.name == "sqlite"


def _skip_on_sqlite(database: Database) -> None:
    if _on_sqlite(database):
        pytest.skip("SQLite in Bast does not enforce foreign keys")


async def _ids(model: type[Model]) -> set[int]:
    return {record.id for record in await model.query().get()}


async def test_set_null_keeps_the_row_and_nulls_the_reference(m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        user = m.User(name="ada")
        ctx.session.add(user)
        await ctx.session.flush()
        doc = m.Doc(title="a", created_by_id=user.id)
        ctx.session.add(doc)
    async with context(actor=SYSTEM, org=None):
        found = await m.User.find(user.id)
        assert found is not None
        await found.delete()
    async with context(actor=SYSTEM, org=None):
        kept = await m.Doc.find(doc.id)
        assert kept is not None
        assert getattr(kept, "created_by_id") is None
        assert await m.User.find(user.id) is None


async def test_two_stamps_to_the_user_both_null(m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        user = m.User(name="ada")
        ctx.session.add(user)
        await ctx.session.flush()
        doc = m.Doc(title="a", created_by_id=user.id, updated_by_id=user.id)
        folder = m.Folder(name="f", created_by_id=user.id, updated_by_id=user.id)
        ctx.session.add_all([doc, folder])
    async with context(actor=SYSTEM, org=None):
        found = await m.User.find(user.id)
        assert found is not None
        await found.delete()
    async with context(actor=SYSTEM, org=None):
        for model, id_ in ((m.Doc, doc.id), (m.Folder, folder.id)):
            kept = await model.find(id_)
            assert kept is not None
            assert (getattr(kept, "created_by_id"), getattr(kept, "updated_by_id")) == (None, None)


async def test_cascade_deletes_children_recursively(m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        top = m.Folder(name="top")
        other = m.Folder(name="other")
        ctx.session.add_all([top, other])
        await ctx.session.flush()
        sub = m.Folder(name="sub", parent_id=top.id)
        ctx.session.add(sub)
        await ctx.session.flush()
        docs = [m.Doc(title="t", folder_id=top.id), m.Doc(title="s", folder_id=sub.id)]
        kept_doc = m.Doc(title="o", folder_id=other.id)
        ctx.session.add_all([*docs, kept_doc])
    async with context(actor=SYSTEM, org=None):
        found = await m.Folder.find(top.id)
        assert found is not None
        await found.delete()
    async with context(actor=SYSTEM, org=None):
        assert await _ids(m.Folder) == {other.id}
        assert await _ids(m.Doc) == {kept_doc.id}


async def test_cascade_through_a_self_reference_terminates(m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        a = m.Folder(name="a")
        ctx.session.add(a)
        await ctx.session.flush()
        b = m.Folder(name="b", parent_id=a.id)
        ctx.session.add(b)
        await ctx.session.flush()
        ctx.session.add(m.Doc(title="in b", folder_id=b.id))
    async with context(actor=SYSTEM, org=None) as ctx:  # a -> b -> a
        table = m.Folder.__table__
        await ctx.session.execute(sa.update(table).where(table.c.id == a.id).values(parent_id=b.id))
    async with context(actor=SYSTEM, org=None):
        found = await m.Folder.find(a.id)
        assert found is not None
        await found.delete()
    async with context(actor=SYSTEM, org=None):
        assert await _ids(m.Folder) == set()
        assert await _ids(m.Doc) == set()


async def test_restrict_is_refused_cleanly(database: Database, m: Shapes) -> None:
    _skip_on_sqlite(database)
    async with context(actor=SYSTEM, org=None) as ctx:
        doc = m.Doc(title="a")
        ctx.session.add(doc)
        await ctx.session.flush()
        ctx.session.add(m.Pin(note="p", doc_id=doc.id))
    with pytest.raises(InvalidInput, match="still referenced"):
        async with context(actor=SYSTEM, org=None):
            found = await m.Doc.find(doc.id)
            assert found is not None
            await found.delete()
    async with context(actor=SYSTEM, org=None):
        assert await _ids(m.Doc) == {doc.id}


async def test_the_default_is_refused_like_restrict(database: Database, m: Shapes) -> None:
    _skip_on_sqlite(database)
    async with context(actor=SYSTEM, org=None) as ctx:
        doc = m.Doc(title="a")
        ctx.session.add(doc)
        await ctx.session.flush()
        ctx.session.add(m.Remark(note="r", doc_id=doc.id))
    with pytest.raises(InvalidInput, match="still referenced"):
        async with context(actor=SYSTEM, org=None):
            found = await m.Doc.find(doc.id)
            assert found is not None
            await found.delete()
    async with context(actor=SYSTEM, org=None):
        assert await _ids(m.Doc) == {doc.id}


async def _pinned_tree(m: Shapes) -> dict[str, int]:
    """top (with a doc) > sub (with a pinned doc): deleting top cascades until the pin refuses it."""
    async with context(actor=SYSTEM, org=None) as ctx:
        top = m.Folder(name="top")
        ctx.session.add(top)
        await ctx.session.flush()
        sub = m.Folder(name="sub", parent_id=top.id)
        ctx.session.add(sub)
        await ctx.session.flush()
        free = m.Doc(title="free", folder_id=top.id)
        pinned = m.Doc(title="pinned", folder_id=sub.id)
        ctx.session.add_all([free, pinned])
        await ctx.session.flush()
        ctx.session.add(m.Pin(note="p", doc_id=pinned.id))
    return {"top": top.id, "sub": sub.id, "free": free.id, "pinned": pinned.id}


async def test_a_refused_cascade_rolls_back_everything(database: Database, m: Shapes) -> None:
    _skip_on_sqlite(database)
    ids = await _pinned_tree(m)
    with pytest.raises(InvalidInput, match="still referenced"):
        async with context(actor=SYSTEM, org=None):
            found = await m.Folder.find(ids["top"])
            assert found is not None
            await found.delete()
    async with context(actor=SYSTEM, org=None):
        assert await _ids(m.Folder) == {ids["top"], ids["sub"]}
        assert await _ids(m.Doc) == {ids["free"], ids["pinned"]}


async def test_a_refused_cascade_caught_in_the_context_commits_nothing(database: Database, m: Shapes) -> None:
    """Caught, the refusal still leaves the session needing a rollback, as any refused flush does: the emulated
    statements that ran before it are neither visible nor committed."""
    _skip_on_sqlite(database)
    ids = await _pinned_tree(m)
    with pytest.raises(PendingRollbackError):
        async with context(actor=SYSTEM, org=None):
            found = await m.Folder.find(ids["top"])
            assert found is not None
            with pytest.raises(InvalidInput, match="still referenced"):
                await found.delete()
            with pytest.raises(PendingRollbackError):
                await m.Doc.query().get()
    async with context(actor=SYSTEM, org=None):
        assert await _ids(m.Folder) == {ids["top"], ids["sub"]}
        assert await _ids(m.Doc) == {ids["free"], ids["pinned"]}


async def test_loaded_children_are_fixed_up(m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        user = m.User(name="ada")
        folder = m.Folder(name="f")
        ctx.session.add_all([user, folder])
        await ctx.session.flush()
        stamped = m.Doc(title="stamped", created_by_id=user.id)
        filed = m.Doc(title="filed", folder_id=folder.id)
        ctx.session.add_all([stamped, filed])
    async with context(actor=SYSTEM, org=None) as ctx:
        doc = await m.Doc.find(stamped.id)
        found_user = await m.User.find(user.id)
        assert doc is not None and found_user is not None
        await found_user.delete()
        assert getattr(doc, "created_by_id") is None

        child = await m.Doc.find(filed.id)
        found_folder = await m.Folder.find(folder.id)
        assert child is not None and found_folder is not None
        await found_folder.delete()
        assert child not in ctx.session
    with pytest.raises(NotFound, match="A record this save writes no longer exists"):
        async with context(actor=SYSTEM, org=None):
            setattr(child, "title", "changed")
            await child.save()


async def test_a_dirty_loaded_child_is_not_written_after_its_cascade(m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        folder = m.Folder(name="f")
        ctx.session.add(folder)
        await ctx.session.flush()
        filed = m.Doc(title="filed", folder_id=folder.id)
        ctx.session.add(filed)
    async with context(actor=SYSTEM, org=None) as ctx:
        child = await m.Doc.find(filed.id)
        found = await m.Folder.find(folder.id)
        assert child is not None and found is not None
        setattr(child, "title", "changed")
        await found.delete()
        assert child not in ctx.session
    async with context(actor=SYSTEM, org=None):
        assert await _ids(m.Doc) == set()


async def test_many_children_are_chunked(database: Database, m: Shapes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(on_delete, "_CHUNK", 2)
    async with context(actor=SYSTEM, org=None) as ctx:
        users = [m.User(name=f"u{n}") for n in range(5)]
        ctx.session.add_all(users)
        await ctx.session.flush()
        docs = [m.Doc(title=f"d{n}", created_by_id=user.id) for n, user in enumerate(users)]
        ctx.session.add_all(docs)
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    event.listen(database.engine.sync_engine, "before_cursor_execute", record)
    try:
        async with context(actor=SYSTEM, org=None) as ctx:
            for user in await m.User.query().get():
                await ctx.session.delete(user)
            await ctx.session.flush()
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", record)
    async with context(actor=SYSTEM, org=None):
        for doc in await m.Doc.query().get():
            assert getattr(doc, "created_by_id") is None
        assert len(await m.Doc.query().get()) == 5
    if database.engine.dialect.name in on_delete.EMULATED_ON_DELETE:
        table = m.Doc.__table__.name
        nulling = [s for s in statements if s.lstrip().upper().startswith("UPDATE") and table in s and "created_by_id" in s]
        assert len(nulling) == 3, statements


async def test_a_flush_without_referrers_runs_no_extra_statement(database: Database, m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        lone = m.Lone(name="x")
        ctx.session.add(lone)
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    async with context(actor=SYSTEM, org=None):
        found = await m.Lone.find(lone.id)
        assert found is not None
        event.listen(database.engine.sync_engine, "before_cursor_execute", record)
        try:
            await found.delete()
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", record)
    assert len(statements) == 1 and statements[0].lstrip().upper().startswith("DELETE"), statements


async def test_a_foreign_parent_is_refused_before_any_action(database: Database, m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        acme, other = Organization(name="Acme", slug="acme"), Organization(name="Other", slug="other")
        ctx.session.add_all([acme, other])
    async with context(actor=SYSTEM, org=acme.id) as ctx:
        project = m.Project(name="p")
        ctx.session.add(project)
        await ctx.session.flush()
        task = m.Task(name="t", project_id=project.id)
        ctx.session.add(task)
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    with pytest.raises(PolicyDenied):
        async with context(actor=SYSTEM, org=other.id):
            event.listen(database.engine.sync_engine, "before_cursor_execute", record)
            try:
                await project.delete()
            finally:
                event.remove(database.engine.sync_engine, "before_cursor_execute", record)
    assert not [s for s in statements if s.lstrip().upper().startswith(("UPDATE", "DELETE"))], statements
    async with context(actor=SYSTEM, org=acme.id):
        kept = await m.Task.find(task.id)
        assert kept is not None and getattr(kept, "project_id") == project.id


def _emulated(database: Database) -> bool:
    return database.engine.dialect.name in on_delete.EMULATED_ON_DELETE


async def test_a_delete_refused_by_a_flush_check_leaves_loaded_children_unchanged(m: Shapes) -> None:
    """A delete refused by a later check of the same flush (here a reference to another organization's record)
    leaves the session as it was: no set_null child reads None, no edited cascade child is taken out."""
    async with context(actor=SYSTEM, org=None) as ctx:
        acme, other = Organization(name="Acme", slug="acme"), Organization(name="Other", slug="other")
        ctx.session.add_all([acme, other])
    async with context(actor=SYSTEM, org=other.id) as ctx:
        foreign = m.Project(name="q")
        ctx.session.add(foreign)
    async with context(actor=SYSTEM, org=acme.id) as ctx:
        project = m.Project(name="p")
        ctx.session.add(project)
        await ctx.session.flush()
        task, step = m.Task(name="t", project_id=project.id), m.Step(title="old", project_id=project.id)
        ctx.session.add_all([task, step])
    with pytest.raises(InvalidInput):  # the context's commit flushes the bad task again
        async with context(actor=SYSTEM, org=acme.id) as ctx:
            loaded_task, loaded_step = await m.Task.find(task.id), await m.Step.find(step.id)
            found = await m.Project.find(project.id)
            assert loaded_task is not None and loaded_step is not None and found is not None
            setattr(loaded_step, "title", "edited")
            ctx.session.add(m.Task(name="bad", project_id=foreign.id))
            with pytest.raises(InvalidInput, match="no OdbProject"):
                await found.delete()
            assert getattr(loaded_task, "project_id") == project.id
            assert loaded_step in ctx.session and getattr(loaded_step, "title") == "edited"


async def test_a_loaded_grandchild_under_an_unloaded_child_is_taken_out(database: Database, m: Shapes) -> None:
    if not _emulated(database):
        pytest.skip("the database runs the cascade: Bast fixes up only what it reaches through loaded instances")
    async with context(actor=SYSTEM, org=None) as ctx:
        top = m.Folder(name="top")
        ctx.session.add(top)
        await ctx.session.flush()
        sub = m.Folder(name="sub", parent_id=top.id)
        ctx.session.add(sub)
        await ctx.session.flush()
        deep = m.Doc(title="deep", folder_id=sub.id)
        ctx.session.add(deep)
    async with context(actor=SYSTEM, org=None) as ctx:
        loaded = await m.Doc.find(deep.id)
        found = await m.Folder.find(top.id)
        assert loaded is not None and found is not None
        await found.delete()
        assert loaded not in ctx.session


async def test_repointing_a_child_then_deleting_the_target_ends_with_none(m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        a, b = m.User(name="a"), m.User(name="b")
        ctx.session.add_all([a, b])
        await ctx.session.flush()
        doc = m.Doc(title="d", created_by_id=b.id)
        ctx.session.add(doc)
    async with context(actor=SYSTEM, org=None):
        loaded, target = await m.Doc.find(doc.id), await m.User.find(a.id)
        assert loaded is not None and target is not None
        setattr(loaded, "created_by_id", a.id)
        await target.delete()
        assert getattr(loaded, "created_by_id") is None
    async with context(actor=SYSTEM, org=None):
        stored = await m.Doc.find(doc.id)
        assert stored is not None and getattr(stored, "created_by_id") is None


async def test_a_new_child_flushed_with_the_delete_reads_none(m: Shapes) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        a = m.User(name="a")
        ctx.session.add(a)
    async with context(actor=SYSTEM, org=None) as ctx:
        target = await m.User.find(a.id)
        assert target is not None
        fresh = m.Doc(title="new", created_by_id=a.id)
        ctx.session.add(fresh)
        await target.delete()
        assert getattr(fresh, "created_by_id") is None
    async with context(actor=SYSTEM, org=None):
        stored = await m.Doc.find(fresh.id)
        assert stored is not None and getattr(stored, "created_by_id") is None
