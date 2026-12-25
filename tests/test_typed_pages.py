"""A `Page` or an `OffsetPage` of a result class (17tnw2bwetg): which return types count, and how the page is checked
and written as JSON. Its GraphQL types are in tests/test_graphql_typed_pages.py, every door in
tests/test_typed_page_doors.py."""

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, TypedDict

import pytest
from pydantic import BaseModel, PlainSerializer, computed_field

from bast import BigInt, ConfigurationError, OffsetPage, Page
from bast.actions import spec_for
from bast.output_types import typed_page
from bast.serialization import JsonRenderer, ResultMismatch, dumps, renderer_for, renderer_of, to_jsonable
from tests.support.shop_models import Customer
from tests.test_graphql_outputs import action


class Row(BaseModel):
    id: int
    name: str = "ada"


@dataclass
class Data:
    id: int


class Keys(TypedDict):
    id: int


class Other(BaseModel):
    x: int


class Holder(BaseModel):
    page: Page[Row]


class MemberPage(Page[Row]):
    pass


class Tree(BaseModel):
    id: int
    children: "list[Tree]" = []


type RowAlias = Row
type PageAlias = OffsetPage[RowAlias]
type Loop = Page[Row] | list[Loop]

TYPED: list[tuple[Any, type, type, bool]] = [
    (Page[Row], Page, Row, False),
    (OffsetPage[Row], OffsetPage, Row, False),
    (Page[Data], Page, Data, False),
    (OffsetPage[Keys], OffsetPage, Keys, False),
    (Page[Row] | None, Page, Row, True),
    (Annotated[Page[Row], "meta"], Page, Row, False),
    (Annotated[Page[Annotated[Row, "meta"]] | None, "meta"], Page, Row, True),
    (PageAlias, OffsetPage, Row, False),
    (PageAlias | None, OffsetPage, Row, True),
]
UNTYPED: list[Any] = [
    None,
    Row,
    Page,
    OffsetPage,
    Page[Any],
    Page[int],
    Page[Customer],
    OffsetPage[Customer] | None,
    Page[dict[str, Any]],
    Page[Row | None],
    Page[Row | Other],
    Page[list[Row]],
    Page[Row] | OffsetPage[Row],
    list[Page[Row]],
    Holder,
    MemberPage,
    Annotated[Page[Row], PlainSerializer(str)],
    Page[Annotated[Row, PlainSerializer(str)]],
    Loop,
]


@pytest.mark.parametrize(("tp", "page", "item", "nullable"), TYPED, ids=repr)
def test_a_page_of_a_result_class_is_typed(tp: Any, page: type, item: type, nullable: bool) -> None:
    found = typed_page(tp)
    assert found is not None
    assert (found.page, found.item, found.nullable) == (page, item, nullable)
    assert isinstance(renderer_for(tp), JsonRenderer)


@pytest.mark.parametrize("tp", UNTYPED, ids=repr)
def test_anything_else_is_not_a_typed_page(tp: Any) -> None:
    assert typed_page(tp) is None


@pytest.mark.parametrize(
    "tp", [Page, OffsetPage, Page[int], Page[Customer], Page[dict[str, Any]]], ids=repr
)
def test_a_page_that_is_not_typed_is_written_as_before(tp: Any) -> None:
    assert renderer_for(tp) is dumps


@pytest.mark.parametrize("tp", [Page[Row | None], list[Page[Row]]], ids=repr)
def test_a_page_of_a_result_class_in_another_form_is_written_by_its_type(tp: Any) -> None:
    """GraphQL shows it as `JSON` (it is no `typed_page`), but a row's hidden field must not leave (17tnw2bwghf)."""
    assert typed_page(tp) is None
    assert isinstance(renderer_for(tp), JsonRenderer)


# --- the body ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("tp", "row"), [(Row, Row(id=1)), (Data, Data(id=1)), (Keys, {"id": 1})])
def test_the_body_has_the_keys_and_order_of_any_page(tp: Any, row: Any) -> None:
    numbered = OffsetPage([row], 41, 2, 20, True)
    assert renderer_for(OffsetPage[tp])(numbered) == dumps(numbered)
    cursor = Page([row], "c")
    assert renderer_for(Page[tp])(cursor) == dumps(cursor)


