"""A record saved in a later context than it was read in (17tnw2bvq8w): what `with_related` loaded with it is forgotten, and
what the app assigned to it goes along, as it always did."""

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from bast import HasMany, Model, field
from bast._context import context, system
from bast.database import Database
from bast.errors import RelationNotLoaded
from bast.models import registry
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug, slug=slug)
        await org.save()
        return org.id


class _Library:
    """A room holds shelves, a shelf holds books; and a notice, a global record, names a shelf. One of each is stored."""

    Room: Any
    Shelf: Any
    Book: Any
    Notice: Any
    org: int
    other: int

    def reading(self, org: int | None = None) -> Any:
        return context(actor=SYSTEM, org=org or self.org)

    async def one(self, model: Any, *loaded: str) -> Any:
        query = model.query()
        return await (query.with_related(*loaded) if loaded else query).first_or_fail()

    async def named(self, model: Any) -> str:
        """The name stored for the one record of `model`, as a context of its own reads it."""
        async with self.reading():
            return (await self.one(model)).name


@pytest.fixture
async def library(database: Database) -> AsyncIterator[_Library]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class LcRoom(Model):
            name: str = field(max_length=50)

        class LcShelf(Model):
            name: str = field(max_length=50)
            room: LcRoom | None
            books: HasMany["LcBook"]

        class LcBook(Model):
            name: str = field(max_length=50)
            shelf: LcShelf | None

        class LcNotice(Model):
            name: str = field(max_length=50)
            shelf: LcShelf | None

            class Meta:
                global_model = True

        registry.configure(features=frozenset(ALL_FEATURES))
        models = (LcRoom, LcShelf, LcBook, LcNotice)
        tables = [registry.metadata.tables[model.__bast__.table_name] for model in models]
        async with database.engine.begin() as connection:
            await connection.run_sync(lambda sync: registry.metadata.create_all(sync, tables=tables))
        try:
            library = _Library()
            library.Room, library.Shelf, library.Book, library.Notice = models
            library.org, library.other = await make_org("one"), await make_org("two")
            async with library.reading():
                room = LcRoom(name="room")
                await room.save()
                shelf = LcShelf(name="shelf", room_id=room.id)
                await shelf.save()
                await LcBook(name="book", shelf_id=shelf.id).save()
                await LcNotice(name="notice", shelf_id=shelf.id).save()
            yield library
        finally:
            async with database.engine.begin() as connection:
                await connection.run_sync(lambda sync: registry.metadata.drop_all(sync, tables=tables))


# --- assigned by the app: as before `with_related` -----------------------------------------------


async def test_a_record_assigned_and_not_saved_yet_is_saved_with_its_holder(library: _Library) -> None:
    async with library.reading():
        book, shelf = await library.one(library.Book), await library.one(library.Shelf)
    shelf.name = "edited"
    book.shelf = shelf
    async with library.reading():
        await book.save()
        assert book.shelf is shelf
    assert await library.named(library.Shelf) == "edited"


async def test_a_record_assigned_saved_and_then_replaced_still_goes_along(library: _Library) -> None:
    async with library.reading():
        book, second = await library.one(library.Book), library.Shelf(name="second")
        book.shelf = second
        await book.save()
    second.name = "edited"
    book.shelf = library.Shelf(name="third")
    async with library.reading():
        await book.save()
    async with library.reading():
        assert await library.Shelf.where(name="edited").count() == 1


async def test_a_new_record_assigned_is_created_with_its_holder(library: _Library) -> None:
    async with library.reading():
        book = await library.one(library.Book)
    book.shelf = library.Shelf(name="new")
    async with library.reading():
        await book.save()
    async with library.reading():
        assert (await (await library.one(library.Book)).related("shelf")).name == "new"


async def test_a_record_assigned_and_saved_stays_with_its_holder(library: _Library) -> None:
    async with library.reading():
        book = await library.one(library.Book)
        book.shelf = await library.one(library.Shelf)
        await book.save()
    book.shelf.name = "edited"
    async with library.reading():
        await book.save()
        assert book.shelf.name == "edited"
    assert await library.named(library.Shelf) == "edited"


# --- loaded by `with_related`: forgotten ---------------------------------------------------------


async def _saved(library: _Library, shelf: Any) -> None:
    await shelf.save()


async def _saved_twice(library: _Library, shelf: Any) -> None:
    await shelf.save()
    shelf.name = "saved again"
    await shelf.save()


