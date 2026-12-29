"""Sorting by related records (17tnw2bvq8w): `order_by(Related("notebook", "name"))`, `-Related("tasks", Count())`.

The related side is read as a query of the related model reads it when it runs on its own, so a record the caller could
not read never moves a row, and never shows in a cursor. A sort changes the order only: never which records come back, or
how many times.
"""

import base64
import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update

from bast import HasMany, Model, Q, Related, SoftDelete, field
from bast._context import ANONYMOUS, Actor, context, open_context, system
from bast._missing_organization import MissingOrganization
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, Unauthenticated
from bast.models import registry
from bast.models.aggregate import Avg, Count, Max, Min, Sum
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
    Vault: Any
    Key: Any
    Copy: Any
    Person: Any
    Seat: Any
    Desk: Any
    Notice: Any
    HasSeats: Any


@pytest.fixture
def m() -> Iterator[_Models]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class RsShelf(SoftDelete):
            name: str = field(max_length=50)
            rank: int | None = None
            open: bool = False
            price: Decimal | None = None
            code: str = field(default="", max_length=50, hidden=True)
            tags: dict[str, Any] | None = None
            parent: "RsShelf | None"
            children: HasMany["RsShelf"]
            books: HasMany["RsBook"]

        class RsBook(SoftDelete):
            title: str = field(max_length=50)
            read: bool = False
            shelf: RsShelf | None
            pages: HasMany["RsPage"]

        class RsPage(Model):
            book: RsBook
            words: int = 0
            price: Decimal | None = field(default=None, max_digits=6, decimal_places=2)
            weight: float | None = None
            printed: date | None = None
            draft: bool = False
            tag: str | None = field(default=None, max_length=20)
            ref: UUID | None = None
            notes: dict[str, Any] | None = None
            cost: int = field(default=0, hidden=True)

        class RsVault(Model):  # its id never leaves the server
            name: str = field(max_length=50)
            uid: UUID = field(unique=True, default=uuid4, read_only=True)
            keys: HasMany["RsKey"]

            class Meta:
                public_id = "uid"

        class RsKey(Model):
            title: str = field(max_length=50)
            sort_0: int = 0  # a field may have any name, one a query could use for itself too
            vault: RsVault | None
            copies: HasMany["RsCopy"]

        class RsCopy(Model):
            title: str = field(max_length=50)
            key: RsKey

        class RsPerson(Model):
            name: str = field(max_length=50)
            seats: HasMany["RsSeat"]

            class Meta:
                global_model = True

        class RsSeat(Model):  # a global model whose rows belong to an organization, as Membership's do
            organization: Organization
            person: RsPerson
            role: str = field(default="member", max_length=20)
            desks: HasMany["RsDesk"]

            class Meta:
                global_model = True

        class RsDesk(Model):
            seat: RsSeat
            title: str = field(max_length=50)

        class RsNotice(Model):
            title: str = field(max_length=50)
            shelf: RsShelf | None
            seat: RsSeat | None

            class Meta:
                global_model = True

        class RsHasSeats(Model, abstract=True):  # what an app adds to Organization
            seats: HasMany["RsSeat"]

        registry.configure(features=frozenset(ALL_FEATURES))
        found = _Models()
        found.Shelf, found.Book, found.Page = RsShelf, RsBook, RsPage
        found.Vault, found.Key, found.Copy = RsVault, RsKey, RsCopy
        found.Person, found.Seat, found.Desk = RsPerson, RsSeat, RsDesk
        found.Notice, found.HasSeats = RsNotice, RsHasSeats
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


def _name(record: Any) -> str:
    return record.title if hasattr(record, "title") else record.name


async def names(query: "Query[Any]", org: int | None, actor: Actor = SYSTEM) -> str:
    """The records in the query's order. Read whole, by numbered pages and by cursor at every page size, which must
    all agree: so every page boundary of every sort in this file is checked."""
    async with context(actor=actor, org=org):
        whole = [_name(record) for record in await query.get()]
        numbered = [_name(r) for n in range(1, len(whole) + 1) for r in (await query.page(n, 1)).items]
        assert numbered == whole
        for size in range(1, len(whole) + 1):
            walked: list[str] = []
            cursor: str | None = None
            while True:
                page = await query.paginate(first=size, after=cursor)
                walked += [_name(record) for record in page.items]
                cursor = page.next_cursor
                if cursor is None:
                    break
                assert len(walked) < len(whole), "a cursor that does not move on"
            assert walked == whole, f"pages of {size}"
    return " ".join(whole)


