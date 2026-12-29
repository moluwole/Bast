"""`Query.with_related("shelf", "pages.words_of")` (17tnw2bvq8w): related records for a whole list, in a fixed number of
statements, read as a query of the related model reads them. Changing a loaded link is in `test_changed_link.py`."""

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import update

from bast import HasMany, Model, SoftDelete, field
from bast._context import ANONYMOUS, Actor, context, open_context, system
from bast._missing_organization import MissingOrganization
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, RelationNotLoaded, Unauthenticated
from bast.models import registry
from bast.models.aggregate import Count
from bast.organizations import Organization
from bast.policies import scope
from bast.settings import Settings
from tests.conftest import ALL_FEATURES
from tests.support.caller_counts import count_request_queries
from tests.support.related_reads import items_of, last_sku_and_count, skus_of
from tests.support.shop_models import Customer, Order, OrderItem

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")
ADA = Actor(type="user", id="5", roles=frozenset())


class _Models:
    """The models of one test, by name."""

    Shelf: Any
    Book: Any
    Page: Any
    Person: Any
    Seat: Any
    Desk: Any
    Notice: Any
    HasSeats: Any


@pytest.fixture
def m() -> Iterator[_Models]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class WrPerson(Model):
            name: str = field(max_length=50)
            seats: HasMany["WrSeat"]

            class Meta:
                global_model = True

        class WrSeat(Model):  # a global model whose rows belong to an organization, as Membership's do
            organization: Organization
            person: WrPerson
            desks: HasMany["WrDesk"]

            class Meta:
                global_model = True

        class WrDesk(Model):
            seat: WrSeat
            label: str = field(max_length=50)

        class WrShelf(SoftDelete):
            name: str = field(max_length=50)
            parent: "WrShelf | None"
            children: HasMany["WrShelf"]
            books: HasMany["WrBook"]

        class WrBook(SoftDelete):
            title: str = field(max_length=50)
            shelf: WrShelf | None
            pages: HasMany["WrPage"]

        class WrPage(Model):
            book: WrBook
            words: int = 0

        class WrNotice(Model):
            shelf: WrShelf | None
            seat: WrSeat | None

            class Meta:
                global_model = True

        class WrHasSeats(Model, abstract=True):  # what an app adds to Organization
            seats: HasMany["WrSeat"]

        registry.configure(features=frozenset(ALL_FEATURES))
        found = _Models()
        found.Shelf, found.Book, found.Page = WrShelf, WrBook, WrPage
        found.Person, found.Seat, found.Desk = WrPerson, WrSeat, WrDesk
        found.Notice, found.HasSeats = WrNotice, WrHasSeats
        yield found


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def add(model: Any, org: int | None, **values: Any) -> int:
    async with context(actor=SYSTEM, org=org):
        record = model(**values)
        await record.save()
        return record.id


async def set_raw(model: Any, record_id: int, **values: Any) -> None:
    """Write past every check, as raw SQL or an old import could have."""
    async with context(actor=SYSTEM, org=None) as ctx:
        table = model.__table__
        await ctx.session.execute(update(table).where(table.c.id == record_id).values(**values))


async def shelves(m: _Models, org: int) -> tuple[int, int]:
    """Home (books a, b, c) and Work (book d); book e is on no shelf."""
    home, work = [await add(m.Shelf, org, name=name) for name in ("Home", "Work")]
    for title, shelf in (("a", home), ("b", home), ("c", home), ("d", work), ("e", None)):
        await add(m.Book, org, title=title, shelf_id=shelf)
    return home, work


def shelf_name(book: Any) -> str | None:
    return None if book.shelf is None else book.shelf.name


def shelf_names(books: list[Any]) -> list[str | None]:
    return [shelf_name(book) for book in books]


def titles(shelf: Any) -> str:
    return "".join(book.title for book in shelf.books)


# --- what it loads ------------------------------------------------------------------------------