async def _on_a_new_record(library: _Library, shelf: Any) -> None:
    await library.Book(name="new", shelf=shelf).save()


async def _on_a_stored_record(library: _Library, shelf: Any) -> None:
    book = await library.one(library.Book)
    book.shelf = shelf
    await book.save()


async def _on_a_record_saved_twice(library: _Library, shelf: Any) -> None:
    book = library.Book(name="new", shelf=shelf)
    await book.save()
    book.name = "again"
    await book.save()


@pytest.mark.parametrize("holds_its_own", [False, True])
@pytest.mark.parametrize("join", [_saved, _saved_twice, _on_a_new_record, _on_a_stored_record, _on_a_record_saved_twice])
async def test_what_was_loaded_is_forgotten_and_never_written(
    library: _Library, join: Callable[[_Library, Any], Any], holds_its_own: bool
) -> None:
    async with library.reading():
        shelf = await library.one(library.Shelf, "room", "books")
    shelf.name = "edited"
    shelf.room.name = shelf.books[0].name = "never saved"
    link = shelf.room_id
    async with library.reading():
        own = [await library.one(model) for model in (library.Room, library.Book)] if holds_its_own else []
        await join(library, shelf)
        assert [record.name for record in own if record.name == "never saved"] == []
        for name in ("room", "books"):
            with pytest.raises(RelationNotLoaded, match=rf'LcShelf\.{name} is no longer loaded.* again .*related\("{name}"\)'):
                getattr(shelf, name)
        assert shelf.room_id == link
        assert (await shelf.related("room")).name == "room"
    async with library.reading():
        stored = await library.one(library.Shelf, "room")
        assert (stored.name, stored.room_id, stored.room.name) == (shelf.name, link, "room")
        assert await library.Book.where(name="never saved").count() == 0


@pytest.mark.parametrize("holds_its_own", [False, True])
@pytest.mark.parametrize("to", ["new", None])
async def test_a_link_assigned_over_a_loaded_record_is_written_without_it(
    library: _Library, to: str | None, holds_its_own: bool
) -> None:
    async with library.reading():
        book = await library.one(library.Book, "shelf.room")
    old = book.shelf
    old.name = old.room.name = "never saved"
    book.shelf = None if to is None else library.Shelf(name=to)
    async with library.reading():
        own = [await library.one(model) for model in (library.Shelf, library.Room)] if holds_its_own else []
        await book.save()
        assert [record.name for record in own] == (["shelf", "room"] if holds_its_own else [])
        assert (book.shelf and book.shelf.name) == to
    async with library.reading():
        stored = await library.one(library.Book, "shelf")
        assert (stored.shelf and stored.shelf.name) == to
        assert await library.Shelf.where(name="never saved").count() == await library.Room.where(name="never saved").count() == 0


async def test_this_contexts_own_copy_can_be_assigned_over_the_loaded_one(library: _Library) -> None:
    async with library.reading():
        book = await library.one(library.Book, "shelf")
    book.shelf.name = "never saved"
    async with library.reading():
        own = await library.one(library.Shelf)
        book.shelf, book.name = own, "edited"
        await book.save()
        assert book.shelf is own
    async with library.reading():
        stored = await library.one(library.Book, "shelf")
        assert (stored.name, stored.shelf.name) == ("edited", "shelf")


async def test_a_record_assigned_in_place_of_a_loaded_one_stays_once_saved(library: _Library) -> None:
    async with library.reading():
        book = await library.one(library.Book, "shelf")
        book.shelf = library.Shelf(name="new")
        await book.save()
    async with library.reading():
        await book.save()
        assert book.shelf.name == "new"  # assigned, not loaded


@pytest.mark.parametrize("found", ["shelf", "None"])
async def test_what_was_loaded_and_then_assigned_again_is_the_apps(library: _Library, found: str) -> None:
    async with library.reading():
        if found == "None":
            await library.Book.query().update(shelf_id=None)
        book = await library.one(library.Book, "shelf")
        book.shelf = held = book.shelf
        await book.save()
    async with library.reading():
        book.name = "later"
        await book.save()
        assert book.shelf is held
        assert (held is None) == (found == "None")