def test_an_empty_page_and_an_absent_one() -> None:
    assert renderer_for(Page[Row])(Page([], None)) == b'{"items":[],"next_cursor":null}'
    assert renderer_for(Page[Row] | None)(None) == b"null"


def _written(tp: Any, row: Any) -> dict[str, Any]:
    written = json.loads(renderer_for(Page[tp])(Page([row], None)))["items"]
    assert written == json.loads(renderer_for(list[tp])([row]))  # a page's rows are a list's
    return written[0]


def test_a_naive_datetime_is_utc_and_a_decimal_has_no_exponent() -> None:
    class Sale(BaseModel):
        at: datetime
        total: Decimal

    row = Sale(at=datetime(2026, 1, 1), total=Decimal("1E+3"))
    assert _written(Sale, row) == {"at": "2026-01-01T00:00:00Z", "total": "1000"}


def test_an_undeclared_key_or_field_is_not_sent() -> None:
    class More(Row):
        secret: str = "s"

    assert _written(Keys, {"id": 1, "secret": "s"}) == {"id": 1}
    assert _written(Row, More(id=1)) == {"id": 1, "name": "ada"}


def test_numbers_in_a_typeddict_row_are_spelled_by_their_type() -> None:
    class Count(TypedDict):
        big: BigInt
        ratio: float

    assert _written(Count, {"big": 5, "ratio": 2}) == {"big": "5", "ratio": 2.0}
    assert b'"ratio":2.0' in renderer_for(Page[Count])(Page([{"big": 5, "ratio": 2}], None))


def test_a_row_class_may_hold_itself_or_a_page() -> None:
    assert _written(Tree, Tree(id=1, children=[Tree(id=2)])) == {"id": 1, "children": [{"id": 2, "children": []}]}
    inner = Page([Row(id=1)], "c")
    assert _written(Holder, Holder(page=inner)) == {"page": to_jsonable(inner)}


# --- what is refused --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tp", "value", "message"),
    [
        (Page[Row], Page([Row(id=1), {"id": "secret"}], None), "expected Row, got dict at items[1]"),
        (Page[Row], Page([None], None), "expected Row, got NoneType at items[0]"),
        (Page[Keys], Page([{}], None), "at items[0].id"),
        (Page[Keys], Page([{"id": "secret"}], None), "expected int, got str at items[0].id"),
        (Page[Row], Page([Customer(name="secret")], None), "expected Row, got Customer at items[0]"),
        (Page[Row], Page((Row(id=1),), None), "got tuple at items"),
        (Page[Row], Page([], 3), "got int at next_cursor"),
        (OffsetPage[Row], OffsetPage([], "secret", 1, 1, False), "expected int, got str at total_count"),
        (OffsetPage[Row], OffsetPage([], None, 1, 1, False), "expected int, got NoneType at total_count"),
        (OffsetPage[Row], {"items": []}, "got dict"),
        (Page[Row], None, "got NoneType"),
    ],
)
def test_a_page_that_does_not_match_is_refused_by_position(tp: Any, value: Any, message: str) -> None:
    render = renderer_for(tp)
    assert isinstance(render, JsonRenderer)
    for check in (render, render.verify):
        with pytest.raises(ResultMismatch) as refused:
            check(value)
        assert message in str(refused.value)
        assert "secret" not in str(refused.value)


# --- a row class that cannot be written, at start ---------------------------------------------------


class JsonOnly(BaseModel):
    at: Annotated[int, PlainSerializer(str, when_used="json")]


class Unresolved(TypedDict):
    x: "Nowhere"  # type: ignore[name-defined]  # noqa: F821


@pytest.mark.parametrize("row", [JsonOnly, Unresolved])
def test_a_row_class_that_cannot_be_written_is_refused_naming_the_action(row: Any) -> None:
    spec = spec_for(action("ShowRows", OffsetPage[row]))
    with pytest.raises(ConfigurationError, match=r"ShowRows \(show_rows\)"):
        renderer_of(spec)


class Faulty(BaseModel):
    id: int

    @computed_field
    @property
    def broken(self) -> int:
        raise AttributeError("the app's own")


def test_an_attribute_error_of_the_apps_own_is_not_called_a_mismatch() -> None:
    with pytest.raises(AttributeError, match="the app's own"):
        JsonRenderer(Page[Faulty])(Page([Faulty(id=1)], None))