async def test_a_belongs_to_is_loaded_for_the_whole_list_in_one_statement(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await shelves(m, org)
    async with context(actor=SYSTEM, org=org):
        with count_request_queries(database.engine) as counts:
            books = await m.Book.query().order_by("title").with_related("shelf").get()
        assert counts.statements == 2
        assert shelf_names(books) == ["Home", "Home", "Home", "Work", None]
        assert books[0].shelf is books[1].shelf  # one record, as every query of a context gives


async def test_a_has_many_is_loaded_for_the_whole_list_in_one_statement(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await shelves(m, org)
    await add(m.Shelf, org, name="Empty")
    async with context(actor=SYSTEM, org=org):
        with count_request_queries(database.engine) as counts:
            found = await m.Shelf.query().order_by("id").with_related("books").get()
        assert counts.statements == 2
        assert [titles(shelf) for shelf in found] == ["abc", "d", ""]


async def test_a_dot_loads_the_next_relation(m: _Models, database: Database) -> None:
    org = await make_org("one")
    home, _ = await shelves(m, org)
    root = await add(m.Shelf, org, name="Root")
    await set_raw(m.Shelf, home, parent_id=root)
    async with context(actor=SYSTEM, org=org):
        a = await m.Book.where(title="a").first_or_fail()
        await m.Page(book_id=a.id, words=7).save()
    async with context(actor=SYSTEM, org=org):
        with count_request_queries(database.engine) as counts:
            books = await m.Book.query().order_by("title").with_related("shelf.parent", "shelf", "pages").get()
        assert counts.statements == 4  # books, shelves (once), their parents, pages
        assert books[0].shelf.parent.name == "Root"
        assert books[3].shelf.parent is None
        assert [page.words for page in books[0].pages] == [7]
        found = await m.Shelf.where(name="Home").with_related("books.pages").first_or_fail()
        assert [[page.words for page in book.pages] for book in found.books] == [[7], [], []]


async def test_a_step_with_no_record_stops_there(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await add(m.Book, org, title="alone")
    async with context(actor=SYSTEM, org=org):
        with count_request_queries(database.engine) as counts:
            [book] = await m.Book.query().with_related("shelf.parent").get()
        assert (book.shelf, counts.statements) == (None, 1)
        with count_request_queries(database.engine) as counts:
            assert await m.Book.where(title="none").with_related("shelf", "pages").get() == []
        assert counts.statements == 1


async def test_a_model_linked_to_itself(m: _Models, database: Database) -> None:
    org = await make_org("one")
    root = await add(m.Shelf, org, name="root")
    child = await add(m.Shelf, org, name="child", parent_id=root)
    await add(m.Shelf, org, name="grandchild", parent_id=child)
    async with context(actor=SYSTEM, org=org):
        found = await m.Shelf.query().order_by("id").with_related("parent.parent", "children").get()
        assert [None if shelf.parent is None else shelf.parent.name for shelf in found] == [None, "root", "child"]
        assert found[2].parent.parent.name == "root"
        assert [[inner.name for inner in shelf.children] for shelf in found] == [["child"], ["grandchild"], []]


async def test_every_way_to_read_records_loads_them(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await shelves(m, org)
    query = m.Book.query().order_by("title").with_related("shelf")
    async with context(actor=SYSTEM, org=org):
        assert (await query.first()).shelf.name == "Home"
        assert (await query.where(title="d").first_or_fail()).shelf.name == "Work"
        assert await query.where(title="none").first() is None
        assert await query.count() == 5
    async with context(actor=SYSTEM, org=org):
        first = await query.paginate(first=3)
        second = await query.paginate(first=3, after=first.next_cursor)
        assert shelf_names([*first.items, *second.items]) == ["Home", "Home", "Home", "Work", None]
    async with context(actor=SYSTEM, org=org):
        with count_request_queries(database.engine) as counts:
            page = await query.page(2, 3)
        assert counts.statements == 3  # the count, the page, the shelves
        assert page.map(shelf_name).items == ["Work", None]


async def test_it_reads_beside_filters_related_sorts_and_locks(m: _Models, database: Database) -> None:
    from bast import Related

    org = await make_org("one")
    await shelves(m, org)
    on_a_shelf = m.Book.where(shelf=m.Shelf.query()).with_related("shelf")
    async with context(actor=SYSTEM, org=org):
        books = await on_a_shelf.order_by(-Related("shelf", "name"), "title").get()
        assert shelf_names(books) == ["Work", "Home", "Home", "Home"]
        locked = await on_a_shelf.order_by("title").for_update().get()  # refreshed, and loaded again
        assert shelf_names(locked) == ["Home", "Home", "Home", "Work"]


async def test_the_number_of_statements_does_not_grow_with_a_page(m: _Models, database: Database) -> None:
    org = await make_org("one")
    for n in range(12):
        shelf = await add(m.Shelf, org, name=str(n))
        await add(m.Book, org, title=str(n), shelf_id=shelf)
    query = m.Book.query().with_related("shelf.books")
    async with context(actor=SYSTEM, org=org):
        for size in (2, 12):
            with count_request_queries(database.engine) as counts:
                await query.paginate(first=size)
            assert counts.statements == 3


async def test_a_has_many_holds_at_most_the_largest_page_for_each_parent(
    m: _Models, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await make_org("one")
    await shelves(m, org)
    monkeypatch.setattr("bast.models.persistence.get_settings", lambda: Settings(max_page_size=2))
    async with context(actor=SYSTEM, org=org):
        found = await m.Shelf.query().order_by("id").with_related("books").get()
        assert [titles(shelf) for shelf in found] == ["ab", "d"]  # the first by id, for each shelf


async def test_calls_add_up_and_a_query_is_never_changed(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await shelves(m, org)
    base = m.Book.query().order_by("title").with_related("shelf")
    more = base.with_related("pages").with_related("shelf", "pages")
    async with context(actor=SYSTEM, org=org):
        with count_request_queries(database.engine) as counts:
            [book, *_] = await more.get()
        assert counts.statements == 3  # each relation once
        assert (book.shelf.name, list(book.pages)) == ("Home", [])
    async with context(actor=SYSTEM, org=org):
        [book, *_] = await base.get()
        with pytest.raises(RelationNotLoaded):
            _ = book.pages


async def test_a_relation_that_was_not_asked_for_still_raises(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await shelves(m, org)
    async with context(actor=SYSTEM, org=org):
        [book, *_] = await m.Book.query().order_by("title").with_related("shelf").get()
        with pytest.raises(RelationNotLoaded, match=r'related\("pages"\).*with_related\("pages"\)'):
            _ = book.pages
        with pytest.raises(RelationNotLoaded):
            _ = book.shelf.parent


async def test_loaded_records_stay_readable_after_the_context(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await shelves(m, org)
    async with context(actor=SYSTEM, org=org):
        books = await m.Book.query().order_by("title").with_related("shelf").get()
    assert shelf_names(books)[:1] == ["Home"]


async def test_what_the_api_sends_does_not_change(m: _Models, database: Database) -> None:
    from bast.serialization import to_jsonable

    org = await make_org("one")
    await shelves(m, org)
    async with context(actor=SYSTEM, org=org):
        plain = to_jsonable(await m.Book.where(title="a").first_or_fail())
    async with context(actor=SYSTEM, org=org):
        loaded = to_jsonable(await m.Book.where(title="a").with_related("shelf", "pages").first_or_fail())
    assert loaded == plain


async def test_a_loaded_list_reads_as_a_sequence_of_its_model(database: Database) -> None:
    """What a type checker makes of it is checked by Pyright, in tests/support/related_reads.py."""
    org = await make_org("one")
    customer = await add(Customer, org, name="Ada", email="ada@example.com")
    order_id = await add(Order, org, customer_id=customer, total=Decimal("2"))
    for sku in ("x", "y"):
        await add(OrderItem, org, order_id=order_id, sku=sku, quantity=1, unit_price=Decimal("1"))
    async with context(actor=SYSTEM, org=org):
        [order] = await Order.query().with_related("items", "customer").get()
    assert (skus_of(order), last_sku_and_count(order), order.customer.name) == (["x", "y"], ("y", 2), "Ada")
    assert [type(item) for item in items_of(order)] == [OrderItem, OrderItem]


@pytest.mark.parametrize("then", ["with_deleted", "alive", "only_deleted", "for_update"])
async def test_what_follows_on_the_query_keeps_the_relations(m: _Models, database: Database, then: str) -> None:
    one = await make_org("one")
    home, _ = await shelves(m, one)
    async with context(actor=SYSTEM, org=one):
        if then == "only_deleted":
            await (await m.Shelf.find_or_fail(home)).soft_delete()
        [shelf] = await getattr(m.Shelf.where(id=home).with_related("books"), then)().get()
        assert titles(shelf) == "abc"


# --- what it never shows ------------------------------------------------------------------------


async def test_a_related_record_the_caller_may_not_see_is_not_there(m: _Models, database: Database) -> None:
    one, two = await make_org("one"), await make_org("two")
    _, work = await shelves(m, one)
    foreign = await add(m.Shelf, two, name="secret plan")
    query = m.Book.query().order_by("title").with_related("shelf")
    async with context(actor=SYSTEM, org=one):
        [first] = await m.Book.where(title="a").get()
    await set_raw(m.Book, first.id, shelf_id=foreign)  # past the save check
    async with context(actor=SYSTEM, org=one):
        assert shelf_names(await query.get()) == [None, "Home", "Home", "Work", None]
        found = await m.Shelf.query().order_by("id").with_related("books").get()
        assert [titles(shelf) for shelf in found] == ["bc", "d"]
    async with context(actor=SYSTEM, org=two):  # and the foreign shelf shows no book of the first organization
        [secret] = await m.Shelf.query().with_related("books").get()
        assert list(secret.books) == []
    await set_raw(m.Shelf, work, is_deleted=True)
    async with context(actor=SYSTEM, org=one):
        books = await query.get()
        assert shelf_names(books) == [None, "Home", "Home", None, None]
        assert books[3].shelf_id == work  # the link itself is still there


async def test_deleted_records_are_left_out_of_a_has_many(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await shelves(m, org)
    async with context(actor=SYSTEM, org=org):
        await (await m.Book.where(title="b").first_or_fail()).soft_delete()
    async with context(actor=SYSTEM, org=org):
        found = await m.Shelf.query().order_by("id").with_related("books").get()
        assert [titles(shelf) for shelf in found] == ["ac", "d"]
        with_them = await m.Shelf.query().with_deleted().order_by("id").with_related("books").get()
        assert titles(with_them[0]) == "ac"  # with_deleted() is about the shelves


async def test_a_policy_scope_on_each_related_model_applies(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await shelves(m, org)

    @scope(m.Shelf)
    def not_home(actor: Actor, query: Any) -> Any:  # pyright: ignore[reportUnusedFunction]
        return query.where(name="Work")

    async with context(actor=ADA, org=org):
        books = await m.Book.query().order_by("title").with_related("shelf.books").get()
        assert shelf_names(books) == [None, None, None, "Work", None]
        assert titles(books[3].shelf) == "d"


async def test_a_doors_call_that_names_no_organization_is_refused_whatever_is_there(m: _Models, database: Database) -> None:
    """The model asked for is global; the related one belongs to organizations. An empty list tells as little as a full
    one."""
    query = m.Notice.query().with_related("shelf")

    async def at_a_door(read: Any) -> None:
        with pytest.raises(Unauthenticated):
            async with open_context(
                actor=ANONYMOUS, org=None, via="rest", label="test", defer_events=False, read_only=True, audit_writes=False,
                missing_organization=MissingOrganization("rest"),
            ):
                await read()

    for _ in range(2):
        for read in (query.get, query.first, query.paginate, query.page):
            await at_a_door(read)
        async with context(actor=ANONYMOUS, org=None):  # a script's context finds nothing
            assert all(notice.shelf is None for notice in await query.get())
        await add(m.Notice, None)


async def test_an_organizations_model_loads_only_its_own_organizations_rows(m: _Models, database: Database) -> None:
    """A link past the save check, to a row of a global model that is another organization's."""
    one, two = await make_org("one"), await make_org("two")
    ada = await add(m.Person, None, name="Ada")
    here = await add(m.Seat, None, organization_id=one, person_id=ada)
    there = await add(m.Seat, None, organization_id=two, person_id=ada)
    desk = await add(m.Desk, one, seat_id=here, label="x")
    query = m.Desk.query().with_related("seat.person")
    async with context(actor=SYSTEM, org=one):
        assert (await query.first_or_fail()).seat.person.name == "Ada"
    await set_raw(m.Desk, desk, seat_id=there)
    async with context(actor=SYSTEM, org=one):
        assert (await query.first_or_fail()).seat is None


async def test_a_global_model_does_not_load_rows_of_every_organization(m: _Models, database: Database) -> None:
    said = (
        "WrSeat rows belong to an organization through organization_id, and a global model gets no organization filter: "
        "{} cannot be loaded with with_related"
    )
    with pytest.raises(ConfigurationError, match=said.format("WrPerson.seats")):
        m.Person.query().with_related("seats")
    with pytest.raises(ConfigurationError, match=said.format("WrNotice.seat")):
        m.Notice.query().with_related("seat")
    with pytest.raises(ConfigurationError, match=said.format("WrPerson.seats")):  # further along a path too
        m.Desk.query().with_related("seat.person.seats")


async def test_an_organization_loads_its_own_rows_of_a_global_model(m: _Models, database: Database) -> None:
    registry.configure(features=frozenset(ALL_FEATURES), extensions={Organization: (m.HasSeats,)})
    try:
        one, two = await make_org("one"), await make_org("two")
        ada = await add(m.Person, None, name="Ada")
        seats = [await add(m.Seat, None, organization_id=org, person_id=ada) for org in (one, two)]
        async with context(actor=SYSTEM, org=None):
            query: Any = Organization.query().order_by("id").with_related("seats")
            assert [[seat.id for seat in org.seats] for org in await query.get()] == [[seat] for seat in seats]
    finally:
        registry.configure(features=frozenset(ALL_FEATURES))


# --- what it refuses ----------------------------------------------------------------------------


def test_it_needs_the_names_of_relations(m: _Models) -> None:
    with pytest.raises(ConfigurationError, match=r"with_related\(\) needs the name of a relation"):
        m.Book.query().with_related()
    with pytest.raises(TypeError, match="with_related takes the names of relations"):
        m.Book.query().with_related(m.Shelf)
    for name in ("shelfs", "title", "shelf_id", "shelf.", ".shelf", "", "shelf.nothing", "shelf__parent"):
        with pytest.raises(InvalidInput) as refused:
            m.Book.query().with_related(name)
        details = refused.value.details or {}
        assert [error["code"] for [error] in details.values()] == ["unknown_relation"]


async def test_a_query_that_returns_no_records_refuses_it(m: _Models, database: Database) -> None:
    query = m.Book.query().with_related("shelf")
    org = await make_org("one")
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(ConfigurationError, match=r"update\(\) takes no with_related"):
            await query.update(title="x")
        with pytest.raises(ConfigurationError, match="aggregate takes no with_related"):
            query.aggregate(n=Count())
    with pytest.raises(ConfigurationError, match=r"a related query takes filters only, not with_related\(\)"):
        m.Page.where(book=query)
