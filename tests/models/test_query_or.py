"""OR and grouping in queries (`bast.Q`, 17tnw2bv7wd): the organization filter and the scopes still wrap them."""

import pytest

import bast
from bast import Q
from bast._context import Actor, context, system
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput
from bast.models.aggregate import Count
from bast.models.query import Query
from bast.organizations import Organization
from bast.policies import scope
from tests.support.shop_models import Customer

SYSTEM = system("test")


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def make_customers(org_id: int, *people: tuple[str, str, str | None]) -> dict[str, int]:
    async with context(actor=SYSTEM, org=org_id):
        ids: dict[str, int] = {}
        for name, email, nickname in people:
            customer = Customer(name=name, email=email, nickname=nickname)
            await customer.save()
            ids[name] = customer.id
        return ids


PEOPLE = (
    ("Ada", "ada@example.com", None),
    ("Bob", "bob@lovelace.org", "bobby"),
    ("Cy", "cy@example.com", "lovelace"),
    ("Di", "di@example.com", None),
)


def test_q_is_exported_from_bast() -> None:
    assert bast.Q is Q


async def test_or_matches_rows_that_match_either_filter(database: Database) -> None:
    org = await make_org("one")
    ids = await make_customers(org, *PEOPLE)
    async with context(actor=SYSTEM, org=org):
        query = Customer.where(Q(name__contains="ada") | Q(email__contains="lovelace"))
        found = await query.order_by("id").get()
    assert [c.id for c in found] == [ids["Ada"], ids["Bob"]]


async def test_and_groups_inside_an_or(database: Database) -> None:
    org = await make_org("one")
    ids = await make_customers(org, *PEOPLE)
    async with context(actor=SYSTEM, org=org):
        # (name has "y" AND has a nickname) OR email has "ada"
        group = (Q(name__contains="y") & Q(nickname__isnull=False)) | Q(email__contains="ada")
        found = await Customer.where(group).order_by("id").get()
    assert [c.id for c in found] == [ids["Ada"], ids["Cy"]]


async def test_q_and_keyword_filters_are_combined_with_and(database: Database) -> None:
    org = await make_org("one")
    ids = await make_customers(org, *PEOPLE)
    async with context(actor=SYSTEM, org=org):
        query = Customer.query().where(Q(name="Ada") | Q(name="Bob"), nickname="bobby")
        assert [c.id for c in await query.get()] == [ids["Bob"]]


async def test_one_q_holding_several_filters_ands_them(database: Database) -> None:
    org = await make_org("one")
    ids = await make_customers(org, *PEOPLE)
    async with context(actor=SYSTEM, org=org):
        query = Customer.where(Q(name="Bob", nickname="bobby") | Q(name="Di"))
        assert [c.id for c in await query.order_by("id").get()] == [ids["Bob"], ids["Di"]]


async def test_an_or_never_reaches_another_organization(database: Database) -> None:
    mine, theirs = await make_org("one"), await make_org("two")
    ids = await make_customers(mine, ("Ada", "ada@example.com", None))
    await make_customers(theirs, ("Ada", "ada@other.org", None), ("Bob", "bob@other.org", None))
    async with context(actor=SYSTEM, org=mine):
        query = Customer.where(Q(name="Ada") | Q(name="Bob"))
        assert [c.id for c in await query.get()] == [ids["Ada"]]
        assert await query.count() == 1
        page = await query.paginate(first=10)
        assert [c.id for c in page.items] == [ids["Ada"]]
        (row,) = await query.aggregate(n=Count()).get()
        assert row["n"] == 1


async def test_a_scope_still_narrows_an_or(database: Database) -> None:
    org = await make_org("one")
    ids = await make_customers(org, *PEOPLE)

    @scope(Customer)
    def no_nicknames(actor: Actor, query: Query[Customer]) -> Query[Customer]:
        return query.where(nickname__isnull=True)

    clerk = Actor(type="user", id="7", roles=frozenset())
    async with context(actor=clerk, org=org):
        query = Customer.where(Q(name="Ada") | Q(name="Bob"))
        assert [c.id for c in await query.get()] == [ids["Ada"]]


async def test_a_scope_may_use_q_itself(database: Database) -> None:
    org = await make_org("one")
    ids = await make_customers(org, *PEOPLE)

    @scope(Customer)
    def ada_or_di(actor: Actor, query: Query[Customer]) -> Query[Customer]:
        return query.where(Q(name="Ada") | Q(name="Di"))

    clerk = Actor(type="user", id="7", roles=frozenset())
    async with context(actor=clerk, org=org):
        assert [c.id for c in await Customer.query().order_by("id").get()] == [ids["Ada"], ids["Di"]]


def test_an_unknown_field_in_q_is_invalid_input() -> None:
    with pytest.raises(InvalidInput) as caught:
        Customer.where(Q(name="Ada") | Q(colour="red"))
    assert caught.value.details == {"colour": [{"code": "unknown_field", "message": "Unknown field of Customer"}]}


def test_a_bad_value_in_q_is_invalid_input() -> None:
    with pytest.raises(InvalidInput) as caught:
        Customer.where(Q(name="Ada") | Q(id="seven"))
    assert caught.value.details == {"id": [{"code": "invalid_value", "message": "Invalid value"}]}


def test_an_empty_q_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="Q needs at least one filter"):
        Q()


def test_q_combines_only_with_q() -> None:
    with pytest.raises(TypeError):
        Q(name="Ada") | {"name": "Bob"}  # type: ignore[operator]  # pyright: ignore[reportOperatorIssue,reportUnusedExpression]
    with pytest.raises(TypeError):
        Q(name="Ada") & "name=Bob"  # type: ignore[operator]  # pyright: ignore[reportOperatorIssue,reportUnusedExpression]


def test_where_takes_only_q_positionally() -> None:
    with pytest.raises(TypeError, match="bast.Q"):
        Customer.where({"name": "Ada"})  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def test_q_has_no_negation() -> None:
    with pytest.raises(TypeError):
        ~Q(name="Ada")  # type: ignore[operator]  # pyright: ignore[reportOperatorIssue,reportUnusedExpression]
