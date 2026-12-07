"""Reports through the doors (tests/apps/reportshop.py): REST and GraphQL serve them through the one
pipeline, with their policies and the caller's organization; `Report.run()` does the same for a job."""

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast._context import Actor, context, system
from bast.auth import User, hash_password, issue_access_token
from bast.auth.models import UserRole
from bast.database import engine as bast_db
from bast.errors import InvalidInput, MissingContextError, NotFound, PolicyDenied
from bast.models import registry
from bast.organizations import Membership, Organization
from bast.reports import Column, Count, Report
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")
SECRET = SecretStr("report-door-tests-secret-key-at-least-32-bytes")
APP_MODULE = "tests.apps.reportshop"
REPO = Path(__file__).resolve().parent.parent.parent


def _settings(tmp_path: Path) -> Settings:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/reports.db"
    return Settings(database_url=url, app_key=SECRET)


def _build(tmp_path: Path, features: tuple[str, ...] | None = None) -> Bast:
    """The report shop, imported afresh inside this test's registry snapshot."""
    sys.modules.pop(APP_MODULE, None)
    from tests.apps import reportshop

    return reportshop.create_app(_settings(tmp_path), *(() if features is None else (features,)))


async def _tables(built: Bast) -> AsyncIterator[Bast]:
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    async for built in _tables(_build(tmp_path)):
        yield built


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def make_member(email: str, role: str = "owner", org: int | None = None) -> tuple[int, int, dict[str, str]]:
    """A member of `org` (a new organization when None); returns (organization id, user id, auth headers)."""
    async with context(actor=SYSTEM, org=None):
        if org is None:
            organization = Organization(name=email, slug=email.split("@")[0])
            await organization.save()
            org = organization.id
        user = User(email=email, password_hash=hash_password("correct horse battery"), name="Member")
        await user.save()
        await Membership(user_id=user.id, organization_id=org, role=role).save()
    token = issue_access_token(user.id)
    return org, user.id, {"Authorization": f"Bearer {token}", "X-Organization": str(org)}


async def make_orders(org: int, *orders: tuple[str, str, datetime | None], name: str = "Ada") -> int:
    """A customer of `org` with `orders` (total, status, created_at); returns the customer's id."""
    async with context(actor=SYSTEM, org=org):
        customer = Customer(name=name, email=f"{name.lower()}@x.io")
        await customer.save()
        for total, status, created in orders:
            order = Order(customer_id=customer.id, total=Decimal(total), status=status)
            if created is not None:
                order.created_at = created
            await order.save()
        return customer.id


JAN = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
MAR = datetime(2026, 3, 2, 8, 0, tzinfo=UTC)


async def shop() -> tuple[int, dict[str, str], int]:
    """Two organizations with orders; returns org1, an owner's headers in org1, and org1's customer."""
    other, _, _ = await make_member("other@shop.io")
    await make_orders(other, ("999", "pending", JAN), ("999", "rejected", MAR), name="Zed")
    org, _, auth = await make_member("owner@shop.io")
    customer = await make_orders(org, ("10", "pending", JAN), ("5.50", "pending", MAR), ("20", "approved", MAR))
    return org, auth, customer


ORG1_ROWS = [
    {"status": "approved", "orders": 1, "revenue": "20.00"},
    {"status": "pending", "orders": 2, "revenue": "15.50"},
]


def same_rows(rows: list[dict[str, Any]], expected: list[dict[str, Any]]) -> None:
    """Rows equal, a decimal compared by value (one database keeps a sum's scale, another not)."""
    assert len(rows) == len(expected), rows
    for got, want in zip(rows, expected, strict=True):
        assert {k: v for k, v in got.items() if k != "revenue"} == {k: v for k, v in want.items() if k != "revenue"}
        assert Decimal(got["revenue"]) == Decimal(want["revenue"])


# --- REST -----------------------------------------------------------------------------------------


async def test_rest_rows_report(client: httpx.AsyncClient) -> None:
    _, auth, _ = await shop()
    response = await client.post("/api/reports/orders-by-status", json={}, headers=auth)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["report"] == "orders_by_status" and body["kind"] == "rows" and body["truncated"] is False
    assert [c["key"] for c in body["columns"]] == ["status", "orders", "revenue"]
    assert "series" not in body and "labels" not in body
    same_rows(body["rows"], ORG1_ROWS)  # org2's orders (999 each) never show

    filtered = await client.post("/api/reports/orders-by-status", json={"min_total": "6"}, headers=auth)
    same_rows(filtered.json()["rows"], [ORG1_ROWS[0], {"status": "pending", "orders": 1, "revenue": "10"}])


