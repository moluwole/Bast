"""Changing a link whose record was loaded with `with_related` (17tnw2bvq8w): what is assigned is always written, and the
record a changed link had is forgotten, never shown for the new one."""

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from sqlalchemy import update

from bast import HasMany, Model, SoftDelete, field, policy, run_action
from bast._context import Actor, context, system
from bast.crud import generate_crud
from bast.database import Database
from bast.errors import InvalidInput, RelationNotLoaded
from bast.models import registry
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")
CHECKED = pytest.mark.parametrize("shop", [True], ids=["organizations"], indirect=True)
"""For a refusal of the checks of a link, which run with the `organizations` feature only."""


class _Shop:
    """Home and Work, and two notes: `at_home`, and `lost`, whose notebook is deleted. All of one organization, or of none
    without the `organizations` feature (`org` is None)."""

    Notebook: Any
    Note: Any
    Page: Any
    org: int | None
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
def _mapped_again(database: Database) -> Iterator[None]:
    """After `shop`, map the models as `database` made their tables: it drops only the tables of mapped models, and `shop`
    unmaps them all when it leaves out a feature."""
    yield
    registry.configure(features=frozenset(ALL_FEATURES))


@pytest.fixture(params=[True, False], ids=["organizations", "no organizations"])
async def shop(database: Database, _mapped_again: None, request: pytest.FixtureRequest) -> AsyncIterator[_Shop]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class ClNotebook(SoftDelete):
            name: str = field(max_length=50)
            notes: HasMany["ClNote"]

        class ClNote(SoftDelete):
            title: str = field(max_length=50)
            notebook: ClNotebook | None
            above: "ClNote | None"

            class Meta:
                expose = ["update"]

            async def _bast_soft_deleted(self, ctx: Any) -> None:  # a save that flips the flag runs in a savepoint
                return None

            async def _bast_restored(self, ctx: Any) -> None:
                return None

        class ClPage(Model):
            notebook: ClNotebook

        registry.configure(features=frozenset(ALL_FEATURES) - (set() if request.param else {"organizations"}))
        tables = [registry.metadata.tables[model.__bast__.table_name] for model in (ClNotebook, ClNote, ClPage)]
        async with database.engine.begin() as connection:
            for table in tables:
                await connection.run_sync(table.create)
        try:
            found = _Shop()
            found.Notebook, found.Note, found.Page = ClNotebook, ClNote, ClPage
            found.org = None
            if request.param:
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


@CHECKED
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


@CHECKED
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


async def test_a_link_is_deleted_when_a_link_to_the_same_model_changes(shop: _Shop) -> None:
    """SQLAlchemy then saves row by row, and by itself would skip the deletion and keep the id."""
    async with shop.reading():
        note = await shop.note(shop.at_home)
        note.above = await shop.Note.find_or_fail(shop.lost)
        del note.notebook
        await note.save()
        assert (note.notebook_id, note.above_id) == (None, shop.lost)
    assert await shop.stored(shop.at_home) == (None, None)


def clear(note: Any, how: str) -> None:
    if how == "del":
        del note.notebook
    else:
        note.notebook = None


async def to_clear(shop: _Shop, record: str) -> Any:
    """A note whose notebook is loaded and visible, one the call may not see (it reads None), or not loaded."""
    if record == "not loaded":
        return await shop.Note.find_or_fail(shop.at_home)
    return await shop.note(shop.at_home if record == "visible" else shop.lost)


HOW = pytest.mark.parametrize("how", ["none", "del"])
RECORD = pytest.mark.parametrize("record", ["visible", "not visible", "not loaded"])
SELF_LINK = pytest.mark.parametrize("self_link", [False, True], ids=["", "self-link"])
"""With a link to the row's own model that changes in the same save, SQLAlchemy saves row by row."""