async def library(m: _Models, org: int) -> dict[str, int]:
    """Shelves Beta (books b1, b2), Alpha (a1), Gone (g1, a deleted shelf) and Bare; n1 is on no shelf."""
    made = {name: await add(m.Shelf, org, name=name) for name in ("Beta", "Alpha", "Gone", "Bare")}
    for title, shelf in (("n1", None), ("b1", "Beta"), ("g1", "Gone"), ("a1", "Alpha"), ("b2", "Beta")):
        made[title] = await add(m.Book, org, title=title, shelf_id=shelf and made[shelf])
    async with context(actor=SYSTEM, org=org):
        await (await m.Shelf.find_or_fail(made["Gone"])).soft_delete()
    return made


# --- by a field of the parent ---------------------------------------------------------------------


async def test_it_sorts_by_a_field_of_the_parent(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await library(m, org)
    by_shelf = Related("shelf", "name")
    # A book on no shelf, or on one that cannot be read, comes last both ways; ties go by id.
    assert await names(m.Book.query().order_by(by_shelf), org) == "a1 b1 b2 n1 g1"
    assert await names(m.Book.query().order_by(-by_shelf), org) == "b1 b2 a1 n1 g1"
    assert await names(m.Book.query().order_by(by_shelf, "-id"), org) == "a1 b2 b1 g1 n1"
    assert await names(m.Book.query().order_by("read", -by_shelf, "-title"), org) == "b2 b1 a1 n1 g1"
    assert await names(m.Book.query().order_by(-(-by_shelf)), org) == "a1 b1 b2 n1 g1"


async def test_a_null_in_the_parent_sorts_with_the_records_that_have_none(m: _Models, database: Database) -> None:
    org = await make_org("one")
    made = await library(m, org)
    await set_raw(m.Shelf, made["Beta"], rank=7)
    assert await names(m.Book.query().order_by(Related("shelf", "rank")), org) == "b1 b2 n1 g1 a1"
    assert await names(m.Book.query().order_by(-Related("shelf", "rank")), org) == "b1 b2 n1 g1 a1"


async def test_a_yes_or_no_field(m: _Models, database: Database) -> None:
    """SQLAlchemy refuses `>` with a plain True or False, so a cursor of one needs its own bound value."""
    org = await make_org("one")
    made = await library(m, org)
    await set_raw(m.Shelf, made["Alpha"], open=True)
    await set_raw(m.Book, made["b1"], read=True)
    assert await names(m.Book.query().order_by(Related("shelf", "open")), org) == "b1 b2 a1 n1 g1"
    assert await names(m.Book.query().order_by(-Related("shelf", "open")), org) == "a1 b1 b2 n1 g1"
    assert await names(m.Book.query().order_by("-read"), org) == "b1 n1 g1 a1 b2"
    assert await names(m.Book.query().order_by("read", "-title"), org) == "n1 g1 b2 a1 b1"


async def test_the_parents_id_does_not_take_the_place_of_the_tie_breaker(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await library(m, org)
    assert await names(m.Book.query().order_by(-Related("shelf", "id")), org) == "a1 b1 b2 n1 g1"


async def test_it_sorts_what_the_filters_leave(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await library(m, org)
    query = m.Book.where(Q(shelf=m.Shelf.query()) | Q(title="n1")).order_by(-Related("shelf", "name"))
    assert await names(query, org) == "b1 b2 a1 n1"
    async with context(actor=SYSTEM, org=org):
        assert (await query.first_or_fail()).title == "b1"
        assert [b.title for b in await query.offset(1).limit(2).get()] == ["b2", "a1"]
        assert (await query.count(), await query.offset(1).limit(2).count()) == (4, 2)


async def test_a_model_linked_to_itself(m: _Models, database: Database) -> None:
    org = await make_org("one")
    b, a = await add(m.Shelf, org, name="b"), await add(m.Shelf, org, name="a")
    await add(m.Shelf, org, name="under-b", parent_id=b)
    await add(m.Shelf, org, name="under-a", parent_id=a)
    assert await names(m.Shelf.query().order_by(Related("parent", "name")), org) == "under-a under-b b a"
    assert await names(m.Shelf.query().order_by(-Related("children", Count()), "name"), org) == "a b under-a under-b"


async def test_a_field_with_a_name_the_query_could_use(m: _Models, database: Database) -> None:
    org = await make_org("one")
    vaults = {name: await add(m.Vault, org, name=name) for name in ("v2", "v1")}
    for title, vault, number in (("k1", "v2", 1), ("k2", "v1", 2), ("k3", "v1", 3)):
        await add(m.Key, org, title=title, vault_id=vaults[vault], sort_0=number)
    assert await names(m.Key.query().order_by(Related("vault", "name"), "-sort_0"), org) == "k3 k2 k1"
    assert await names(m.Key.query().order_by("sort_0", Related("vault", "name")), org) == "k1 k2 k3"


async def test_two_related_sorts_in_one_query(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await library(m, org)
    query = m.Book.query().order_by(Related("shelf", "rank"), -Related("shelf", "name"), "-title")
    assert await names(query, org) == "b2 b1 a1 n1 g1"
    assert await names(query.order_by("title"), org) == "a1 b1 b2 g1 n1"  # a later order_by replaces it


# --- what it never tells ------------------------------------------------------------------------


async def test_another_organizations_parent_counts_as_none(m: _Models, database: Database) -> None:
    one, two = await make_org("one"), await make_org("two")
    made = await library(m, one)
    foreign = await add(m.Shelf, two, name="Aaa")
    await set_raw(m.Book, made["b2"], shelf_id=foreign)
    for actor in (ADA, SYSTEM):
        assert await names(m.Book.query().order_by(Related("shelf", "name")), one, actor) == "a1 b1 n1 g1 b2"
    assert "Aaa" not in await _cursors(m.Book.query().order_by(Related("shelf", "name")), one)


async def test_a_parent_outside_the_callers_scope_counts_as_none(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await library(m, org)

    @scope(m.Shelf)
    def only_beta(actor: Actor, query: "Query[Any]") -> "Query[Any]":  # pyright: ignore[reportUnusedFunction]
        return query.where(name="Beta")

    query = m.Book.query().order_by(Related("shelf", "name"))
    assert await names(query, org, ADA) == "b1 b2 n1 g1 a1"
    assert await names(query, org, SYSTEM) == "a1 b1 b2 n1 g1"  # the same query, in another context
    seen = await _cursors(query, org, ADA)
    assert "Beta" in seen and "Alpha" not in seen and "Gone" not in seen


async def _cursors(query: "Query[Any]", org: int | None, actor: Actor = SYSTEM) -> str:
    """Every cursor of the query's pages of one, opened."""
    opened: list[str] = []
    async with context(actor=actor, org=org):
        page = await query.paginate(first=1)
        while page.next_cursor is not None:
            opened.append(base64.urlsafe_b64decode(page.next_cursor + "=" * (-len(page.next_cursor) % 4)).decode())
            page = await query.paginate(first=1, after=page.next_cursor)
    return "\n".join(opened)


async def test_a_doors_call_that_names_no_organization_is_refused(m: _Models, database: Database) -> None:
    query = m.Notice.query().order_by(Related("shelf", "name"))
    await add(m.Notice, None, title="x")
    assert await names(query, None, ANONYMOUS) == "x"  # a script's context finds no shelf
    with pytest.raises(Unauthenticated):
        async with open_context(
            actor=ANONYMOUS, org=None, via="rest", label="test", defer_events=False, read_only=True, audit_writes=False,
            missing_organization=MissingOrganization("rest"),
        ):
            await query.get()


async def test_a_cursor_is_sealed_when_the_related_model_has_a_public_id(m: _Models, database: Database) -> None:
    org = await make_org("one")
    vaults = {name: await add(m.Vault, org, name=name) for name in ("v2", "v1")}
    for title, vault in (("k1", "v2"), ("k2", "v1"), ("k3", None)):
        await add(m.Key, org, title=title, vault_id=vault and vaults[vault])
    assert await names(m.Key.query().order_by(Related("vault", "id")), org) == "k1 k2 k3"
    assert await names(m.Vault.query().order_by(Related("keys", Max("id"))), org) == "v2 v1"
    async with context(actor=SYSTEM, org=org):
        plain = (await m.Key.query().order_by("title").paginate(first=1)).next_cursor
        sealed = (await m.Key.query().order_by(Related("vault", "id")).paginate(first=1)).next_cursor
        assert plain and sealed
        assert json.loads(base64.urlsafe_b64decode(plain + "=" * (-len(plain) % 4)))["v"] == ["k1"]
        with pytest.raises(ValueError):
            json.loads(base64.urlsafe_b64decode(sealed + "=" * (-len(sealed) % 4)))
        with pytest.raises(InvalidInput, match="Invalid cursor"):  # one in the clear is not taken for it
            await m.Key.query().order_by(Related("vault", "id")).paginate(after=plain)


async def test_a_cursor_is_sealed_when_it_holds_a_link_to_a_model_with_a_public_id(m: _Models, database: Database) -> None:
    """The model sorted by has no public id: the one its field points at has."""
    org = await make_org("one")
    vault = await add(m.Vault, org, name="v")
    key = await add(m.Key, org, title="k", vault_id=vault)
    for title in ("c1", "c2"):
        await add(m.Copy, org, title=title, key_id=key)
    assert await names(m.Copy.query().order_by(Related("key", "vault_id")), org) == "c1 c2"
    async with context(actor=SYSTEM, org=org):
        for by, sealed in ((Related("key", "vault_id"), True), (Related("key", "title"), False), ("key_id", False)):
            cursor = (await m.Copy.query().order_by(by).paginate(first=1)).next_cursor
            assert cursor
            raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
            assert raw.startswith(b'{"id"') is not sealed, repr(by)


@pytest.mark.parametrize("order", [("vault_id",), ("-vault_id",), ("title", "vault_id"), ("sort_0", "-vault_id")])
async def test_a_cursor_is_sealed_when_the_models_own_link_is_to_one_with_a_public_id(
    m: _Models, database: Database, order: tuple[str, ...]
) -> None:
    org = await make_org("one")
    vaults = [await add(m.Vault, org, name=name) for name in ("v1", "v2")]
    for title, vault in (("k1", vaults[0]), ("k2", vaults[1]), ("k3", None)):
        await add(m.Key, org, title=title, vault_id=vault)
    query = m.Key.query().order_by(*order)
    assert await names(query, org) == ("k2 k1 k3" if "-vault_id" in order else "k1 k2 k3")
    async with context(actor=SYSTEM, org=org):
        cursor = (await query.paginate(first=1)).next_cursor
        assert cursor and not base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).startswith(b'{"id"')
        with pytest.raises(InvalidInput, match="Invalid cursor"):  # one in the clear, as given out before
            await query.paginate(after=_forged(*[1 for _ in order]))


# --- a cursor a client wrote ----------------------------------------------------------------------


def _forged(*values: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps({"id": 1, "v": list(values)}).encode()).decode().rstrip("=")


@pytest.mark.parametrize("value", [3, True, ["a"], {"a": 1}])
async def test_a_forged_value_of_a_field_is_refused(m: _Models, database: Database, value: Any) -> None:
    async with context(actor=SYSTEM, org=1):
        with pytest.raises(InvalidInput, match="Invalid cursor"):
            await m.Book.query().order_by(Related("shelf", "name")).paginate(after=_forged(value))


# --- what it refuses ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sort", "said"),
    [
        (lambda m: Related("shelf", "code"), "RsShelf.code is hidden: it cannot be sorted by through a relation"),
        (lambda m: Related("shelf", "is_deleted"), "RsShelf.is_deleted is hidden: it cannot be sorted by through a relation"),
        (lambda m: Related("shelf", "name", m.Shelf.query()), r"Related\('shelf', 'name'\): only a total takes a query"),
        (lambda m: Related("shelf.parent", "name"), r"Related\('shelf.parent', 'name'\): a field sorts by one belongs-to"),
        (lambda m: Related("pages", "words"), r"RsBook.pages is a has-many: .*a total, such as Count\(\)"),
        (lambda m: Related("shelf", Count()), "RsBook.shelf is a belongs-to: .*name one of its fields"),
    ],
)
def test_a_field_sort_it_cannot_take(m: _Models, sort: Any, said: str) -> None:
    with pytest.raises(ConfigurationError, match=said):
        m.Book.query().order_by(sort(m))


@pytest.mark.parametrize("name", ["nope", "books", "shelf_id", ""])
def test_an_unknown_name_is_invalid_input(m: _Models, name: str) -> None:
    """A client's own text may reach either name."""
    with pytest.raises(InvalidInput):
        m.Book.query().order_by(Related("shelf", name))
    with pytest.raises(InvalidInput):
        m.Book.query().order_by(Related(name, "name"))
    with pytest.raises(InvalidInput):
        m.Shelf.query().order_by(Related(f"books.{name}", Count()))


def test_a_json_field_is_not_orderable(m: _Models) -> None:
    with pytest.raises(InvalidInput) as refused:
        m.Book.query().order_by(Related("shelf", "tags"))
    assert refused.value.details == {"tags": [{"code": "not_orderable", "message": "Not orderable"}]}


def test_related_checks_its_arguments() -> None:
    wrong: list[Any] = [lambda: Related(3, "name"), lambda: Related("shelf", 3), lambda: Related("books", Count), lambda: Related("books", Count(), "x")]  # pyright: ignore
    for make in wrong:
        with pytest.raises(TypeError):
            make()
    assert repr(-Related("shelf", "name")) == "-Related('shelf', 'name')"


async def test_other_uses_of_an_ordered_query_refuse_it(m: _Models, database: Database) -> None:
    query = m.Book.query().order_by(Related("shelf", "name"))
    async with context(actor=SYSTEM, org=1):
        for locked in (query.for_update(), m.Book.query().for_update().order_by(Related("shelf", "name"))):
            for read in (locked.get, locked.first, locked.paginate):
                with pytest.raises(ConfigurationError, match=r"for_update\(\) cannot order by Related"):
                    await read()
        with pytest.raises(ConfigurationError):
            await query.update(read=True)
        with pytest.raises(ConfigurationError):
            query.aggregate(n=Count())
    with pytest.raises(ConfigurationError, match=r"not order_by\(\)"):
        m.Shelf.where(books=query)


# --- by a total of the records it has ---------------------------------------------------------------


async def pages(m: _Models, org: int, **by_book: list[dict[str, Any]]) -> dict[str, int]:
    """A book for each keyword, with its pages."""
    made: dict[str, int] = {}
    for title, rows in by_book.items():
        made[title] = await add(m.Book, org, title=title)
        for values in rows:
            await add(m.Page, org, book_id=made[title], **values)
    return made


async def test_it_sorts_by_how_many_records_it_has(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await library(m, org)
    assert await names(m.Shelf.query().order_by(-Related("books", Count())), org) == "Beta Alpha Bare"
    assert await names(m.Shelf.query().order_by(Related("books", Count())), org) == "Bare Alpha Beta"  # none is 0
    of_b2 = Related("books", Count(), m.Book.where(title="b2"))
    assert await names(m.Shelf.query().order_by(-of_b2), org) == "Beta Alpha Bare"
    assert await names(m.Shelf.query().order_by(of_b2, "-id"), org) == "Bare Alpha Beta"
    assert await names(m.Shelf.with_deleted().order_by(-Related("books", Count()), "name"), org) == "Beta Alpha Gone Bare"


async def test_each_total(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await pages(
        m, org,
        a=[{"words": 5, "price": Decimal("1.50"), "tag": "x"}, {"words": 1}],
        b=[{"words": 4, "price": Decimal("0.75"), "tag": "y"}],
        c=[],
        d=[{"words": -9}],
    )
    query = m.Book.query()
    sorts = {
        "count": (Count(), "c b d a", "a b d c"),
        "count of a field": (Count("price"), "c d a b", "a b c d"),
        "sum": (Sum("words"), "d c b a", "a b c d"),  # no pages is 0, above a sum below it
        "sum of nulls": (Sum("price"), "c d b a", "a b c d"),  # d's pages have no price: 0, as c's none
        "min": (Min("words"), "d a b c", "b a d c"),  # none sorts last both ways
        "max": (Max("words"), "d b a c", "a b d c"),
        "max of nulls": (Max("price"), "b a c d", "a b c d"),
        "min of text": (Min("tag"), "a b c d", "b a c d"),
    }
    for what, (total, up, down) in sorts.items():
        assert await names(query.order_by(Related("pages", total)), org) == up, what
        assert await names(query.order_by(-Related("pages", total)), org) == down, what


async def test_totals_of_other_kinds_of_value(m: _Models, database: Database) -> None:
    org = await make_org("one")
    await pages(
        m, org,
        a=[{"weight": 0.5, "printed": date(2026, 3, 1)}, {"weight": 0.25, "printed": date(2025, 1, 1)}],
        b=[{"weight": 0.125, "printed": date(2026, 1, 1)}],
        c=[],
    )
    query = m.Book.query()
    assert await names(query.order_by(Related("pages", Max("printed"))), org) == "b a c"
    assert await names(query.order_by(-Related("pages", Min("printed"))), org) == "b a c"
    assert await names(query.order_by(Related("pages", Min("weight"))), org) == "b a c"
    assert await names(query.order_by(-Related("pages", Max("created_at")), "id"), org) == "b a c"
    async with context(actor=SYSTEM, org=org):
        assert [b.title for b in await query.order_by(-Related("pages", Sum("weight"))).get()] == ["a", "b", "c"]


async def test_equal_decimal_sums_are_ties(m: _Models, database: Database) -> None:
    """SQLite adds decimals as floats, where 0.1 + 0.2 is above 0.3."""
    org = await make_org("one")
    price = lambda *of: [{"price": Decimal(p)} for p in of]  # noqa: E731
    await pages(m, org, a=price("0.10", "0.20"), b=price("0.30"), c=price("0.20", "0.10"), d=price("0.31"))
    assert await names(m.Book.query().order_by(Related("pages", Sum("price")), "-id"), org) == "c b a d"
    assert await names(m.Book.query().order_by(-Related("pages", Sum("price"))), org) == "d a b c"


async def test_a_sum_may_have_more_digits_than_its_field(m: _Models, database: Database) -> None:
    org = await make_org("one")
    most = {"price": Decimal("9999.99")}
    await pages(m, org, a=[most], b=[most] * 3, c=[most] * 2)
    assert await names(m.Book.query().order_by(-Related("pages", Sum("price"))), org) == "b c a"


async def test_a_total_further_away(m: _Models, database: Database) -> None:
    org = await make_org("one")
    made = {name: await add(m.Shelf, org, name=name) for name in ("few", "many", "none", "top")}
    await set_raw(m.Shelf, made["many"], parent_id=made["top"])
    for shelf, counts in (("few", [1, 2]), ("many", [40, 2, 0])):
        for number, words in enumerate(counts):
            book = await add(m.Book, org, title=f"{shelf}{number}", shelf_id=made[shelf])
            await add(m.Page, org, book_id=book, words=words)
            await add(m.Page, org, book_id=book, words=words)
    assert await names(m.Shelf.query().order_by(-Related("books.pages", Sum("words"))), org) == "many few none top"
    assert await names(m.Shelf.query().order_by(Related("books.pages", Count())), org) == "none top few many"
    assert await names(m.Shelf.query().order_by(-Related("books.pages", Min("words"))), org) == "few many none top"
    assert await names(m.Shelf.query().order_by(-Related("children.books.pages", Sum("words"))), org) == "top few many none"
    middle = m.Page.where(book=m.Book.where(title__in=["few0", "few1", "many2"]))
    assert await names(m.Shelf.query().order_by(-Related("books.pages", Sum("words"), middle)), org) == "few many none top"


async def test_a_total_counts_only_what_the_caller_could_read(m: _Models, database: Database) -> None:
    one, two = await make_org("one"), await make_org("two")
    made = await library(m, one)  # Beta has b1 and b2, Alpha a1
    foreign = await add(m.Book, two, title="z")
    await set_raw(m.Book, foreign, shelf_id=made["Bare"])
    for title in ("a2", "a3"):
        made[title] = await add(m.Book, one, title=title, shelf_id=made["Alpha"])
    query = m.Shelf.query().order_by(-Related("books", Count()))
    assert await names(query, one) == "Alpha Beta Bare"
    async with context(actor=SYSTEM, org=one):
        await (await m.Book.find_or_fail(made["a2"])).soft_delete()
        await (await m.Book.find_or_fail(made["a3"])).soft_delete()
    assert await names(query, one) == "Beta Alpha Bare"
    everything = m.Shelf.query().order_by(-Related("books", Count(), m.Book.with_deleted()))
    assert await names(everything, one) == "Alpha Beta Bare"
    assert await names(m.Shelf.query().order_by(-Related("books", Count(), m.Book.only_deleted())), one) == "Alpha Beta Bare"

    @scope(m.Book)
    def not_b(actor: Actor, query: "Query[Any]") -> "Query[Any]":  # pyright: ignore[reportUnusedFunction]
        return query.where(title__in=["a1", "z"])

    assert await names(query, one, ADA) == "Alpha Beta Bare"
    assert await names(query, one, SYSTEM) == "Beta Alpha Bare"
    assert '"v":[2]' not in await _cursors(query, one, ADA)


async def test_records_under_one_the_caller_could_not_read_do_not_count(m: _Models, database: Database) -> None:
    """Every page is the caller's to read: only the book between it and the shelf is not."""
    one, two = await make_org("one"), await make_org("two")
    first, second = await add(m.Shelf, one, name="first"), await add(m.Shelf, one, name="second")
    thin = await add(m.Book, one, title="thin", shelf_id=first)
    thick = await add(m.Book, one, title="thick", shelf_id=second)
    await add(m.Page, one, book_id=thin, words=1)
    await add(m.Page, one, book_id=thick, words=9)
    query = m.Shelf.query().order_by(-Related("books.pages", Sum("words")))
    given = m.Shelf.query().order_by(-Related("books.pages", Sum("words"), m.Page.where(words__gt=0)))
    assert await names(query, one) == "second first"
    await set_raw(m.Book, thick, is_deleted=True)
    assert (await names(query, one), await names(given, one)) == ("first second", "first second")
    await set_raw(m.Book, thick, is_deleted=False, organization_id=two)
    assert (await names(query, one), await names(given, one)) == ("first second", "first second")
    await set_raw(m.Book, thick, organization_id=one)
    assert await names(query, one, ADA) == "second first"

    @scope(m.Book)
    def only_thin(actor: Actor, query: "Query[Any]") -> "Query[Any]":  # pyright: ignore[reportUnusedFunction]
        return query.where(title="thin")

    assert (await names(query, one, ADA), await names(given, one, ADA)) == ("first second", "first second")
    assert await names(query, one, SYSTEM) == "second first"


# --- totals over global models whose rows belong to an organization ---------------------------------


async def test_an_organizations_model_reaches_only_its_own_rows(m: _Models, database: Database) -> None:
    one, two = await make_org("one"), await make_org("two")
    ada = await add(m.Person, None, name="Ada")
    here = await add(m.Seat, one, organization_id=one, person_id=ada, role="b")
    there = await add(m.Seat, two, organization_id=two, person_id=ada, role="a")
    first, second = await add(m.Desk, one, seat_id=here, title="d1"), await add(m.Desk, one, seat_id=here, title="d2")
    await set_raw(m.Desk, first, seat_id=there)
    assert second > first
    assert await names(m.Desk.query().order_by(Related("seat", "role")), one) == "d2 d1"  # the other seat counts as none


async def test_a_global_model_needs_a_query_that_names_the_organization(m: _Models, database: Database) -> None:
    said = "RsSeat rows belong to an organization through organization_id, and a global model gets no organization filter: "
    with pytest.raises(ConfigurationError, match=f"{said}RsPerson.seats needs the related query to filter organization_id"):
        m.Person.query().order_by(Related("seats", Count()))
    with pytest.raises(ConfigurationError, match=f"{said}RsPerson.seats needs"):
        m.Person.query().order_by(Related("seats", Count(), m.Seat.where(role="x")))
    with pytest.raises(ConfigurationError, match=f"{said}RsPerson.seats cannot be a step to a total"):
        m.Person.query().order_by(Related("seats.desks", Count()))
    with pytest.raises(ConfigurationError, match=f"{said}RsNotice.seat cannot be sorted by"):
        m.Notice.query().order_by(Related("seat", "role"))

    one, two = await make_org("one"), await make_org("two")
    ada, bob = await add(m.Person, None, name="Ada"), await add(m.Person, None, name="Bob")
    await add(m.Seat, one, organization_id=one, person_id=bob)
    for role in ("x", "y"):
        await add(m.Seat, two, organization_id=two, person_id=ada, role=role)
    here = m.Person.query().order_by(-Related("seats", Count(), m.Seat.where(organization_id=one)))
    assert await names(here, one) == "Bob Ada"


async def test_the_link_to_the_organization_itself_holds_each_row_to_one(m: _Models, database: Database) -> None:
    registry.configure(features=frozenset(ALL_FEATURES), extensions={Organization: (m.HasSeats,)})
    try:
        one, two = await make_org("one"), await make_org("two")
        ada = await add(m.Person, None, name="Ada")
        await add(m.Seat, two, organization_id=two, person_id=ada)
        seat = await add(m.Seat, one, organization_id=one, person_id=ada)
        assert await names(Organization.query().order_by(Related("seats", Count())), None) == "One Two"
        await add(m.Seat, one, organization_id=one, person_id=ada)
        assert await names(Organization.query().order_by(Related("seats", Count())), None) == "Two One"
        await add(m.Desk, one, seat_id=seat, title="d")
        assert await names(Organization.query().order_by(-Related("seats.desks", Count())), one) == "One Two"
    finally:
        registry.configure(features=frozenset(ALL_FEATURES))


# --- totals it refuses ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sort", "said"),
    [
        (lambda m: Related("books.pages", Sum("cost")), "RsPage.cost is hidden: it cannot be sorted by"),
        (lambda m: Related("books.pages", Count("cost")), "RsPage.cost is hidden: it cannot be sorted by"),
        (lambda m: Related("books.pages", Count(), m.Page.where(cost=3)), "RsPage.cost is hidden: a filter through"),
        (lambda m: Related("books", Avg("id")), r"Avg.* use Count\(\), Sum\(\), Min\(\) or Max\(\)"),
        (lambda m: Related("books", Sum("title")), r"Sum\('title'\): RsBook.title is not a number"),
        (lambda m: Related("books.pages", Sum("printed")), r"Sum\('printed'\): RsPage.printed is not a number"),
        (lambda m: Related("books.pages", Max("draft")), r"Max\('draft'\): RsPage.draft has no order every database shares"),
        (lambda m: Related("books.pages", Min("ref")), r"Min\('ref'\): RsPage.ref has no order every database shares"),
        (lambda m: Related("books.pages", Min("notes")), r"Min\('notes'\): RsPage.notes has no order every database shares"),
        (lambda m: Related("parent", Count()), "RsShelf.parent is a belongs-to"),
        (lambda m: Related("parent.books", Count()), "RsShelf.parent is a belongs-to: every step to a total must be a has-many"),
        (lambda m: Related("books.shelf", Count()), "RsBook.shelf is a belongs-to"),
        (lambda m: Related("books", Count(), m.Page.query()), "RsShelf.books is a RsBook: pass a query of RsBook, not of RsPage"),
        (lambda m: Related("books.pages", Count(), m.Book.query()), "RsBook.pages is a RsPage: pass a query of RsPage"),
        (lambda m: Related("books", Count(), m.Book.query().limit(3)), r"RsShelf.books: .*filters only, not limit\(\)"),
        (lambda m: Related("books", Count(), m.Book.query().order_by("id")), r"RsShelf.books: .*filters only, not order_by\(\)"),
    ],
)
def test_a_total_it_cannot_take(m: _Models, sort: Any, said: str) -> None:
    with pytest.raises(ConfigurationError, match=said):
        m.Shelf.query().order_by(sort(m))


async def test_paginate_refuses_a_sum_of_floats(m: _Models, database: Database) -> None:
    """Two reads may add them in two orders, and a cursor compares the sums."""
    async with context(actor=SYSTEM, org=1):
        with pytest.raises(ConfigurationError, match=r"paginate\(\) cannot order by a Sum of floats \(RsPage.weight\).* use page\(\)"):
            await m.Book.query().order_by(Related("pages", Sum("weight"))).paginate()


@pytest.mark.parametrize(
    ("total", "value"),
    [
        (Count(), None), (Count(), "x"), (Count(), 2**70), (Count(), 1.5), (Count(), True),
        (Sum("words"), None), (Sum("price"), None), (Sum("price"), "1e60"), (Sum("price"), "nan"), (Sum("price"), "1e999999"),
        (Min("price"), "x"), (Min("price"), "1e30"), (Max("printed"), "x"), (Max("tag"), 3),
    ],
)
async def test_a_forged_total_is_refused(m: _Models, database: Database, total: Any, value: Any) -> None:
    async with context(actor=SYSTEM, org=1):
        with pytest.raises(InvalidInput, match="Invalid cursor"):
            await m.Book.query().order_by(Related("pages", total)).paginate(after=_forged(value))


async def test_text_that_is_not_unicode_is_refused_in_a_cursor(m: _Models, database: Database) -> None:
    """Half a character: valid JSON, and no database driver can write it."""
    async with context(actor=SYSTEM, org=1):
        for order in ("title", Related("shelf", "name"), Related("pages", Max("tag"))):
            with pytest.raises(InvalidInput, match="Invalid cursor"):
                await m.Book.query().order_by(order).paginate(after=_forged("\ud800"))


async def test_a_parents_date_and_decimal(m: _Models, database: Database) -> None:
    org = await make_org("one")
    made = await library(m, org)
    for name, rank in (("Beta", 2), ("Alpha", 1), ("Bare", 0)):
        await set_raw(m.Shelf, made[name], created_at=datetime(2026, 1, 1, 0, 0, rank, 123457, tzinfo=UTC), price=Decimal(f"{rank}.10"))
    for by in ("created_at", "price"):
        query = m.Book.where(shelf=m.Shelf.query())
        assert await names(query.order_by(Related("shelf", by)), org) == "a1 b1 b2"
        assert await names(query.order_by(-Related("shelf", by)), org) == "b1 b2 a1"


async def test_a_total_adds_no_statement(m: _Models, database: Database) -> None:
    from sqlalchemy import event

    org = await make_org("one")
    await library(m, org)
    sent: list[str] = []

    def record(conn: object, cursor: object, statement: str, *rest: object) -> None:
        sent.append(statement)

    async with context(actor=SYSTEM, org=org) as ctx:
        await ctx.session.connection()
        event.listen(database.engine.sync_engine, "before_cursor_execute", record)
        try:
            await m.Shelf.query().order_by(-Related("books.pages", Sum("words")), Related("parent", "name")).paginate()
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", record)
    assert len(sent) == 1
