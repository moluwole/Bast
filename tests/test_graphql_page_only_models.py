"""A model that only an action's page shows on GraphQL (17tnw2bwg0j): the app starts and the page is queried, by cursor and
by number (tests/apps/page_only_models.py); a schema that built before is the same, to the letter."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import OffsetPage, Page, Settings
from bast import graphql as graphql_door
from bast._context import context, system
from bast.actions import spec_for
from bast.crud import generate_crud
from bast.testing import TestClient
from tests.support.shop_models import Country, Customer, Order
from tests.test_graphql_outputs import action, block, sdl_for
from tests.testing.conftest import built_app

COUNTRY = "  id: Int!\n  name: String!\n  code: String!\n  createdAt: DateTime!\n  updatedAt: DateTime!"
OFFSET_FIELDS = "totalCount: Int!\n  page: Int!\n  pageSize: Int!\n  hasNextPage: Boolean!"


# --- the schema -------------------------------------------------------------------------------------


@pytest.mark.parametrize("returns", [Page[Country], Page[Country] | None])
def test_a_cursor_page_gives_its_model_fields(returns: Any) -> None:
    sdl = sdl_for(action("AtlasByCursor", returns))
    assert block(sdl, "type Country") == COUNTRY
    assert block(sdl, "type CountryPage") == "  items: [Country!]!\n  nextCursor: String"


@pytest.mark.parametrize("returns", [OffsetPage[Country], OffsetPage[Country] | None])
def test_an_offset_page_gives_its_model_fields(returns: Any) -> None:
    sdl = sdl_for(action("AtlasByNumber", returns))
    assert block(sdl, "type Country") == COUNTRY
    assert block(sdl, "type CountryOffsetPage") == f"  items: [Country!]!\n  {OFFSET_FIELDS}"


def test_both_pages_share_the_model_s_type() -> None:
    sdl = sdl_for(action("AtlasByCursor", Page[Country]), action("AtlasByNumber", OffsetPage[Country]))
    assert sdl.count("type Country {") == 1 and block(sdl, "type Country") == COUNTRY


def test_a_schema_that_built_before_is_unchanged() -> None:
    """A listed model with pages of both kinds and a relation, and one that `list[Model]` shows beside its page."""
    crud = [*generate_crud(Order), *(spec for spec in generate_crud(Customer) if spec.crud_op == "get")]
    custom = [
        action("OrdersByCursor", Page[Order]), action("OrdersByNumber", OffsetPage[Order]),
        action("AtlasByCursor", Page[Country]), action("Atlas", list[Country]),
    ]
    assert str(graphql_door.build_schema([*crud, *(spec_for(one) for one in custom)])) == EXPECTED


# Written by the code before 17tnw2bwg0j.
EXPECTED = '''\
"""A Country record."""
type Country {
  id: Int!
  name: String!
  code: String!
  createdAt: DateTime!
  updatedAt: DateTime!
}

"""
One page of Country records; pass `nextCursor` as `after` for the next.
"""
type CountryPage {
  items: [Country!]!
  nextCursor: String
}

"""A Customer record."""
type Customer {
  id: Int!
  name: String!
  email: String!
  nickname: String
  organizationId: Int!
  createdAt: DateTime!
  updatedAt: DateTime!
}

"""An ISO-8601 date and time with its offset (UTC as `Z`)."""
scalar DateTime

"""
A decimal number as a string (`"12.50"`), or an integer; never a float.
"""
scalar Decimal

"""A Order record."""
type Order {
  id: Int!
  customerId: Int!
  total: Decimal!
  status: String!
  organizationId: Int!
  createdAt: DateTime!
  updatedAt: DateTime!
  customer: Customer
}

"""
One numbered page of Order records, with the total; ask for `page` + 1 for the next.
"""
type OrderOffsetPage {
  items: [Order!]!
  totalCount: Int!
  page: Int!
  pageSize: Int!
  hasNextPage: Boolean!
}

"""One page of Order records; pass `nextCursor` as `after` for the next."""
type OrderPage {
  items: [Order!]!
  nextCursor: String
}

type Query {
  """List orders."""
  orders(first: Int, after: String, customerId: Int, total: Decimal, status: String): OrderPage

  """Get an order by id."""
  order(id: Int!): Order

  """Get a customer by id."""
  customer(id: Int!): Customer

  """OrdersByCursor."""
  ordersByCursor: OrderPage

  """OrdersByNumber."""
  ordersByNumber: OrderOffsetPage

  """AtlasByCursor."""
  atlasByCursor: CountryPage

  """Atlas."""
  atlas: [Country!]
}'''


# --- an app -----------------------------------------------------------------------------------------


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.page_only_models", ("database",), tmp_path, settings) as built:
        async with TestClient(built) as c:
            yield c


async def _save(*records: Any) -> None:
    async with context(actor=system("test"), org=None):
        for record in records:
            await record.save()


async def _lanterns(*names: str) -> None:
    from tests.apps.page_only_models import Lantern, Lighthouse, Shoal

    house, shoal = Lighthouse(name="north"), Shoal(name="reef")
    await _save(house, shoal)
    await _save(*(Lantern(name=name, lighthouse_id=house.id, shoal_id=shoal.id) for name in names))


async def test_a_cursor_page_is_queried(client: TestClient) -> None:
    await _lanterns("a", "b", "c")
    document = "query($after: String) { lanterns(after: $after) { items { name } nextCursor } }"
    first = (await client.graphql(document))["data"]["lanterns"]
    assert first["items"] == [{"name": "a"}, {"name": "b"}] and first["nextCursor"]
    last = (await client.graphql(document, {"after": first["nextCursor"]}))["data"]["lanterns"]
    assert last == {"items": [{"name": "c"}], "nextCursor": None}


async def test_an_offset_page_is_queried(client: TestClient) -> None:
    from tests.apps.page_only_models import Buoy

    await _save(Buoy(name="a"), Buoy(name="b"), Buoy(name="c"))
    document = "query($page: Int) { buoys(page: $page) { items { name } totalCount page pageSize hasNextPage } }"
    first = (await client.graphql(document, {"page": 1}))["data"]["buoys"]
    assert first == {"items": [{"name": "a"}, {"name": "b"}], "totalCount": 3, "page": 1, "pageSize": 2, "hasNextPage": True}
    last = (await client.graphql(document, {"page": 2}))["data"]["buoys"]
    assert last == {"items": [{"name": "c"}], "totalCount": 3, "page": 2, "pageSize": 2, "hasNextPage": False}


async def test_the_page_s_model_reaches_a_served_relation(client: TestClient) -> None:
    await _lanterns("a", "b")
    body = await client.graphql("{ lanterns { items { name lighthouse { name } } } }")
    assert body == {"data": {"lanterns": {"items": [
        {"name": "a", "lighthouse": {"name": "north"}}, {"name": "b", "lighthouse": {"name": "north"}},
    ]}}}


async def test_a_relation_to_a_model_with_nothing_served_is_left_out(client: TestClient) -> None:
    body = await client.graphql('{ lantern: __type(name: "Lantern") { fields { name } } shoal: __type(name: "Shoal") { name } }')
    names = [field["name"] for field in body["data"]["lantern"]["fields"]]
    assert "shoalId" in names and "shoal" not in names
    assert body["data"]["shoal"] is None


async def test_a_page_inside_a_result_class_stays_json(client: TestClient) -> None:
    from tests.apps.page_only_models import Tidelog

    await _save(Tidelog(name="a"))
    body = await client.graphql("{ reportTides { title logs } }")
    report = body["data"]["reportTides"]
    assert report["title"] == "tides"
    assert [log["name"] for log in report["logs"]["items"]] == ["a"] and report["logs"]["next_cursor"] is None
