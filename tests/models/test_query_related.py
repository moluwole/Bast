"""Filtering through a relation (17tnw2bvq8w): `where(<relation>=<a query of the related model>)`.

The related side is an ordinary query of the other model, so it is scoped as that query is when it runs on its own:
the organization filter, the deleted rows it leaves out, the actor's policy scopes, then its filters. So a filter through
a relation never tells a caller about a row they could not read. A has-many filter returns each record once.
"""

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import and_, update

from bast import HasMany, Model, Q, SoftDelete, field
from bast._context import ANONYMOUS, Actor, context, open_context, system
from bast._missing_organization import MissingOrganization
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, Unauthenticated
from bast.models import registry
from bast.models.aggregate import Count
from bast.models.query import Query
from bast.organizations import Organization
from bast.policies import scope
from tests.conftest import ALL_FEATURES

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

        class RfPerson(Model):
            name: str = field(max_length=50)
            seats: HasMany["RfSeat"]

            class Meta:
                global_model = True

        class RfSeat(Model):  # a global model whose rows belong to an organization, as Membership's do
            organization: Organization
            person: RfPerson
            role: str = field(default="member", max_length=20)

            class Meta:
                global_model = True

        class RfDesk(Model):
            seat: RfSeat
            label: str = field(max_length=50)

        class RfShelf(SoftDelete):
            name: str = field(max_length=50)
            code: str = field(default="", max_length=50, hidden=True)
            parent: "RfShelf | None"
            children: HasMany["RfShelf"]
            books: HasMany["RfBook"]

        class RfBook(SoftDelete):
            title: str = field(max_length=50)
            read: bool = False
            shelf: RfShelf | None
            pages: HasMany["RfPage"]

        class RfPage(Model):
            book: RfBook
            words: int = 0

        class RfNotice(Model):
            shelf: RfShelf | None
            seat: RfSeat | None

            class Meta:
                global_model = True

        class RfHasSeats(Model, abstract=True):  # what an app adds to Organization
            seats: HasMany["RfSeat"]

        registry.configure(features=frozenset(ALL_FEATURES))
        found = _Models()
        found.Shelf, found.Book, found.Page = RfShelf, RfBook, RfPage
        found.Person, found.Seat, found.Desk = RfPerson, RfSeat, RfDesk
        found.Notice, found.HasSeats = RfNotice, RfHasSeats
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


async def ids(query: "Query[Any]", org: int | None, actor: Actor = SYSTEM) -> list[int]:
    async with context(actor=actor, org=org):
        return [record.id for record in await query.get()]


async def shelves(m: _Models, org: int) -> tuple[int, int, int]:
    """Home (two read books and an unread one), Work (one unread book) and Empty."""
    home, work, empty = [await add(m.Shelf, org, name=name, code=f"code-{name}") for name in ("Home", "Work", "Empty")]
    for title, read, shelf in (("a", True, home), ("b", True, home), ("c", False, home), ("d", False, work), ("e", True, None)):
        await add(m.Book, org, title=title, read=read, shelf_id=shelf)
    return home, work, empty


async def titles(query: "Query[Any]", org: int | None, actor: Actor = SYSTEM) -> str:
    async with context(actor=actor, org=org):
        return "".join([record.title for record in await query.get()])


# --- what it finds ------------------------------------------------------------------------------


