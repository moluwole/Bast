"""The GraphQL types of a page of a result class (17tnw2bwetg): `<Row>Page` and `<Row>OffsetPage`, or the names the row
class chose, one per class and kind of page."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TypedDict

import pytest
from pydantic import BaseModel, create_model, field_serializer

from bast import Action, ConfigurationError, Context, OffsetPage, Page, graphql_name, policies
from bast._context import Actor, context
from tests.support.shop_models import Customer, Order
from tests.test_graphql_outputs import (  # noqa: F401  # pyright: ignore[reportUnusedImport]  (app_for: a fixture)
    SYSTEM, action, app_for, block, codes, gql, make_member, sdl_for,
)


class MemberRow(BaseModel):
    team_id: int


@dataclass
class MemberData:
    team_id: int


class MemberKeys(TypedDict):
    team_id: int


ROWS = pytest.mark.parametrize("row", [MemberRow, MemberData, MemberKeys])
OFFSET_FIELDS = "totalCount: Int!\n  page: Int!\n  pageSize: Int!\n  hasNextPage: Boolean!"


@ROWS
def test_a_cursor_page_is_an_object_type(row: Any) -> None:
    sdl = sdl_for(action("Members", Page[row]))
    name = row.__name__
    assert f"  members: {name}Page\n" in sdl
    assert block(sdl, f"type {name}Page") == f"  items: [{name}!]!\n  nextCursor: String"
    assert block(sdl, f"type {name}") == "  teamId: Int!"


@ROWS
def test_an_offset_page_is_an_object_type(row: Any) -> None:
    sdl = sdl_for(action("Members", OffsetPage[row] | None))
    name = row.__name__
    assert f"  members: {name}OffsetPage\n" in sdl
    assert block(sdl, f"type {name}OffsetPage") == f"  items: [{name}!]!\n  {OFFSET_FIELDS}"


def test_the_descriptions_are_for_the_client() -> None:
    sdl = sdl_for(action("ByCursor", Page[MemberRow]), action("ByNumber", OffsetPage[MemberRow]))
    assert '"""One page of MemberRow results; `nextCursor` gives the next page."""\ntype MemberRowPage {' in sdl
    assert '"""One numbered page of MemberRow results, with the total."""\ntype MemberRowOffsetPage {' in sdl


def test_one_type_per_class_and_kind_of_page() -> None:
    sdl = sdl_for(
        action("One", MemberRow), action("ByCursor", Page[MemberRow]), action("Again", Page[MemberRow]),
        action("ByNumber", OffsetPage[MemberRow]), action("Listed", list[MemberRow]),
    )
    for header in ("type MemberRow {", "type MemberRowPage {", "type MemberRowOffsetPage {"):
        assert sdl.count(header) == 1, header


# --- names ------------------------------------------------------------------------------------------


def test_the_row_name_the_class_chose_names_its_pages() -> None:
    @graphql_name("Member")
    class Row(BaseModel):
        id: int

    sdl = sdl_for(action("ByCursor", Page[Row]), action("ByNumber", OffsetPage[Row]))
    assert "type MemberPage {\n  items: [Member!]!" in sdl and "type MemberOffsetPage {\n  items: [Member!]!" in sdl


def test_the_class_chooses_its_page_names() -> None:
    @graphql_name(page="MemberFeed", offset_page="MemberList")
    class Row(BaseModel):
        id: int

    class Child(Row):
        pass

    sdl = sdl_for(
        action("ByCursor", Page[Row]), action("ByNumber", OffsetPage[Row]),
        action("KidsByCursor", Page[Child]), action("KidsByNumber", OffsetPage[Child]),
    )
    assert "byCursor: MemberFeed\n" in sdl and "byNumber: MemberList\n" in sdl
    assert "RowPage" not in sdl and "RowOffsetPage" not in sdl
    assert "kidsByCursor: ChildPage\n" in sdl and "kidsByNumber: ChildOffsetPage\n" in sdl  # not inherited


def test_a_name_taken_twice_stops_the_app_naming_both() -> None:
    named_as_a_model = create_model("Order", id=(int, ...))
    with pytest.raises(ConfigurationError, match="GraphQL type name clash: Order .*class.*Order.*model Order"):
        sdl_for(action("Records", list[Order]), action("Rows", Page[named_as_a_model]))

    class MemberRowPage(BaseModel):
        x: int

    with pytest.raises(ConfigurationError, match="clash: MemberRowPage .*page of.*MemberRow.*class.*MemberRowPage"):
        sdl_for(action("Taken", MemberRowPage), action("RowsToo", Page[MemberRow]))

    @graphql_name(page="Same", offset_page="Same")
    class Both(BaseModel):
        x: int

    assert "type Same {" in sdl_for(action("OnePage", Page[Both]))
    with pytest.raises(ConfigurationError, match="clash: Same "):
        sdl_for(action("BothPages", Page[Both]), action("Numbered", OffsetPage[Both]))


# --- what GraphQL cannot follow ---------------------------------------------------------------------


def test_a_row_class_graphql_cannot_follow_is_json_in_a_typed_page() -> None:
    class Odd(BaseModel):
        x: int

        @field_serializer("x")
        def _x(self, value: int) -> str:
            return str(value)

    sdl = sdl_for(action("Odds", OffsetPage[Odd]))
    assert block(sdl, "type OddOffsetPage") == f"  items: [JSON!]!\n  {OFFSET_FIELDS}"


def test_a_page_with_no_valid_name_is_json() -> None:
    unnamed = create_model("not-a-name", id=(int, ...))
    assert "rows: JSON\n" in sdl_for(action("Rows", Page[unnamed]))
    chosen = graphql_name(page="Named")(create_model("not-a-name", id=(int, ...)))
    assert "type Named {\n  items: [JSON!]!" in sdl_for(action("NamedRows", Page[chosen]))


def test_a_page_anywhere_else_stays_json() -> None:
    class Holder(BaseModel):
        page: Page[MemberRow]

    class Tree(BaseModel):
        children: "list[Tree]"

    Holder.model_rebuild()
    sdl = sdl_for(action("Held", Holder), action("Listed", list[Page[MemberRow]]), action("Trees", Page[Tree]))
    assert block(sdl, "type Holder") == "  page: JSON!"
    assert "  listed: [JSON!]\n" in sdl
    assert "MemberRowPage" not in sdl
    assert "type TreePage {\n  items: [Tree!]!" in sdl


# --- over HTTP --------------------------------------------------------------------------------------


async def test_rows_are_shown_and_an_absent_page_is_null(app_for: Any) -> None:  # noqa: F811
    unnamed = create_model("not-a-name", id=(int, ...))
    action("Members", OffsetPage[MemberKeys], OffsetPage([{"team_id": 7, "secret": 1}], 41, 2, 20, True))
    action("Absent", Page[MemberRow] | None, None)
    action("Raw", Page[unnamed], Page([unnamed(id=1)], "c"))
    async with await app_for() as client:
        body = await gql(
            client,
            "{ members { items { teamId } totalCount page pageSize hasNextPage } absent { nextCursor } raw }",
        )
        assert body == {
            "data": {
                "members": {"items": [{"teamId": 7}], "totalCount": 41, "page": 2, "pageSize": 20, "hasNextPage": True},
                "absent": None,
                "raw": {"items": [{"id": 1}], "next_cursor": "c"},
            }
        }


async def test_a_wrong_row_fails_the_root_field(app_for: Any, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    action("Members", Page[MemberRow], Page([{"team_id": "secret"}], None))
    async with await app_for() as client:
        body = await gql(client, "{ members { items { teamId } } }")
        assert codes(body) == ["internal_error"] and body["data"] == {"members": None}
        assert "secret" not in str(body) and "secret" not in caplog.text
        assert "got dict at items[0]" in caplog.text


async def test_a_record_in_a_row_follows_its_policies(app_for: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    class Sale(BaseModel):
        order: Order

    class ShowSales(Action):  # pyright: ignore[reportUnusedClass]
        """Show the sales."""

        policy = "orders.list"
        mutates = False

        async def handle(self, ctx: Context) -> Page[Sale]:
            return (await Order.query().paginate(first=5)).map(lambda order: Sale(order=order))

    async with await app_for() as client:
        org, owner = await make_member("owner@shop.io")
        _, viewer = await make_member("viewer@shop.io", "viewer", org)
        async with context(actor=SYSTEM, org=org.id):
            customer = Customer(name="Ada", email="ada@x.io")
            await customer.save()
            order = Order(customer_id=customer.id, total=Decimal("12.50"))
            await order.save()

        def owners_only(actor: Actor, record: Any | None) -> bool:
            return "owner" in actor.roles

        monkeypatch.setitem(policies._policies, "customers.get", owners_only)  # pyright: ignore[reportPrivateUsage]
        query = "{ showSales { items { order { total customer { name } } } } }"
        allowed = await gql(client, query, owner)
        assert "errors" not in allowed, allowed
        assert allowed["data"]["showSales"]["items"] == [{"order": {"total": "12.50", "customer": {"name": "Ada"}}}]
        denied = await gql(client, query, viewer)
        assert denied["data"]["showSales"]["items"] == [{"order": {"total": "12.50", "customer": None}}]
        assert codes(denied) == ["forbidden"]
