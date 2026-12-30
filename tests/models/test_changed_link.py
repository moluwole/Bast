"""Changing a link whose record was loaded with `with_related` (17tnw2bvq8w): what is assigned is always written, and the
record a changed link had is forgotten, never shown for the new one."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import update

from bast import HasMany, SoftDelete, field, policy, run_action
from bast._context import Actor, context, system
from bast.crud import generate_crud
from bast.database import Database
from bast.errors import InvalidInput, RelationNotLoaded
from bast.models import registry
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")


class _Shop:
    """One organization's Home and Work, and a note in each: `at_home`, and `lost`, whose notebook is deleted."""

    Notebook: Any
    Note: Any
    org: int
    home: int
    work: int
    gone: int
    at_home: int
    lost: int

    def reading(self) -> Any:
        return context(actor=SYSTEM, org=self.org)

    async def note(self, note_id: int) -> Any:
        return await self.Note.where(id=note_id).with_related("notebook").first_or_fail()

    async def stored(self, note_id: int) -> tuple[int | None, str | None]:
        """The link as another context reads it: the id, and the name of the notebook."""
        async with self.reading():
            note = await self.note(note_id)
            return note.notebook_id, None if note.notebook is None else note.notebook.name

    async def relink(self, note_id: int, notebook_id: int) -> None:
        """Point the note at a deleted notebook, which a save refuses."""
        async with self.reading() as ctx:
            table = self.Note.__table__
            await ctx.session.execute(update(table).where(table.c.id == note_id).values(notebook_id=notebook_id))


@pytest.fixture
async def shop(database: Database) -> AsyncIterator[_Shop]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class ClNotebook(SoftDelete):
            name: str = field(max_length=50)
            notes: HasMany["ClNote"]

        class ClNote(SoftDelete):
            title: str = field(max_length=50)
            notebook: ClNotebook | None

            class Meta:
                expose = ["update"]

            async def _bast_soft_deleted(self, ctx: Any) -> None:  # a save that flips the flag runs in a savepoint
                return None

        registry.configure(features=frozenset(ALL_FEATURES))
        tables = [registry.metadata.tables[model.__bast__.table_name] for model in (ClNotebook, ClNote)]
        async with database.engine.begin() as connection:
            for table in tables:
                await connection.run_sync(table.create)
        try:
            found = _Shop()
            found.Notebook, found.Note = ClNotebook, ClNote
            async with context(actor=SYSTEM, org=None):
                org = Organization(name="One", slug="one")
                await org.save()
                found.org = org.id
            async with found.reading():
                made = [ClNotebook(name=name) for name in ("Home", "Work", "Gone")]
                for notebook in made:
                    await notebook.save()
                found.home, found.work, found.gone = [notebook.id for notebook in made]
                notes = [ClNote(title="a", notebook_id=found.home), ClNote(title="b", notebook_id=found.gone)]
                for note in notes:
                    await note.save()
                found.at_home, found.lost = [note.id for note in notes]
                await made[2].soft_delete()
            yield found
        finally:
            async with database.engine.begin() as connection:
                for table in reversed(tables):
                    await connection.run_sync(table.drop)


def forgotten(note: Any) -> bool:
    try:
        _ = note.notebook
    except RelationNotLoaded:
        return True
    return False


async def test_another_id_forgets_the_loaded_record(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.at_home)
        note.notebook_id = shop.work
        assert forgotten(note)
        await note.save()
        assert forgotten(note)
    assert await shop.stored(shop.at_home) == (shop.work, "Work")


async def test_the_same_id_keeps_the_loaded_record(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.at_home)
        note.notebook_id = shop.home
        assert note.notebook.name == "Home"
        await note.save()
        assert note.notebook.name == "Home"
    assert await shop.stored(shop.at_home) == (shop.home, "Home")


async def test_the_first_record_can_be_assigned_again(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.at_home)
        home = note.notebook
        note.notebook_id = shop.work
        await note.save()
        note.notebook = home
        await note.save()
        assert (note.notebook_id, note.notebook.name) == (shop.home, "Home")
    assert await shop.stored(shop.at_home) == (shop.home, "Home")


@pytest.mark.parametrize("through", ["notebook", "notebook_id"])
@pytest.mark.parametrize("which", ["at_home", "lost"])
async def test_none_always_clears_the_link(shop: _Shop, which: str, through: str) -> None:
    """`lost` reads None already, because its notebook is deleted; its link is there until it is cleared."""
    note_id = getattr(shop, which)
    async with shop.reading():
        note = await shop.note(note_id)
        assert (note.notebook is None) is (which == "lost") and note.notebook_id is not None
        setattr(note, through, None)
        await note.save()
        assert note.notebook_id is None
    assert await shop.stored(note_id) == (None, None)