@pytest.mark.parametrize("change", ["name", "id"])
async def test_a_record_assigned_after_one_was_forgotten_is_no_new_change(library: _Library, change: str) -> None:
    async with library.reading():
        first = (await library.one(library.Shelf)).id
        second, third = library.Shelf(name="second"), library.Shelf(name="third")
        await second.save()
        await third.save()
        book = await library.one(library.Book, "shelf")
        book.shelf_id = second.id  # forgets the first
        await book.save()
        book.shelf = third
        await book.save()
    async with library.reading() as ctx:
        ctx.session.add(book)
        assert not ctx.session.is_modified(book)
        if change == "id":
            book.shelf_id = first
        else:
            book.name = "only the name"
        await book.save()  # not refused: the shelf assigned before is no change of this save
    async with library.reading():
        assert (await library.one(library.Book)).shelf_id == (first if change == "id" else third.id)


async def test_a_record_assigned_over_a_loaded_one_goes_along_when_replaced(library: _Library) -> None:
    async with library.reading():
        book, second = await library.one(library.Book, "shelf"), library.Shelf(name="second")
        book.shelf = second
        await book.save()
    second.name = "edited"
    book.shelf = library.Shelf(name="third")
    async with library.reading():
        await book.save()
    async with library.reading():
        assert await library.Shelf.where(name="edited").count() == 1  # as when nothing was loaded


async def test_a_record_carried_to_another_organization_shows_nothing_of_the_first(library: _Library) -> None:
    async with library.reading():
        notice = await library.one(library.Notice, "shelf")
        assert notice.shelf.name == "shelf"
    async with library.reading(library.other):
        await notice.save()
        for found in (notice, await library.one(library.Notice)):
            with pytest.raises(RelationNotLoaded):
                found.shelf  # noqa: B018
        assert (await library.one(library.Notice, "shelf")).shelf is None


async def test_what_was_forgotten_can_be_loaded_again(library: _Library) -> None:
    async with library.reading():
        shelf = await library.one(library.Shelf, "room", "books")
    async with library.reading():
        await shelf.save()
        again = await library.one(library.Shelf, "room", "books")
        assert again is shelf
        assert (shelf.room.name, [book.name for book in shelf.books]) == ("room", ["book"])


# --- the link itself is never lost ---------------------------------------------------------------


@pytest.mark.parametrize("relations", [(), ("shelf",)])
@pytest.mark.parametrize("change", ["nothing", "id between", "id at once", "update", "id later", "None later", "record later"])
async def test_a_link_survives_saves_in_later_contexts(library: _Library, change: str, relations: tuple[str, ...]) -> None:
    """The same links are stored whether the shelf was loaded or not, in each of three later contexts."""
    async with library.reading():
        shelf = library.Shelf(name="second")
        await shelf.save()
        second, first = shelf.id, (await library.one(library.Shelf)).id
        book = await library.Book.query().with_related(*relations).first_or_fail() if relations else await library.one(library.Book)
        if change == "id at once":
            book.shelf_id = second
            await book.save()
        elif change == "update":
            await library.Book.where(id=book.id).update(shelf_id=second)
    if change == "id between":
        book.shelf_id = second
    expected = first if change in ("nothing", "id later", "None later", "record later") else second
    for number in range(3):
        async with library.reading():
            book.name = f"save {number}"
            if number == 1 and change == "id later":
                book.shelf_id = expected = second
            elif number == 1 and change == "None later":
                book.shelf = expected = None
            elif number == 1 and change == "record later":
                book.shelf, expected = await library.Shelf.find_or_fail(second), second
            await book.save()
        async with library.reading():
            stored = await library.one(library.Book)
            assert (stored.name, stored.shelf_id, book.shelf_id) == (f"save {number}", expected, expected)


async def test_a_new_record_whose_context_failed_can_be_saved_in_the_next(library: _Library) -> None:
    async with library.reading():
        link = (await library.one(library.Shelf)).id
    book = library.Book(name="retried", shelf_id=link)
    with pytest.raises(ZeroDivisionError):
        async with library.reading():
            await book.save()
            loaded = await library.Book.where(name="retried").with_related("shelf").first_or_fail()
            assert loaded is book
            book.shelf.name = "never saved"
            raise ZeroDivisionError
    async with library.reading():
        own = await library.one(library.Shelf)
        await book.save()
        assert own.name == "shelf"
    async with library.reading():
        stored = await library.Book.where(name="retried").with_related("shelf").first_or_fail()
        assert (stored.shelf_id, stored.shelf.name) == (link, "shelf")


async def test_a_record_kept_after_its_context_still_reads_what_it_loaded(library: _Library) -> None:
    async with library.reading():
        shelf = await library.one(library.Shelf, "room")
        await shelf.save()  # of this context: it joins no other
    async with library.reading():
        assert shelf.room.name == "room"