async def test_rest_series_report(client: httpx.AsyncClient) -> None:
    _, auth, _ = await shop()
    response = await client.post(
        "/api/reports/revenue-by-month", json={"start": "2026-01-01", "end": "2027-01-01"}, headers=auth
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "series" and body["x"] == "month" and "rows" not in body
    assert body["labels"] == ["2026-01-01", "2026-03-01"]
    (series,) = body["series"]
    assert series["key"] == "revenue" and series["type"] == "decimal"
    assert [Decimal(v) for v in series["data"]] == [Decimal("10"), Decimal("25.50")]


async def test_record_parameter_of_another_org_is_not_found(client: httpx.AsyncClient) -> None:
    other, _, _ = await make_member("other@shop.io")
    theirs = await make_orders(other, ("999", "pending", None), name="Zed")
    org, _, auth = await make_member("owner@shop.io")
    mine = await make_orders(org, ("10", "pending", None), ("4", "approved", None))

    response = await client.post("/api/reports/customer-orders", json={"customer_id": theirs}, headers=auth)
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"

    ok = await client.post("/api/reports/customer-orders", json={"customer_id": mine}, headers=auth)
    assert ok.status_code == 200, ok.text
    assert [(r["total"], r["status"]) for r in ok.json()["rows"]] == [("10.00", "pending"), ("4.00", "approved")]


async def test_invalid_parameters_are_validation_error(client: httpx.AsyncClient) -> None:
    _, auth, _ = await shop()
    response = await client.post(
        "/api/reports/revenue-by-month", json={"start": "nope", "end": "2027-01-01"}, headers=auth
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"


# --- GraphQL --------------------------------------------------------------------------------------


async def gql(client: httpx.AsyncClient, query: str, headers: dict[str, str]) -> dict[str, Any]:
    response = await client.post("/graphql", json={"query": query}, headers=headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def codes(body: dict[str, Any]) -> list[str]:
    errors: list[dict[str, Any]] = body.get("errors") or []
    return [error["extensions"]["code"] for error in errors]


async def test_graphql_report_is_a_query_field(client: httpx.AsyncClient) -> None:
    _, auth, _ = await shop()
    body = await gql(client, 'query { ordersByStatus(minTotal: "0") }', auth)
    assert "errors" not in body, body
    data = body["data"]["ordersByStatus"]  # ReportData travels as the JSON scalar
    assert data["kind"] == "rows" and data["report"] == "orders_by_status"
    same_rows(data["rows"], ORG1_ROWS)

    rest = await client.post("/api/reports/orders-by-status", json={"min_total": "0"}, headers=auth)
    assert data["rows"] == rest.json()["rows"]


async def test_policy_denied_on_both_doors(client: httpx.AsyncClient) -> None:
    org, _, _ = await shop()
    _, _, member = await make_member("member@shop.io", role="member", org=org)

    rest = await client.post(
        "/api/reports/revenue-by-month", json={"start": "2026-01-01", "end": "2027-01-01"}, headers=member
    )
    assert rest.status_code == 403, rest.text
    assert rest.json()["error"]["code"] == "forbidden"

    body = await gql(client, 'query { revenueByMonth(start: "2026-01-01", end: "2027-01-01") }', member)
    assert codes(body) == ["forbidden"], body

    # The member may read the report its policy lets any member read.
    allowed = await client.post("/api/reports/orders-by-status", json={}, headers=member)
    assert allowed.status_code == 200, allowed.text


async def test_not_served_without_the_feature(tmp_path: Path) -> None:
    from tests.conftest import ALL_FEATURES

    async for built in _tables(_build(tmp_path, ALL_FEATURES)):
        _, _, auth = await make_member("owner@shop.io")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=built), base_url="http://test") as c:
            response = await c.post("/api/reports/orders-by-status", json={}, headers=auth)
            assert response.status_code == 404, response.text
            body = await gql(c, "query { __schema { queryType { fields { name } } } }", auth)
            names = {field["name"] for field in body["data"]["__schema"]["queryType"]["fields"]}
            assert "ordersByStatus" not in names and "revenueByMonth" not in names


# --- Report.run -----------------------------------------------------------------------------------


async def test_run_from_a_context(app: Bast) -> None:
    from tests.apps.reportshop import OrdersByStatus

    org, _, _ = await shop()
    async with context(actor=SYSTEM, org=org):
        data = await OrdersByStatus.run()
    assert data.kind == "rows" and data.rows is not None
    same_rows(data.rows, ORG1_ROWS)

    with pytest.raises(MissingContextError):
        await OrdersByStatus.run()

    async with context(actor=SYSTEM, org=org):
        with pytest.raises(InvalidInput):
            await OrdersByStatus.run(min_total="x")


async def test_run_checks_the_policy(app: Bast) -> None:
    from tests.apps.reportshop import OrdersByStatus, RevenueByMonth

    org, _, _ = await shop()
    _, user_id, _ = await make_member("member@shop.io", role="member", org=org)
    member = Actor(type="user", id=str(user_id), roles=frozenset({"member"}))
    async with context(actor=member, org=org):
        with pytest.raises(PolicyDenied):
            await RevenueByMonth.run(start=date(2026, 1, 1), end=date(2027, 1, 1))
        assert (await OrdersByStatus.run()).kind == "rows"


# --- truncation, read from the database -----------------------------------------------------------


async def test_aggregate_beyond_max_rows_is_truncated(app: Bast) -> None:
    class PerOrder(Report):
        """One group per order total."""

        policy = "public"
        columns = (Column("total", type="decimal"), Column("n", type="integer"))
        max_rows = 2

        async def query(self, ctx: Any) -> Any:
            return Order.query().aggregate(total="total", n=Count()).order_by("total")

    class PerOrderLimited(PerOrder):
        """At most two groups, by the aggregate's own limit."""

        async def query(self, ctx: Any) -> Any:
            return Order.query().aggregate(total="total", n=Count()).order_by("total").limit(2)

    org = (await make_member("owner@shop.io"))[0]
    await make_orders(org, ("1", "pending", None), ("2", "pending", None), ("3", "pending", None))
    async with context(actor=SYSTEM, org=org):
        over = await PerOrder.run()
        limited = await PerOrderLimited.run()
    assert over.truncated is True and over.rows is not None
    assert [Decimal(r["total"]) for r in over.rows] == [Decimal("1"), Decimal("2")]
    assert limited.truncated is False and limited.rows is not None and len(limited.rows) == 2


# --- several reports in one GraphQL request -------------------------------------------------------


async def test_graphql_several_reports_aliases_and_one_denied(client: httpx.AsyncClient) -> None:
    from tests.support.shop_models import Country

    org, _, _ = await shop()
    async with context(actor=SYSTEM, org=None):
        await Country(name="Ghana", code="GH").save()  # so every report the member may run returns rows
    _, _, member = await make_member("member@shop.io", role="member", org=org)
    body = await gql(
        client,
        """query {
            all: ordersByStatus(minTotal: "0")
            large: ordersByStatus(minTotal: "6")
            revenueByMonth(start: "2026-01-01", end: "2027-01-01")
            countries
        }""",
        member,
    )
    assert codes(body) == ["forbidden"], body  # the member is no manager: only revenueByMonth is refused
    (error,) = body["errors"]
    assert error["path"] == ["revenueByMonth"]
    data = body["data"]
    assert data["revenueByMonth"] is None
    same_rows(data["all"]["rows"], ORG1_ROWS)
    same_rows(data["large"]["rows"], [ORG1_ROWS[0], {"status": "pending", "orders": 1, "revenue": "10"}])
    assert data["countries"]["rows"] == [{"code": "GH", "name": "Ghana"}]


# --- a split series over database rows ------------------------------------------------------------


async def test_rest_split_series_report(client: httpx.AsyncClient) -> None:
    _, auth, _ = await shop()
    response = await client.post("/api/reports/orders-by-month-and-status", json={}, headers=auth)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "series" and body["x"] == "month"
    assert body["labels"] == ["2026-01-01", "2026-03-01"]  # org2's orders never show
    assert [(s["key"], s["label"], s["type"], s["data"]) for s in body["series"]] == [
        ("pending", "pending", "integer", [1, 1]),
        ("approved", "approved", "integer", [None, 1]),  # no approved order in January: a gap
    ]


# --- a global model -------------------------------------------------------------------------------


async def test_report_on_a_global_model_is_the_same_in_every_organization(client: httpx.AsyncClient) -> None:
    from tests.support.shop_models import Country

    async with context(actor=SYSTEM, org=None):
        await Country(name="Nigeria", code="NG").save()
        await Country(name="Ghana", code="GH").save()
    org1, _, auth1 = await make_member("one@shop.io")
    _, _, auth2 = await make_member("two@shop.io")
    expected = [{"code": "GH", "name": "Ghana"}, {"code": "NG", "name": "Nigeria"}]
    for auth in (auth1, auth2):
        response = await client.post("/api/reports/countries", json={}, headers=auth)
        assert response.status_code == 200, response.text
        assert response.json()["rows"] == expected

    from tests.apps.reportshop import Countries

    async with context(actor=SYSTEM, org=org1):
        assert (await Countries.run()).rows == expected


# --- empty data -----------------------------------------------------------------------------------


async def test_empty_data_through_the_doors(client: httpx.AsyncClient) -> None:
    _, _, auth = await make_member("owner@shop.io")  # an organization with no orders

    rows = (await client.post("/api/reports/orders-by-status", json={}, headers=auth)).json()
    assert rows["kind"] == "rows" and rows["rows"] == [] and rows["truncated"] is False
    assert [c["key"] for c in rows["columns"]] == ["status", "orders", "revenue"]

    series = await client.post(
        "/api/reports/revenue-by-month", json={"start": "2026-01-01", "end": "2027-01-01"}, headers=auth
    )
    assert series.status_code == 200, series.text
    body = series.json()
    assert body["labels"] == [] and [(s["key"], s["data"]) for s in body["series"]] == [("revenue", [])]

    split = (await client.post("/api/reports/orders-by-month-and-status", json={}, headers=auth)).json()
    assert split["labels"] == [] and split["series"] == []

    gql_body = await gql(client, "query { ordersByStatus }", auth)
    assert "errors" not in gql_body and gql_body["data"]["ordersByStatus"]["rows"] == []


# --- run() with a record parameter ----------------------------------------------------------------


async def test_run_takes_a_record_parameter_by_id(app: Bast) -> None:
    from tests.apps.reportshop import CustomerOrders

    other, _, _ = await make_member("other@shop.io")
    theirs = await make_orders(other, ("999", "pending", None), name="Zed")
    org, _, _ = await make_member("owner@shop.io")
    mine = await make_orders(org, ("10", "pending", None))
    async with context(actor=SYSTEM, org=org):
        data = await CustomerOrders.run(customer_id=mine)
        assert data.rows is not None and [r["total"] for r in data.rows] == ["10.00"]
        with pytest.raises(NotFound):
            await CustomerOrders.run(customer_id=theirs)


# --- an app without organizations -----------------------------------------------------------------


async def test_reports_in_an_app_without_organizations(tmp_path: Path) -> None:
    async for built in _tables(_build(tmp_path, ("database", "auth", "reports"))):
        from tests.apps.reportshop import OrdersByStatus  # the module the app just imported afresh

        assert "organizations" not in built.features
        await make_orders_anywhere(("10", "pending"), ("20", "approved"), ("5", "pending"))
        async with context(actor=SYSTEM, org=None):
            user = User(email="reader@shop.io", password_hash=hash_password("correct horse battery"), name="Reader")
            await user.save()
            await UserRole(user_id=user.id, role="reader").save()  # an app-wide role: the policy wants one
        auth = {"Authorization": f"Bearer {issue_access_token(user.id)}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=built), base_url="http://test") as c:
            response = await c.post("/api/reports/orders-by-status", json={}, headers=auth)
        assert response.status_code == 200, response.text
        expected = [
            {"status": "approved", "orders": 1, "revenue": "20.00"},
            {"status": "pending", "orders": 2, "revenue": "15.00"},
        ]
        same_rows(response.json()["rows"], expected)

        reader = Actor(type="user", id=str(user.id), roles=frozenset({"reader"}))
        async with context(actor=reader, org=None):
            data = await OrdersByStatus.run()
        assert data.rows is not None
        same_rows(data.rows, expected)


async def make_orders_anywhere(*orders: tuple[str, str]) -> None:
    """Orders (total, status) of one customer, in an app where the shop models are global."""
    async with context(actor=SYSTEM, org=None):
        customer = Customer(name="Ada", email="ada@x.io")
        await customer.save()
        for total, status in orders:
            await Order(customer_id=customer.id, total=Decimal(total), status=status).save()


# --- an app without reports never imports them ---------------------------------------------------


def test_an_app_without_reports_imports_neither_reports_nor_aggregate(tmp_path: Path) -> None:
    """In a new process (here, other tests import both), building an app with every other feature
    leaves `bast.reports` and `bast.models.aggregate` unimported: an app that does not opt in pays nothing."""
    script = """
import sys
from pydantic import SecretStr
from bast import Bast, Settings
from tests.conftest import ALL_FEATURES

Bast(modules=["tests.apps.globalshop"], features=ALL_FEATURES, settings=Settings(
    database_url=sys.argv[1], app_key=SecretStr("fresh-process-secret-key-at-least-32-bytes")))
loaded = sorted(m for m in sys.modules if m.startswith(("bast.reports", "bast.models.aggregate")))
print("loaded:", loaded)
"""
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    result = subprocess.run(
        [sys.executable, "-c", script, f"sqlite+aiosqlite:///{tmp_path}/fresh.db"],
        check=False,
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "loaded: []" in result.stdout, result.stdout
