"""An `OffsetPage` as each renderer gives it (17tnw2btzez): `to_jsonable` and `dumps` (REST and MCP), `to_python`
(a view's template), and the cache's check that a result holds records."""

import json
from decimal import Decimal
from typing import Any

from bast._context import context, system
from bast.cache.actions import _mentions_records  # pyright: ignore[reportPrivateUsage]
from bast.database import Database
from bast.models.query import OffsetPage
from bast.organizations import Organization
from bast.serialization import dumps, to_jsonable, to_python
from tests.support.shop_models import Customer

SYSTEM = system("test")


async def _page(database: Database) -> OffsetPage[Customer]:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="One", slug="one")
        await org.save()
    async with context(actor=SYSTEM, org=org.id):
        for name in ("Ada", "Bob", "Cy"):
            await Customer(name=name, email=f"{name.lower()}@example.com").save()
        return await Customer.query().page(number=1, size=2)


def _expected(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"items": items, "total_count": 3, "page": 1, "page_size": 2, "has_next_page": True}


async def test_to_jsonable_and_dumps_give_the_same_body(database: Database) -> None:
    page = await _page(database)
    rendered = to_jsonable(page)
    assert [item["name"] for item in rendered["items"]] == ["Ada", "Bob"]
    assert rendered == _expected(rendered["items"])
    assert json.loads(dumps(page)) == rendered
    assert list(json.loads(dumps(page))) == ["items", "total_count", "page", "page_size", "has_next_page"]


def test_an_empty_offset_page_renders_with_its_total() -> None:
    page: OffsetPage[Any] = OffsetPage(items=[], total_count=7, page=9, page_size=5, has_next_page=False)
    body = {"items": [], "total_count": 7, "page": 9, "page_size": 5, "has_next_page": False}
    assert to_jsonable(page) == body
    assert json.loads(dumps(page)) == body
    assert to_python(page) == body


async def test_to_python_keeps_the_records_python_values(database: Database) -> None:
    page = await _page(database)
    shown = to_python(page)
    assert [item["name"] for item in shown["items"]] == ["Ada", "Bob"]
    assert {key: value for key, value in shown.items() if key != "items"} == {
        "total_count": 3, "page": 1, "page_size": 2, "has_next_page": True,
    }


def test_a_result_typed_offset_page_holds_records_for_the_cache() -> None:
    assert _mentions_records(OffsetPage[Customer], set())
    assert _mentions_records(OffsetPage, set())
    assert not _mentions_records(Decimal, set())