@pytest.mark.parametrize("which", ["at_home", "lost"])
async def test_a_record_assigned_is_written(shop: _Shop, which: str) -> None:
    note_id = getattr(shop, which)
    async with shop.reading():
        note = await shop.note(note_id)
        note.notebook = await shop.Notebook.find_or_fail(shop.work)
        await note.save()
        assert (note.notebook_id, note.notebook.name) == (shop.work, "Work")
    assert await shop.stored(note_id) == (shop.work, "Work")


async def test_a_link_to_a_deleted_record_can_be_replaced_when_nothing_was_loaded(shop: _Shop) -> None:
    for name, stored in (("Work", (shop.work, "Work")), (None, (None, None))):
        async with shop.reading():
            [note] = await shop.Note.where(id=shop.lost).get()
            note.notebook = None if name is None else await shop.Notebook.where(name=name).first()
            await note.save()
        assert await shop.stored(shop.lost) == stored
        await shop.relink(shop.lost, shop.gone)


async def test_the_last_assignment_wins(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.lost)
        note.notebook = await shop.Notebook.find_or_fail(shop.work)
        note.notebook = None  # back to what it read, but not to what is stored
        await note.save()
    assert await shop.stored(shop.lost) == (None, None)
    async with shop.reading():
        note = await shop.note(shop.at_home)
        note.notebook = None
        note.notebook = await shop.Notebook.find_or_fail(shop.work)
        await note.save()
    assert await shop.stored(shop.at_home) == (shop.work, "Work")


async def test_an_id_and_a_record_that_disagree_are_still_refused(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.lost)
        note.notebook = await shop.Notebook.find_or_fail(shop.work)
        note.notebook_id = shop.home
        with pytest.raises(InvalidInput, match="notebook_id and notebook disagree"):
            await note.save()


async def test_a_save_that_changes_no_link_leaves_it(shop: _Shop) -> None:
    async with shop.reading():
        for note_id in (shop.at_home, shop.lost):
            note = await shop.note(note_id)
            note.title = "changed"
            await note.save()
    assert await shop.stored(shop.at_home) == (shop.home, "Home")
    assert await shop.stored(shop.lost) == (shop.gone, None)


async def test_a_refused_save_puts_the_link_back(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.at_home)
        note.notebook_id = 999_999
        with pytest.raises(InvalidInput):
            await note.save()
        assert (note.notebook_id, forgotten(note)) == (shop.home, True)


async def test_a_record_that_was_saved_with_its_parent_forgets_it_too(shop: _Shop) -> None:
    async with shop.reading():
        note = shop.Note(title="new", notebook=await shop.Notebook.find_or_fail(shop.home))
        await note.save()
        assert note.notebook.name == "Home"
        note.notebook_id = shop.work
        assert forgotten(note)
        await note.save()
    assert await shop.stored(note.id) == (shop.work, "Work")


async def test_a_link_changed_in_a_save_that_runs_a_hook(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.lost)
        note.notebook = None
        note.is_deleted = True
        await note.save()
    async with shop.reading():
        [note] = await shop.Note.where(id=shop.lost).only_deleted().get()
        assert note.notebook_id is None


async def test_update_forgets_the_record_of_each_link_it_changes(shop: _Shop) -> None:
    async with shop.reading():
        note, lost = await shop.note(shop.at_home), await shop.note(shop.lost)
        home = note.notebook
        assert await shop.Note.where(id=shop.at_home).update(notebook_id=shop.work) == 1
        assert (note.notebook_id, forgotten(note)) == (shop.work, True)
        assert lost.notebook is None  # not a row it wrote
        note.notebook = home
        await note.save()
        assert await shop.Note.where(id=shop.at_home).update(notebook_id=shop.home, title="t") == 1
        assert note.notebook.name == "Home"  # the same link
    assert await shop.stored(shop.at_home) == (shop.home, "Home")