@SELF_LINK
@RECORD
@HOW
async def test_an_id_set_after_the_link_is_cleared_wins(shop: _Shop, how: str, record: str, self_link: bool) -> None:
    async with shop.reading():
        note = await to_clear(shop, record)
        other = await shop.Note.find_or_fail(shop.lost if note.id == shop.at_home else shop.at_home)
        clear(note, how)
        note.notebook_id = shop.work
        if self_link:
            note.above = other
        assert forgotten(note)
        await note.save()
        assert note.notebook_id == shop.work
        assert forgotten(note)
    assert await shop.stored(note.id) == (shop.work, "Work")


@SELF_LINK
@RECORD
@HOW
async def test_a_link_cleared_after_its_id_is_set_is_empty(shop: _Shop, how: str, record: str, self_link: bool) -> None:
    async with shop.reading():
        note = await to_clear(shop, record)
        other = await shop.Note.find_or_fail(shop.lost if note.id == shop.at_home else shop.at_home)
        note.notebook_id = shop.work
        if self_link:
            note.above = other
        clear(note, how)
        await note.save()
        assert note.notebook_id is None
    assert await shop.stored(note.id) == (None, None)


@HOW
async def test_the_same_id_set_after_the_link_is_cleared_keeps_it(shop: _Shop, how: str) -> None:
    async with shop.reading():
        note = await shop.note(shop.at_home)
        clear(note, how)
        note.notebook_id = shop.home
        note.title = "c"
        await note.save()
    assert await shop.stored(shop.at_home) == (shop.home, "Home")


@HOW
async def test_a_cleared_link_whose_id_is_set_to_none_is_empty(shop: _Shop, how: str) -> None:
    async with shop.reading():
        note = await shop.note(shop.at_home)
        clear(note, how)
        note.notebook_id = None
        await note.save()
        assert (note.notebook, note.notebook_id) == (None, None)
    assert await shop.stored(shop.at_home) == (None, None)


async def test_a_new_record_takes_the_last_of_none_and_an_id(shop: _Shop) -> None:
    async with shop.reading():
        kept = shop.Note(title="new", notebook=None, notebook_id=shop.work)
        emptied = shop.Note(title="new", notebook_id=shop.work, notebook=None)
        await kept.save()
        await emptied.save()
    assert await shop.stored(kept.id) == (shop.work, "Work")
    assert await shop.stored(emptied.id) == (None, None)


@HOW
async def test_a_required_link_is_not_cleared(shop: _Shop, how: str) -> None:
    """The save is refused before the database is asked, so the context goes on."""
    async with shop.reading():
        page = shop.Page(notebook_id=shop.home)
        await page.save()
        page = await shop.Page.where(id=page.id).with_related("notebook").first_or_fail()
        clear(page, how)
        with pytest.raises(InvalidInput, match="invalid value: notebook_id"):
            await page.save()
        assert (await shop.Page.find_or_fail(page.id)).notebook_id == shop.home


@pytest.mark.parametrize("cleared", ["last", "first"])
@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("flip", ["soft_delete", "restore", "none"])
@RECORD
@HOW
async def test_the_last_assignment_wins_in_a_save_that_runs_a_hook(
    shop: _Shop, how: str, record: str, flip: str, expired: bool, cleared: str
) -> None:
    """Such a save sets the row's changes aside and puts them back. `none`: the flag is set to what the row already has."""
    async with shop.reading() as ctx:
        note = await to_clear(shop, record)
        if flip != "soft_delete":
            await note.soft_delete()
            if record != "not loaded":
                query = shop.Note.where(id=note.id).only_deleted().with_related("notebook")
                note = await query.first_or_fail()
        if expired:
            ctx.session.expire(note, ["notebook_id"])
        if flip == "none":
            ctx.session.expire(note, ["is_deleted"])
        if cleared == "last":
            note.notebook_id = shop.work
        clear(note, how)
        if cleared == "first":
            note.notebook_id = shop.work
        note.is_deleted = flip != "restore"
        await note.save()
    async with shop.reading():
        [note] = await shop.Note.where(id=note.id).with_deleted().get()
        assert note.is_deleted == (flip != "restore")
        assert note.notebook_id == (None if cleared == "last" else shop.work)