async def test_a_belongs_to_filter_keeps_the_records_whose_parent_matches(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await shelves(m, org)
    assert await titles(m.Book.where(shelf=m.Shelf.where(name="Home")), org) == "abc"
    assert await titles(m.Book.where(shelf=m.Shelf.where(name="Home"), read=False), org) == "c"
    assert await titles(m.Book.where(shelf=m.Shelf.query()), org) == "abcd"  # not the one on no shelf


async def test_a_has_many_filter_returns_each_record_once(m: _Models, database: Database) -> None:
    org = await make_org("one")
    home, work, _ = await shelves(m, org)
    read = m.Shelf.where(books=m.Book.where(read=True))
    assert await ids(read, org) == [home]  # two read books, one shelf
    assert await ids(m.Shelf.where(books=m.Book.query()), org) == [home, work]
    async with context(actor=SYSTEM, org=org):
        assert await read.count() == 1
        page = await read.page(1, 10)
        assert ([s.id for s in page.items], page.total_count) == ([home], 1)


async def test_filters_inside_one_related_query_are_about_the_same_record(m: _Models, database: Database) -> None:
    org = await make_org("one")
    home, _, _ = await shelves(m, org)
    assert await ids(m.Shelf.where(books=m.Book.where(read=True, title="c")), org) == []  # c is not read
    both = m.Shelf.where(books=m.Book.where(read=True)).where(books=m.Book.where(title="c"))
    assert await ids(both, org) == [home]  # one book is read, another is c


async def test_a_related_query_nests(m: _Models, database: Database) -> None:
    org = await make_org("one")
    home, _, _ = await shelves(m, org)
    async with context(actor=SYSTEM, org=org):
        book = await m.Book.where(title="b").first_or_fail()
    page = await add(m.Page, org, book_id=book.id, words=900)
    assert await ids(m.Shelf.where(books=m.Book.where(pages=m.Page.where(words__gt=500))), org) == [home]
    assert await ids(m.Page.where(book=m.Book.where(shelf=m.Shelf.where(name="Home"))), org) == [page]
    assert await ids(m.Page.where(book=m.Book.where(shelf=m.Shelf.where(name="Work"))), org) == []


async def test_a_model_linked_to_itself(m: _Models, database: Database) -> None:
    org = await make_org("one")
    root = await add(m.Shelf, org, name="root")
    child = await add(m.Shelf, org, name="child", parent_id=root)
    grandchild = await add(m.Shelf, org, name="grandchild", parent_id=child)
    of_root = m.Shelf.where(parent=m.Shelf.where(name="root"))
    assert await ids(of_root, org) == [child]
    assert await ids(m.Shelf.where(parent=of_root), org) == [grandchild]
    assert await ids(m.Shelf.where(children=m.Shelf.where(name="grandchild")), org) == [child]


async def test_a_relation_filter_in_a_q_group(m: _Models, database: Database) -> None:
    org, other = await make_org("one"), await make_org("two")
    await shelves(m, org)
    await shelves(m, other)
    on_work = Q(shelf=m.Shelf.where(name="Work"))
    assert await titles(m.Book.where(on_work | Q(title="e")), org) == "de"
    assert await titles(m.Book.where((on_work & Q(read=True)) | Q(title__contains="a")), org) == "a"
    assert await titles(m.Book.where(Q(shelf=m.Shelf.where(name="Home"), read=True) | on_work), org) == "abd"


async def test_it_works_with_every_way_to_read(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await shelves(m, org)
    query = m.Book.where(shelf=m.Shelf.where(name="Home"))
    async with context(actor=SYSTEM, org=org):
        assert await query.count() == 3
        assert (await query.order_by("-title").first_or_fail()).title == "c"
        first = await query.order_by("-title").paginate(first=2)
        second = await query.order_by("-title").paginate(first=2, after=first.next_cursor)
        assert [b.title for b in (*first.items, *second.items)] == ["c", "b", "a"]
        assert second.next_cursor is None
        rows = await query.aggregate(read="read", books=Count()).get()
        assert {row["read"]: row["books"] for row in rows} == {True: 2, False: 1}


# --- what it never tells ------------------------------------------------------------------------


async def test_one_query_runs_in_each_context_with_that_contexts_scope(m: _Models, database: Database) -> None:
    one, two = await make_org("one"), await make_org("two")
    in_one, _, _ = await shelves(m, one)
    in_two, _, _ = await shelves(m, two)
    query = m.Shelf.where(books=m.Book.where(read=True))
    assert await ids(query, one) == [in_one]
    assert await ids(query, two) == [in_two]
    assert await ids(query, None) == []


async def test_another_organizations_related_row_is_never_matched(m: _Models, database: Database) -> None:
    one, two = await make_org("one"), await make_org("two")
    mine = await add(m.Shelf, one, name="mine")
    foreign = await add(m.Shelf, two, name="secret plan")
    book = await add(m.Book, one, title="a", shelf_id=mine)
    foreign_book = await add(m.Book, two, title="z", shelf_id=foreign)
    await set_raw(m.Book, book, shelf_id=foreign)  # links across organizations, past the save check
    await set_raw(m.Book, foreign_book, shelf_id=mine)
    for actor in (ADA, SYSTEM):
        assert await ids(m.Book.where(shelf=m.Shelf.where(name="secret plan")), one, actor) == []
        assert await ids(m.Book.where(shelf=m.Shelf.query()), one, actor) == []
        assert await ids(m.Shelf.where(books=m.Book.where(title="z")), one, actor) == []


async def test_a_soft_deleted_related_row_is_matched_only_when_asked_for(m: _Models, database: Database) -> None:
    org = await make_org("one")
    home, work, _ = await shelves(m, org)
    async with context(actor=SYSTEM, org=org):
        await (await m.Shelf.find_or_fail(home)).soft_delete()
        await (await m.Book.where(title="d").first_or_fail()).soft_delete()
    assert await titles(m.Book.where(shelf=m.Shelf.query()), org) == ""  # c's shelf is deleted, d is deleted
    assert await titles(m.Book.where(shelf=m.Shelf.only_deleted()), org) == "abc"
    assert await titles(m.Book.where(shelf=m.Shelf.with_deleted().where(name="Home")), org) == "abc"
    assert await ids(m.Shelf.where(books=m.Book.query()), org) == []
    assert await ids(m.Shelf.where(books=m.Book.only_deleted()), org) == [work]
    assert await ids(m.Shelf.with_deleted().where(books=m.Book.query()), org) == [home]  # each side chooses for itself


async def test_a_policy_scope_on_the_related_model_applies(m: _Models, database: Database) -> None:
    org = await make_org("one")
    home, _, _ = await shelves(m, org)

    @scope(m.Shelf)
    def not_home(actor: Actor, query: "Query[Any]") -> "Query[Any]":  # pyright: ignore[reportUnusedFunction]
        return query.where(name__in=["Work", "Empty"])

    @scope(m.Book)
    def unread(actor: Actor, query: "Query[Any]") -> "Query[Any]":  # pyright: ignore[reportUnusedFunction]
        return query.where(read=False)

    assert await titles(m.Book.where(shelf=m.Shelf.where(name="Home")), org, ADA) == ""
    assert await titles(m.Book.where(shelf=m.Shelf.query()), org, ADA) == "d"
    assert await titles(m.Book.where(Q(shelf=m.Shelf.where(name="Home")) | Q(title="d")), org, ADA) == "d"
    assert await ids(m.Shelf.where(books=m.Book.where(read=True)), org, ADA) == []
    assert await ids(m.Shelf.where(books=m.Book.where(read=True)), org, SYSTEM) == [home]  # the system skips scopes


async def test_a_middle_model_the_caller_may_not_see_ends_the_path(m: _Models, database: Database) -> None:
    """Only the book in the middle is out of scope: the shelf and the page are the caller's to read."""
    org = await make_org("one")
    shelf = await add(m.Shelf, org, name="Home")
    hidden = await add(m.Book, org, title="hidden", shelf_id=shelf)
    page = await add(m.Page, org, book_id=hidden, words=900)

    @scope(m.Book)
    def not_hidden(actor: Actor, query: "Query[Any]") -> "Query[Any]":  # pyright: ignore[reportUnusedFunction]
        return query.where(title="shown")

    down = m.Shelf.where(books=m.Book.where(pages=m.Page.where(words=900)))
    up = m.Page.where(book=m.Book.where(shelf=m.Shelf.where(name="Home")))
    assert (await ids(m.Shelf.query(), org, ADA), await ids(m.Page.query(), org, ADA)) == ([shelf], [page])
    assert (await ids(down, org, ADA), await ids(up, org, ADA)) == ([], [])
    assert (await ids(down, org), await ids(up, org)) == ([shelf], [page])


async def test_a_middle_model_that_is_deleted_or_foreign_ends_the_path(m: _Models, database: Database) -> None:
    one, two = await make_org("one"), await make_org("two")
    shelf = await add(m.Shelf, one, name="Home")
    book = await add(m.Book, one, title="a", shelf_id=shelf)
    await add(m.Page, one, book_id=book, words=900)
    down = m.Shelf.where(books=m.Book.where(pages=m.Page.where(words=900)))
    assert await ids(down, one) == [shelf]
    await set_raw(m.Book, book, organization_id=two)
    assert await ids(down, one) == []
    await set_raw(m.Book, book, organization_id=one, is_deleted=True)
    assert await ids(down, one) == []


async def test_a_doors_call_that_names_no_organization_is_refused(m: _Models, database: Database) -> None:
    """The model asked for is global; the related one belongs to organizations."""
    query = m.Notice.where(shelf=m.Shelf.where(name="Home"))
    assert await ids(query, None, ANONYMOUS) == []  # a script's context finds nothing
    with pytest.raises(Unauthenticated):
        async with open_context(
            actor=ANONYMOUS, org=None, via="rest", label="test", defer_events=False, read_only=True, audit_writes=False,
            missing_organization=MissingOrganization("rest"),
        ):
            await query.get()


# --- what it refuses ----------------------------------------------------------------------------


def test_a_related_query_must_be_of_the_relations_model(m: _Models) -> None:
    with pytest.raises(ConfigurationError, match="RfBook.shelf is a RfShelf: pass a query of RfShelf, not of RfPage"):
        m.Book.where(shelf=m.Page.query())


def test_a_related_query_takes_filters_only(m: _Models) -> None:
    shelves = m.Shelf.query()
    asked = {
        "order_by": shelves.order_by("name"),
        "limit": shelves.limit(1),
        "offset": shelves.offset(1),
        "for_update": shelves.for_update(),
    }
    for said, query in asked.items():
        with pytest.raises(ConfigurationError, match=rf"RfBook.shelf: a related query takes filters only, not {said}\(\)"):
            m.Book.where(shelf=query)


@pytest.mark.parametrize("value", [None, 3, "Home", ["Home"], {"name": "Home"}])
def test_a_value_that_is_no_query_is_an_unknown_filter(m: _Models, value: Any) -> None:
    """As before this feature, so a client's own filter names still reach nothing related."""
    with pytest.raises(InvalidInput) as refused:
        m.Book.where(shelf=value)
    assert refused.value.details == {
        "shelf": [{"code": "unknown_field", "message": "A relation: filter on shelf_id, or pass a query of RfShelf"}]
    }
    with pytest.raises(InvalidInput) as refused:
        m.Shelf.where(books=value)
    assert refused.value.details == {"books": [{"code": "unknown_field", "message": "A relation: pass a query of RfBook"}]}


@pytest.mark.parametrize("name", ["shelf__name", "books__title", "shelf__isnull", "shelf__in"])
def test_text_never_reaches_a_related_model(m: _Models, name: str) -> None:
    with pytest.raises(InvalidInput):
        m.Book.where(**{name: "Home"})


def test_a_hidden_field_is_refused_across_a_relation(m: _Models) -> None:
    said = "RfShelf.code is hidden: a filter through a relation cannot use it"
    for query in (
        lambda: m.Book.where(shelf=m.Shelf.where(code="x")),
        lambda: m.Book.where(shelf=m.Shelf.where(Q(name="Home") | Q(code__contains="x"))),
        lambda: m.Page.where(book=m.Book.where(shelf=m.Shelf.where(code="x"))),
        lambda: m.Book.where(shelf=m.Shelf.where(Q(books=m.Book.query()) | Q(code="x"))),
    ):
        with pytest.raises(ConfigurationError, match=said):
            query()
    assert m.Shelf.where(code="x") is not None  # a model's own filter on it stays


def test_is_deleted_across_a_relation_names_what_to_use(m: _Models) -> None:
    with pytest.raises(ConfigurationError, match=r"RfShelf.is_deleted is hidden: .*, use only_deleted\(\) or with_deleted\(\)"):
        m.Book.where(shelf=m.Shelf.where(is_deleted=True))


def test_a_query_given_to_a_field_names_the_relation_to_use(m: _Models) -> None:
    for key in ("shelf_id", "shelf_id__in"):
        with pytest.raises(ConfigurationError, match=f"{key} takes a value, not a query: use shelf=<a query of RfShelf>"):
            m.Book.where(**{key: m.Shelf.query()})
    with pytest.raises(ConfigurationError, match="title takes a value, not a query$"):
        m.Book.where(Q(title=m.Shelf.query()))


async def test_a_policy_scope_may_not_filter_through_a_relation_yet(m: _Models, database: Database) -> None:
    org = await make_org("one")

    @scope(m.Book)
    def on_home(actor: Actor, query: "Query[Any]") -> "Query[Any]":  # pyright: ignore[reportUnusedFunction]
        return query.where(Q(read=True) | Q(shelf=m.Shelf.where(name="Home")))

    with pytest.raises(ConfigurationError, match="A policy scope for RfBook cannot filter through a relation"):
        await ids(m.Book.query(), org, ADA)
    # The caller's own relation filter is not the scope's.
    assert await ids(m.Shelf.where(parent=m.Shelf.where(name="Home")), org, ADA) == []


async def test_a_scope_that_starts_a_query_of_its_own_is_refused(m: _Models, database: Database) -> None:
    """Its relation filter takes the place of the caller's own condition, so `apply_scopes` refuses it first."""
    org = await make_org("one")

    @scope(m.Book)
    def on_home(actor: Actor, query: "Query[Any]") -> "Query[Any]":  # pyright: ignore[reportUnusedFunction]
        return m.Book.where(shelf=m.Shelf.where(name="Home"))

    with pytest.raises(ConfigurationError, match="must keep the query's existing conditions"):
        await ids(m.Book.where(title="a"), org, ADA)


# --- global models whose rows belong to an organization -------------------------------------------


async def test_an_organizations_model_reaches_only_its_own_organizations_rows(m: _Models, database: Database) -> None:
    one, two = await make_org("one"), await make_org("two")
    ada = await add(m.Person, None, name="Ada")
    here = await add(m.Seat, one, organization_id=one, person_id=ada, role="boss")
    there = await add(m.Seat, two, organization_id=two, person_id=ada, role="boss")
    desk = await add(m.Desk, one, seat_id=here, label="x")
    query = m.Desk.where(seat=m.Seat.where(role="boss"))
    assert await ids(query, one) == [desk]
    await set_raw(m.Desk, desk, seat_id=there)
    assert await ids(query, one) == []


async def test_a_global_model_must_say_which_organization(m: _Models, database: Database) -> None:
    said = (
        "RfSeat rows belong to an organization through organization_id, and a global model gets no organization filter: "
        "RfPerson.seats needs the related query to filter organization_id"
    )
    with pytest.raises(ConfigurationError, match=said):
        m.Person.where(seats=m.Seat.where(role="boss"))
    with pytest.raises(ConfigurationError, match=said):  # an OR does not hold it to one
        m.Person.where(seats=m.Seat.where(Q(organization_id=1) | Q(role="boss")))

    one, two = await make_org("one"), await make_org("two")
    ada, bob = await add(m.Person, None, name="Ada"), await add(m.Person, None, name="Bob")
    await add(m.Seat, one, organization_id=one, person_id=ada, role="boss")
    await add(m.Seat, two, organization_id=two, person_id=bob, role="boss")
    assert await ids(m.Person.where(seats=m.Seat.where(role="boss", organization_id=one)), one) == [ada]
    grouped = Q(organization_id=one, person=m.Person.where(name="Ada"))
    assert await ids(m.Person.where(seats=m.Seat.where(grouped)), one) == [ada]


async def test_a_global_model_that_belongs_to_one_must_say_which_organization_too(m: _Models, database: Database) -> None:
    with pytest.raises(ConfigurationError, match="RfNotice.seat needs the related query to filter organization_id"):
        m.Notice.where(seat=m.Seat.where(role="boss"))
    one, two = await make_org("one"), await make_org("two")
    ada = await add(m.Person, None, name="Ada")
    seats = [await add(m.Seat, org, organization_id=org, person_id=ada, role="boss") for org in (one, two)]
    notices = [await add(m.Notice, org, seat_id=seat) for org, seat in zip((one, two), seats, strict=True)]
    assert await ids(m.Notice.where(seat=m.Seat.where(role="boss", organization_id=one)), one) == notices[:1]


async def test_the_link_to_the_organization_itself_holds_each_row_to_one(m: _Models, database: Database) -> None:
    registry.configure(features=frozenset(ALL_FEATURES), extensions={Organization: (m.HasSeats,)})
    try:
        one, two = await make_org("one"), await make_org("two")
        ada = await add(m.Person, None, name="Ada")
        await add(m.Seat, one, organization_id=one, person_id=ada, role="boss")
        await add(m.Seat, two, organization_id=two, person_id=ada, role="member")
        assert await ids(Organization.where(seats=m.Seat.where(role="boss")), None) == [one]
        assert await ids(Organization.where(seats=m.Seat.where(role="member")), None) == [two]
    finally:
        registry.configure(features=frozenset(ALL_FEATURES))


# --- writing and locking --------------------------------------------------------------------------


async def test_update_writes_the_rows_a_related_filter_matches(m: _Models, database: Database) -> None:
    org, other = await make_org("one"), await make_org("two")
    await shelves(m, org)
    await shelves(m, other)
    async with context(actor=SYSTEM, org=org):
        assert await m.Book.where(shelf=m.Shelf.where(name="Home")).update(title="moved") == 3
        assert await m.Book.where(title="moved").count() == 3
        assert await m.Shelf.where(books=m.Book.where(title="d")).update(name="busy") == 1
    async with context(actor=SYSTEM, org=other):
        assert await m.Book.where(title="moved").count() == 0


async def test_a_derived_related_filter_reads_through_a_table_of_its_own(m: _Models, database: Database) -> None:
    """The SQL an `update()` sends on MySQL and MariaDB, checked on every database."""
    query = m.Shelf.where(Q(parent=m.Shelf.where(name="root")) | Q(name="x"))
    async with context(actor=SYSTEM, org=1) as ctx:
        plain, derived = [
            " ".join(str(and_(*query._scoped_conditions(ctx, derived=wrap))).split())  # pyright: ignore[reportPrivateUsage]
            for wrap in (False, True)
        ]
    assert "FROM (SELECT" not in plain
    assert "FROM (SELECT" in derived


async def test_update_through_a_link_back_to_the_same_table(m: _Models, database: Database) -> None:
    """MySQL refuses an UPDATE whose subquery reads the table being updated (error 1093)."""
    org = await make_org("one")
    root = await add(m.Shelf, org, name="root")
    child = await add(m.Shelf, org, name="child", parent_id=root)
    await add(m.Book, org, title="a", shelf_id=child)
    await add(m.Book, org, title="b", shelf_id=child)
    async with context(actor=SYSTEM, org=org):
        assert await m.Shelf.where(parent=m.Shelf.where(name="root")).update(name="kid") == 1
        beside = m.Book.where(shelf=m.Shelf.where(books=m.Book.where(title="a")))
        assert await beside.update(read=True) == 2
        either = m.Shelf.where(Q(parent=m.Shelf.where(name="root")) | Q(name="root"))
        assert await either.update(code="z") == 2


async def test_update_of_an_organizations_seats_still_needs_its_own_filter(m: _Models, database: Database) -> None:
    org = await make_org("one")
    ada = await add(m.Person, None, name="Ada")
    await add(m.Seat, org, organization_id=org, person_id=ada)
    by_name = Q(person=m.Person.where(name="Ada"))
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(ConfigurationError, match="update\\(\\) needs the query to filter organization_id"):
            await m.Seat.where(by_name).update(role="boss")
        with pytest.raises(ConfigurationError, match="update\\(\\) needs the query to filter organization_id"):
            await m.Seat.where(by_name | Q(organization_id=org)).update(role="boss")
        assert await m.Seat.where(by_name & Q(organization_id=org)).update(role="boss") == 1


async def test_for_update_locks_the_models_rows_and_not_the_related_ones(m: _Models, database: Database) -> None:
    org = await make_org("one")
    home, _, _ = await shelves(m, org)
    if database.engine.dialect.name == "sqlite":  # no row locks: the write lock is the whole database's
        async with context(actor=SYSTEM, org=org):
            assert len(await m.Book.where(shelf=m.Shelf.where(name="Home")).for_update().get()) == 3
        return
    locked, tried = asyncio.Event(), asyncio.Event()

    async def first() -> int:
        async with context(actor=SYSTEM, org=org):
            found = await m.Book.where(shelf=m.Shelf.where(name="Home")).for_update().get()
            locked.set()
            await tried.wait()
            return len(found)

    async def second() -> tuple[list[int], int]:
        await locked.wait()
        try:
            async with context(actor=SYSTEM, org=org):
                shelf = await m.Shelf.where(id=home).for_update(skip_locked=True).get()
                books = await m.Book.where(shelf_id=home).for_update(skip_locked=True).get()
                return [s.id for s in shelf], len(books)
        finally:
            tried.set()

    held, (shelf, books) = await asyncio.wait_for(asyncio.gather(first(), second()), timeout=30)
    assert (held, shelf, books) == (3, [home], 0)