async def test_a_generated_update_writes_a_link_a_policy_had_loaded(shop: _Shop) -> None:
    @policy("cl_notes.update")
    async def of_a_live_notebook(actor: Actor, record: Any) -> bool:  # pyright: ignore[reportUnusedFunction]
        [note] = await shop.Note.where(id=record.id).with_related("notebook").get()
        assert note is record  # a context has one instance of each record
        return True

    [spec] = generate_crud(shop.Note)
    actor = Actor(type="user", id="5", roles=frozenset())

    async def send(note_id: int, **sent: Any) -> Any:
        return await run_action(spec, {"cl_note_id": note_id, **sent}, actor=actor, organization_id=shop.org, via="internal")

    updated = await send(shop.at_home, notebook_id=shop.work)
    assert (updated.notebook_id, forgotten(updated)) == (shop.work, True)
    assert await shop.stored(shop.at_home) == (shop.work, "Work")
    kept = await send(shop.at_home, title="only the title")
    assert kept.notebook.name == "Work"
    await send(shop.lost, notebook_id=None)
    assert await shop.stored(shop.lost) == (None, None)


@pytest.mark.parametrize("assigned", [False, True])
async def test_an_update_after_a_savepoint_was_rolled_back(shop: _Shop, assigned: bool) -> None:
    """The rollback expires the notebook the note holds: the update must not read it again."""
    async with shop.reading() as ctx:
        note = await (shop.Note.find_or_fail(shop.at_home) if assigned else shop.note(shop.at_home))
        home = await shop.Notebook.find_or_fail(shop.home)
        if assigned:
            note.notebook = home
            await note.save()
        nested = await ctx.session.begin_nested()
        home.name = "rolled back"
        await home.save()
        await nested.rollback()
        assert await shop.Note.where(id=note.id).update(notebook_id=shop.work) == 1
        with pytest.raises(RelationNotLoaded):
            note.notebook  # noqa: B018
    assert await shop.stored(shop.at_home) == (shop.work, "Work")


async def test_a_link_cleared_and_then_set_by_its_id_is_the_id(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.lost)  # its notebook is deleted: None was loaded
        note.notebook = None
        note.notebook_id = shop.work
        await note.save()
        with pytest.raises(RelationNotLoaded):
            note.notebook  # noqa: B018
    assert await shop.stored(shop.lost) == (shop.work, "Work")


async def test_a_loaded_record_assigned_again_is_forgotten_when_the_id_changes(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.at_home)
        note.notebook = note.notebook  # changes nothing
        note.notebook_id = shop.work
        await note.save()
        with pytest.raises(RelationNotLoaded, match=r"ClNote\.notebook is no longer loaded"):
            note.notebook  # noqa: B018
    assert await shop.stored(shop.at_home) == (shop.work, "Work")


async def test_a_record_loaded_in_an_earlier_context_can_be_saved_in_another(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.at_home)
    note.title = "later"
    note.notebook.name = "never saved"
    async with shop.reading():
        home = await shop.Notebook.find_or_fail(shop.home)  # this context has a Home of its own
        await note.save()
        assert home.name == "Home"
        with pytest.raises(RelationNotLoaded):
            note.notebook  # noqa: B018
    async with shop.reading():
        assert (await shop.note(shop.at_home)).title == "later"
    assert await shop.stored(shop.at_home) == (shop.home, "Home")
    async with shop.reading():
        note = await shop.note(shop.at_home)
    async with shop.reading():
        await shop.Notebook.find_or_fail(shop.home)
        await note.delete()
    async with shop.reading():
        assert await shop.Note.where(id=shop.at_home).count() == 0


@pytest.mark.parametrize("assigned_first", [False, True])
async def test_a_deleted_link_is_emptied_when_its_record_read_none(shop: _Shop, assigned_first: bool) -> None:
    """`del note.notebook` writes what `note.notebook = None` does, also when the notebook is one the caller may not see."""
    async with shop.reading():
        note = await shop.note(shop.lost)
        assert (note.notebook, note.notebook_id) == (None, shop.gone)
        if assigned_first:
            note.notebook = await shop.Notebook.find_or_fail(shop.home)
        del note.notebook
        note.title = "c"
        await note.save()
        assert (note.notebook, note.notebook_id) == (None, None)
    assert await shop.stored(shop.lost) == (None, None)


async def test_an_id_set_after_a_deleted_link_is_written(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.lost)
        del note.notebook
        note.notebook_id = shop.work
        await note.save()
    assert await shop.stored(shop.lost) == (shop.work, "Work")


async def test_deleting_the_notebook_leaves_what_was_loaded(shop: _Shop) -> None:
    async with shop.reading():
        note = await shop.note(shop.at_home)
        await note.notebook.soft_delete()
        assert note.notebook.name == "Home"
    assert await shop.stored(shop.at_home) == (shop.home, None)
