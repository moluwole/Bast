"""The generated GraphQL door (tests/apps/minishop.py served at /graphql)."""

import asyncio
import logging
import os
import re
import sys
from collections.abc import AsyncIterator, Generator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from bast import Action, Bast, Context, Settings, policy, run_action, scope
from bast.database import engine as bast_db
from bast import graphql as graphql_door
from bast import policies
from bast.actions import registry as action_registry
from bast.auth import User, hash_password, issue_access_token
from bast._context import Actor, context, current_context, system
from bast.errors import Busy, ConfigurationError, RateLimited
from bast.models import registry
from bast.models.query import Query
from bast.organizations import Membership, Organization
from tests.conftest import ALL_FEATURES
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.support.caller_counts import RequestCounts, count_caller_queries, count_request_queries
from tests.support.log_output import log_output
from tests.support.shop_models import Customer, Order, OrderItem

SYSTEM = system("test")
SECRET = SecretStr("graphql-tests-secret-key-at-least-32-bytes")
APP_MODULE = "tests.apps.minishop"


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/graphql.db"
    return Settings(database_url=url, app_key=SECRET, **overrides)


def _fresh_import() -> None:
    sys.modules.pop(APP_MODULE, None)


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    _fresh_import()
    built = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))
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
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def make_member(email: str, role: str = "owner") -> tuple[int, dict[str, str]]:
    """An organization and a member of it; returns (organization id, auth headers)."""
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=email, slug=email.split("@")[0])
        await org.save()
        user = User(email=email, password_hash=hash_password("correct horse battery"), name="Member")
        await user.save()
        await Membership(user_id=user.id, organization_id=org.id, role=role).save()
    token = issue_access_token(user.id)
    return org.id, {"Authorization": f"Bearer {token}", "X-Organization": str(org.id)}


async def add_member(org: int, email: str, role: str) -> dict[str, str]:
    """Another member of an existing organization; returns their auth headers."""
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password("correct horse battery"), name="Member")
        await user.save()
        await Membership(user_id=user.id, organization_id=org, role=role).save()
    return {"Authorization": f"Bearer {issue_access_token(user.id)}", "X-Organization": str(org)}


async def make_order(org: int, total: str = "12.50", name: str = "Ada", nickname: str | None = None) -> int:
    async with context(actor=SYSTEM, org=org):
        customer = Customer(name=name, email=f"{name.lower()}@x.io", nickname=nickname)
        await customer.save()
        order = Order(customer_id=customer.id, total=Decimal(total))
        await order.save()
        return order.id


async def gql(
    client: httpx.AsyncClient, query: str, headers: dict[str, str] | None = None, **variables: Any
) -> dict[str, Any]:
    response = await client.post("/graphql", json={"query": query, "variables": variables}, headers=headers or {})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def codes(body: dict[str, Any]) -> list[str]:
    return [error["extensions"]["code"] for error in body.get("errors") or []]


# --- queries and mutations ------------------------------------------------------------------------


async def test_query_list_and_get(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    first = await make_order(org, "12.5", name="Ada")
    await make_order(org, "3", name="Bob")

    listed = await gql(
        client,
        "{ orders(first: 1) { items { id total status customerId organizationId createdAt } nextCursor } }",
        auth,
    )
    assert "errors" not in listed, listed
    page = listed["data"]["orders"]
    assert page["items"] == [
        {
            "id": first,
            "total": "12.50",
            "status": "pending",
            "customerId": page["items"][0]["customerId"],
            "organizationId": org,
            "createdAt": page["items"][0]["createdAt"],
        }
    ]
    assert page["items"][0]["createdAt"].endswith("Z")
    cursor = page["nextCursor"]
    assert isinstance(cursor, str)
    rest = await gql(client, "query($after: String) { orders(after: $after) { items { total } nextCursor } }", auth, after=cursor)
    assert rest["data"]["orders"] == {"items": [{"total": "3.00"}], "nextCursor": None}

    filtered = await gql(client, '{ customers(name: "Bob") { items { name email nickname } } }', auth)
    assert filtered["data"]["customers"]["items"] == [{"name": "Bob", "email": "bob@x.io", "nickname": None}]

    fetched = await gql(client, "query($id: Int!) { order(id: $id) { id total } }", auth, id=first)
    assert fetched["data"]["order"] == {"id": first, "total": "12.50"}

    counted = await gql(client, "{ countOrders }", auth)
    assert counted["data"] == {"countOrders": 2}


async def test_mutation_resource_action(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    order_id = await make_order(org)

    approved = await gql(
        client,
        "mutation($id: Int!) { approveOrder(orderId: $id, note: \"fine\") { id status } }",
        auth,
        id=order_id,
    )
    assert "errors" not in approved, approved
    assert approved["data"]["approveOrder"] == {"id": order_id, "status": "approved"}

    created = await gql(client, 'mutation { createCustomer(name: "Cy", email: "cy@x.io") { id name nickname } }', auth)
    customer_id = created["data"]["createCustomer"]["id"]
    assert created["data"]["createCustomer"]["nickname"] is None

    patched = await gql(
        client, 'mutation($id: Int!) { updateCustomer(id: $id, nickname: "Cee") { name nickname } }', auth, id=customer_id
    )
    assert patched["data"]["updateCustomer"] == {"name": "Cy", "nickname": "Cee"}

    checkout = await gql(
        client, 'mutation($id: Int!) { checkout(customerId: $id, total: "3.10") { total customer { name } } }', auth, id=customer_id
    )
    assert "errors" not in checkout, checkout
    assert checkout["data"]["checkout"] == {"total": "3.10", "customer": {"name": "Cy"}}

    # (Cy now has an order, so delete a customer without one.)
    spare = await gql(client, 'mutation { createCustomer(name: "Di", email: "di@x.io") { id } }', auth)
    spare_id = spare["data"]["createCustomer"]["id"]
    deleted = await gql(client, "mutation($id: Int!) { deleteCustomer(id: $id) }", auth, id=spare_id)
    assert deleted["data"] == {"deleteCustomer": True}
    gone = await gql(client, "query($id: Int!) { customer(id: $id) { id } }", auth, id=spare_id)
    assert codes(gone) == ["not_found"]

    # Mutations are audited like any other door, with via="graphql".
    async with context(actor=SYSTEM, org=None):
        from bast.audit import AuditEntry

        vias = {entry.via for entry in await AuditEntry.query().get() if entry.action != "context"}
    assert vias == {"graphql"}


async def test_error_extensions_code(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("viewer@shop.io", role="viewer")
    order_id = await make_order(org)

    denied = await gql(client, "mutation($id: Int!) { approveOrder(orderId: $id) { id } }", auth, id=order_id)
    assert denied["data"] == {"approveOrder": None}  # root fields are nullable: the error is in `errors`
    assert denied["errors"][0]["message"] == "You are not allowed to do this"
    assert denied["errors"][0]["extensions"] == {"code": "forbidden"}
    assert denied["errors"][0]["path"] == ["approveOrder"]

    _, owner = await make_member("owner@shop.io")
    invalid = await gql(client, 'mutation { checkout(customerId: 1, total: "lots") { id } }', owner)
    assert codes(invalid) == ["bad_request"]  # the `Decimal` scalar refuses it before the action runs (validation_error: test_graphql_inputs)

    unauthenticated = await gql(client, "{ countOrders }", {"Authorization": "Bearer nope"})
    assert codes(unauthenticated) == ["unauthenticated"]

    anonymous = await gql(client, "{ customers { items { id } } }")
    assert codes(anonymous) == ["forbidden"]

    # Another organization's record is not found, never forbidden.
    other_org, _ = await make_member("other@shop.io")
    theirs = await make_order(other_org)
    hidden = await gql(client, "query($id: Int!) { order(id: $id) { id } }", owner, id=theirs)
    assert codes(hidden) == ["not_found"]

    # Errors in the query itself.
    syntax = await gql(client, "{ orders(", owner)
    assert codes(syntax) == ["bad_request"]
    unknown = await gql(client, "{ nothingHere }", owner)
    assert codes(unknown) == ["bad_request"]


async def test_unhandled_exception_is_masked_and_logged(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="bast.graphql"):
        body = await gql(client, "{ explode }")
    assert body["errors"] == [
        {
            "message": "Internal server error",
            "locations": [{"line": 1, "column": 3}],
            "path": ["explode"],
            "extensions": {"code": "internal_error"},
        }
    ]
    assert body["data"] == {"explode": None}
    logged = [r for r in caplog.records if r.name == "bast.graphql"]
    assert logged and logged[0].exc_info is not None
    assert "secret-detail-1234" in str(logged[0].exc_info[1])


async def test_public_action_ignores_org_header(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    anon = await gql(client, "{ ping }", {"X-Organization": str(org)})
    assert anon["data"]["ping"] == {"reply": "pong", "organization_id": None, "actor": "anonymous"}
    signed = await gql(client, '{ ping(message: "hi") countOrders }', auth)
    assert signed["data"] == {"ping": {"reply": "hi", "organization_id": None, "actor": "user"}, "countOrders": 0}
    bad = await gql(client, "{ ping }", {"Authorization": "Bearer nope"})
    assert codes(bad) == ["unauthenticated"]

    login = await gql(
        client,
        'mutation { login(email: "owner@shop.io", password: "correct horse battery") { accessToken refreshToken } }',
        {"X-Organization": "999"},
    )
    assert "errors" not in login, login
    assert login["data"]["login"]["accessToken"] and login["data"]["login"]["refreshToken"]


async def test_public_and_other_fields_in_one_request_resolve_their_own_caller(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-request caller cache is keyed by what resolving reads of the field's action (public or
    not): a public field never reuses the caller (or the refusal) resolved for another field."""
    org, auth = await make_member("owner@shop.io")
    await make_order(org)
    publicness: list[bool] = []
    real = graphql_door.resolve_caller

    async def spy(spec: Any, headers: Any, settings: Any, **options: Any) -> Any:
        publicness.append(spec.policy == "public")
        return await real(spec, headers, settings, **options)

    monkeypatch.setattr(graphql_door, "resolve_caller", spy)

    with count_caller_queries(app.database.engine) as counts:
        signed = await gql(client, "{ a: countOrders p: ping b: countOrders q: ping }", auth)
    assert "errors" not in signed, signed
    # One lookup (one connection, one query) for each kind of caller resolved.
    assert (counts.caller_checkouts, counts.caller_statements) == (2, 2)
    assert counts.lookups == ["caller.resolve", "caller.resolve"]
    assert signed["data"]["a"] == signed["data"]["b"] == 1
    assert signed["data"]["p"] == {"reply": "pong", "organization_id": None, "actor": "user"}
    assert sorted(publicness) == [False, True]  # once per kind, whatever the number of fields

    # The non-public field is refused (an organization without credentials); the public one,
    # resolved without the header, still answers.
    anon = await gql(client, "{ countOrders ping }", {"X-Organization": str(org)})
    assert codes(anon) == ["unauthenticated"]
    assert anon["data"] == {"countOrders": None, "ping": {"reply": "pong", "organization_id": None, "actor": "anonymous"}}


async def test_duplicate_org_header_is_rejected(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    headers = [("Authorization", auth["Authorization"]), ("X-Organization", str(org)), ("x-organization", str(org))]
    response = await client.post("/graphql", json={"query": "{ countOrders }"}, headers=headers)
    assert codes(response.json()) == ["validation_error"]


# --- nested relations (Review Focus 4) ------------------------------------------------------------


async def test_nested_relation_respects_org_scope(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    other_org, _ = await make_member("other@shop.io")
    order_id = await make_order(org)
    async with context(actor=SYSTEM, org=other_org):
        foreign = Customer(name="Mallory", email="m@evil.io")
        await foreign.save()
    # Smuggle the other organization's customer onto this order behind the framework's back.
    async with context(actor=SYSTEM, org=org):
        ctx = current_context()
        await ctx.session.execute(update(Order.__table__).where(Order.__table__.c.id == order_id).values(customer_id=foreign.id))

    body = await gql(client, "query($id: Int!) { order(id: $id) { id customerId customer { name email } } }", auth, id=order_id)
    assert "errors" not in body, body
    assert body["data"]["order"] == {"id": order_id, "customerId": foreign.id, "customer": None}
    assert "Mallory" not in str(body)

    listed = await gql(client, "{ orders { items { customer { name } } } }", auth)
    assert listed["data"]["orders"]["items"] == [{"customer": None}]


async def test_nested_relation_respects_policy_scope(client: httpx.AsyncClient) -> None:
    org, owner = await make_member("owner@shop.io")
    viewer = await add_member(org, "viewer@shop.io", "viewer")
    secret_order = await make_order(org, name="Vip", nickname="secret")
    plain_order = await make_order(org, name="Ada")

    @scope(Customer)
    def _hide_vips(actor: Actor, query: Query[Customer]) -> Query[Customer]:
        return query if "owner" in actor.roles else query.where(nickname__isnull=True)

    query = "query($id: Int!) { order(id: $id) { customer { name } } }"
    assert (await gql(client, query, owner, id=secret_order))["data"]["order"] == {"customer": {"name": "Vip"}}
    hidden = await gql(client, query, viewer, id=secret_order)
    assert "errors" not in hidden, hidden
    assert hidden["data"]["order"] == {"customer": None}
    visible = await gql(client, query, viewer, id=plain_order)
    assert visible["data"]["order"] == {"customer": {"name": "Ada"}}


async def test_nested_relation_checks_target_get_policy(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, owner = await make_member("owner@shop.io")
    viewer = await add_member(org, "viewer@shop.io", "viewer")
    order_id = await make_order(org)

    def owners_only(actor: Actor, record: Any | None) -> bool:
        return "owner" in actor.roles

    monkeypatch.setitem(policies._policies, "customers.get", owners_only)  # pyright: ignore[reportPrivateUsage]
    query = "query($id: Int!) { order(id: $id) { id customer { name } } }"
    assert (await gql(client, query, owner, id=order_id))["data"]["order"]["customer"] == {"name": "Ada"}
    denied = await gql(client, query, viewer, id=order_id)
    assert denied["data"]["order"] == {"id": order_id, "customer": None}
    assert codes(denied) == ["forbidden"]
    assert denied["errors"][0]["path"] == ["order", "customer"]


async def add_items(org: int, order_id: int, skus: str) -> None:
    async with context(actor=SYSTEM, org=org):
        for sku in skus:
            await OrderItem(order_id=order_id, sku=sku, quantity=1, unit_price=Decimal("1")).save()


async def test_has_many_relation_respects_org_scope(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    other_org, _ = await make_member("other@shop.io")
    order_id = await make_order(org)
    other_order = await make_order(other_org, name="Mallory")
    await add_items(org, order_id, "A")
    await add_items(other_org, other_order, "X")
    # Smuggle the other organization's item onto this order behind the framework's back.
    async with context(actor=SYSTEM, org=org):
        ctx = current_context()
        await ctx.session.execute(update(OrderItem.__table__).values(order_id=order_id))

    body = await gql(client, "query($id: Int!) { order(id: $id) { items { sku order { id } } } }", auth, id=order_id)
    assert "errors" not in body, body
    assert body["data"]["order"]["items"] == [{"sku": "A", "order": {"id": order_id}}]


async def test_has_many_relation_respects_policy_scope(client: httpx.AsyncClient) -> None:
    org, owner = await make_member("owner@shop.io")
    viewer = await add_member(org, "viewer@shop.io", "viewer")
    order_id = await make_order(org)
    await add_items(org, order_id, "AS")

    @scope(OrderItem)
    def _hide_s(actor: Actor, query: Query[OrderItem]) -> Query[OrderItem]:
        return query if "owner" in actor.roles else query.where(sku__in=["A"])

    query = "query($id: Int!) { order(id: $id) { items { sku } } }"
    seen = await gql(client, query, owner, id=order_id)
    assert [i["sku"] for i in seen["data"]["order"]["items"]] == ["A", "S"]
    hidden = await gql(client, query, viewer, id=order_id)
    assert "errors" not in hidden, hidden
    assert hidden["data"]["order"]["items"] == [{"sku": "A"}]


async def test_has_many_relation_is_capped(app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    org, auth = await make_member("owner@shop.io")
    order_id = await make_order(org)
    await add_items(org, order_id, "ABCDE")
    monkeypatch.setattr(app.settings, "max_page_size", 3)
    body = await gql(client, "query($id: Int!) { order(id: $id) { items { sku } } }", auth, id=order_id)
    assert [i["sku"] for i in body["data"]["order"]["items"]] == ["A", "B", "C"]


# --- batched relation loading (17tnw2bpq1c) -------------------------------------------------------


async def test_has_many_cap_is_per_parent_in_a_batch(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, auth = await make_member("owner@shop.io")
    for name, skus in (("Ada", "ABCDE"), ("Bob", "FG"), ("Cy", "HIJK")):
        await add_items(org, await make_order(org, name=name), skus)
    monkeypatch.setattr(app.settings, "max_page_size", 3)
    with count_request_queries(app.database.engine) as counts:
        body = await gql(client, "{ orders { items { items { sku } } } }", auth)
    assert "errors" not in body, body
    got = [[i["sku"] for i in o["items"]] for o in body["data"]["orders"]["items"]]
    assert got == [["A", "B", "C"], ["F", "G"], ["H", "I", "J"]]
    assert relation_statements(counts) == {"items": 1}


def relation_statements(counts: RequestCounts) -> dict[str, int]:
    """The statements each relation field's loads cost, by relation name."""
    return {label.removeprefix("relation "): n for label, n in counts.by_label.items() if label.startswith("relation ")}


async def make_orders_with_items(org: int, names: str) -> None:
    for name in names:
        order_id = await make_order(org, name=name * 3)
        await add_items(org, order_id, "XY")


async def test_relation_statements_do_not_grow_with_rows(app: Bast, client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    query = "{ orders { items { customer { name } items { sku } } } }"
    await make_orders_with_items(org, "AB")
    with count_request_queries(app.database.engine) as counts2:
        small = await gql(client, query, auth)
    assert "errors" not in small, small
    assert [o["customer"]["name"] for o in small["data"]["orders"]["items"]] == ["AAA", "BBB"]
    assert [[i["sku"] for i in o["items"]] for o in small["data"]["orders"]["items"]] == [["X", "Y"]] * 2

    await make_orders_with_items(org, "CDEF")
    with count_request_queries(app.database.engine) as counts6:
        large = await gql(client, query, auth)
    assert "errors" not in large, large
    assert [o["customer"]["name"] for o in large["data"]["orders"]["items"]] == ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
    assert [[i["sku"] for i in o["items"]] for o in large["data"]["orders"]["items"]] == [["X", "Y"]] * 6
    assert relation_statements(counts2) == relation_statements(counts6) == {"customer": 1, "items": 1}
    assert counts6.statements == counts2.statements


async def test_nested_batches_per_level(app: Bast, client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    query = "{ orders { items { items { order { customer { name } } } } } }"
    await make_orders_with_items(org, "AB")
    with count_request_queries(app.database.engine) as counts2:
        small = await gql(client, query, auth)
    assert "errors" not in small, small
    await make_orders_with_items(org, "CD")
    with count_request_queries(app.database.engine) as counts4:
        large = await gql(client, query, auth)
    assert "errors" not in large, large
    names = [[i["order"]["customer"]["name"] for i in o["items"]] for o in large["data"]["orders"]["items"]]
    assert names == [["AAA"] * 2, ["BBB"] * 2, ["CCC"] * 2, ["DDD"] * 2]
    assert relation_statements(counts4) == {"items": 1, "order": 1, "customer": 1}
    assert counts4.statements == counts2.statements


async def test_batched_get_policy_refuses_per_row(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, auth = await make_member("owner@shop.io")
    for name in ("Ada", "Bob", "Ada"):
        await make_order(org, name=name)

    def only_ada(actor: Actor, record: Any | None) -> bool:
        return record is not None and record.name == "Ada"

    monkeypatch.setitem(policies._policies, "customers.get", only_ada)  # pyright: ignore[reportPrivateUsage]
    with count_request_queries(app.database.engine) as counts:
        body = await gql(client, "{ orders { items { id customer { name } } } }", auth)
    assert [item["customer"] for item in body["data"]["orders"]["items"]] == [{"name": "Ada"}, None, {"name": "Ada"}]
    assert codes(body) == ["forbidden"]
    assert body["errors"][0]["path"] == ["orders", "items", 1, "customer"]
    assert relation_statements(counts) == {"customer": 1}


async def test_batched_scope_hides_per_row(app: Bast, client: httpx.AsyncClient) -> None:
    org, _ = await make_member("owner@shop.io")
    viewer = await add_member(org, "viewer@shop.io", "viewer")
    await make_order(org, name="Ada")
    await make_order(org, name="Vip", nickname="secret")
    await make_order(org, name="Bob")

    @scope(Customer)
    def _hide_vips(actor: Actor, query: Query[Customer]) -> Query[Customer]:
        return query if "owner" in actor.roles else query.where(nickname__isnull=True)

    with count_request_queries(app.database.engine) as counts:
        body = await gql(client, "{ orders { items { customer { name } } } }", viewer)
    assert "errors" not in body, body
    assert [item["customer"] for item in body["data"]["orders"]["items"]] == [{"name": "Ada"}, None, {"name": "Bob"}]
    assert relation_statements(counts) == {"customer": 1}


async def test_failed_batch_fails_each_row_and_logs_once(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    org, auth = await make_member("owner@shop.io")
    for name in ("Ada", "Bob"):
        await make_order(org, name=name)
    from bast.models import persistence

    async def broken(records: Any, name: str) -> Any:
        raise RuntimeError("database fell over")

    monkeypatch.setattr(persistence, "load_related", broken)
    with caplog.at_level(logging.ERROR, logger="bast.graphql"):
        body = await gql(client, "{ orders { items { id customer { name } } } }", auth)
    assert [item["customer"] for item in body["data"]["orders"]["items"]] == [None, None]
    assert codes(body) == ["internal_error", "internal_error"]
    assert "database fell over" not in str(body)
    assert [r.getMessage() for r in caplog.records] == ["Unhandled error in relation customer"]


class _Locked(Exception):
    """A driver error saying the database is locked (SQLite's busy timeout)."""


class _Canceled(Exception):
    """A driver error for a statement PostgreSQL stopped at its bound (SQLSTATE 57014, query_canceled)."""

    pgcode = "57014"


@pytest.mark.parametrize(
    "driver_error",
    [_Locked("database is locked"), _Canceled("canceling statement due to statement timeout")],
    ids=["lock-wait", "statement-stopped"],
)
async def test_a_relation_load_the_database_refused_as_busy_is_busy_per_row(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, driver_error: Exception
) -> None:
    """The session provider tells a lock wait or a stopped statement from other errors (`translate_error`, as for an
    action): the door answers each row `busy`, retryable, and logs the refusal's names, never its bound values."""
    org, auth = await make_member("owner@shop.io")
    for name in ("Ada", "Bob"):
        await make_order(org, name=name)
    from sqlalchemy.exc import OperationalError

    from bast.models import persistence

    async def refused(records: Any, name: str) -> Any:
        statement = "SELECT * FROM customers WHERE id IN (?)"
        raise OperationalError(statement, ("secret-person@example.com",), driver_error)

    monkeypatch.setattr(persistence, "load_related", refused)
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        body = await gql(client, "{ orders { items { id customer { name } } } }", auth)
    assert [item["customer"] for item in body["data"]["orders"]["items"]] == [None, None]
    assert codes(body) == ["busy", "busy"]
    assert [error["extensions"]["retryAfter"] for error in body["errors"]] == [1, 1]
    [record] = caplog.records
    assert record.levelno == logging.WARNING and "relation customer" in record.getMessage()
    assert "OperationalError" in record.getMessage()
    assert record.exc_info is None
    assert "secret-person" not in f"{body} {caplog.text}"


async def test_a_session_provider_that_fails_to_translate_logs_no_bound_value(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A provider whose `translate_error` raises leaves the load `internal_error`, and its failure is logged without
    a traceback, which would chain the database error and its bound values."""
    org, auth = await make_member("owner@shop.io")
    await make_order(org, name="Ada")
    from sqlalchemy.exc import OperationalError

    from bast.hooks import get_hooks
    from bast.models import persistence

    async def fails(records: Any, name: str) -> Any:
        raise OperationalError("SELECT 1", ("secret-person@example.com",), Exception("connection lost"))

    def broken(exc: BaseException) -> None:
        raise RuntimeError("provider fell over")

    monkeypatch.setattr(persistence, "load_related", fails)
    monkeypatch.setattr(get_hooks().session, "translate_error", broken)
    with caplog.at_level(logging.ERROR, logger="bast.graphql"):
        body = await gql(client, "{ orders { items { customer { name } } } }", auth)
    assert codes(body) == ["internal_error"]
    assert "The session provider could not translate an error in a relation load (RuntimeError)" in caplog.text
    translating = [r for r in caplog.records if "could not translate" in r.getMessage()]
    assert [r.exc_info for r in translating] == [None]
    assert all("secret-person" not in r.getMessage() for r in translating)
    assert "secret-person" not in str(body)


async def test_a_relation_load_error_without_a_session_provider_stays_internal(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no session provider to ask, no error is taken for `busy`: the load is `internal_error`."""
    org, auth = await make_member("owner@shop.io")
    await make_order(org, name="Ada")
    from bast.hooks import get_hooks
    from bast.models import persistence

    async def fails(records: Any, name: str) -> Any:
        raise RuntimeError("database fell over")

    monkeypatch.setattr(persistence, "load_related", fails)
    monkeypatch.setattr(get_hooks(), "session", None)
    body = await gql(client, "{ orders { items { customer { name } } } }", auth)
    assert codes(body) == ["internal_error"]


async def test_a_relation_load_error_translated_as_anything_but_busy_stays_internal(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only `Busy` is taken from the session provider: a constraint violation (`InvalidInput` for an action) on a
    read-only relation load is the server's fault, `internal_error`."""
    org, auth = await make_member("owner@shop.io")
    await make_order(org, name="Ada")
    from sqlalchemy.exc import IntegrityError

    from bast.models import persistence

    async def conflicting(records: Any, name: str) -> Any:
        raise IntegrityError("SELECT 1", ("secret-person@example.com",), Exception("UNIQUE constraint failed: x.y"))

    monkeypatch.setattr(persistence, "load_related", conflicting)
    body = await gql(client, "{ orders { items { customer { name } } } }", auth)
    assert codes(body) == ["internal_error"]
    assert "secret-person" not in str(body)


async def test_failing_list_policy_logs_once_per_batch(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    org, auth = await make_member("owner@shop.io")
    for name in ("Ada", "Bob", "Cy"):
        await make_order(org, name=name)

    def broken(actor: Actor, record: Any | None) -> bool:
        raise RuntimeError("policy fell over")

    monkeypatch.setitem(policies._policies, "order_items.list", broken)  # pyright: ignore[reportPrivateUsage]
    with caplog.at_level(logging.ERROR, logger="bast.graphql"):
        body = await gql(client, "{ orders { items { id items { sku } } } }", auth)
    assert [item["items"] for item in body["data"]["orders"]["items"]] == [None, None, None]
    assert codes(body) == ["internal_error"] * 3
    assert "policy fell over" not in str(body)
    assert [r.getMessage() for r in caplog.records] == ["Unhandled error in relation items"]


def test_copied_errors_do_not_share_extensions() -> None:
    from graphql import GraphQLError

    original = GraphQLError("No", extensions={"code": "forbidden"})
    first = graphql_door._copy_error(original)  # pyright: ignore[reportPrivateUsage]
    second = graphql_door._copy_error(original)  # pyright: ignore[reportPrivateUsage]
    assert first.extensions == second.extensions == {"code": "forbidden"}
    assert first.extensions is not second.extensions and first.extensions is not original.extensions


async def test_refusing_list_policy_fails_each_row(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    org, _ = await make_member("owner@shop.io")
    viewer = await add_member(org, "viewer@shop.io", "viewer")
    for name in ("Ada", "Bob", "Cy"):
        await make_order(org, name=name)

    def owners_only(actor: Actor, record: Any | None) -> bool:
        return "owner" in actor.roles

    monkeypatch.setitem(policies._policies, "order_items.list", owners_only)  # pyright: ignore[reportPrivateUsage]
    with caplog.at_level(logging.ERROR, logger="bast.graphql"):
        body = await gql(client, "{ orders { items { id items { sku } } } }", viewer)
    assert [item["items"] for item in body["data"]["orders"]["items"]] == [None, None, None]
    assert codes(body) == ["forbidden"] * 3
    assert sorted(error["path"] for error in body["errors"]) == [["orders", "items", i, "items"] for i in range(3)]
    assert caplog.records == []


async def test_relation_budget_still_counts_fields(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, auth = await make_member("owner@shop.io")
    for name in ("Ada", "Bob", "Cy"):
        await make_order(org, name=name)
    monkeypatch.setattr(app.settings, "graphql_max_relation_loads", 2)
    with count_request_queries(app.database.engine) as counts:
        body = await gql(client, "{ orders { items { id customer { name } } } }", auth)
    assert [item["customer"] for item in body["data"]["orders"]["items"]] == [{"name": "Ada"}, {"name": "Bob"}, None]
    assert codes(body) == ["bad_request"]
    assert body["errors"][0]["path"] == ["orders", "items", 2, "customer"]
    assert relation_statements(counts) == {"customer": 1}  # the refused field never joined the batch


async def test_aliased_root_fields_load_their_own_relations(app: Bast, client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    for name in ("Ada", "Bob"):
        await make_order(org, name=name)
    query = "{ a: orders { items { customer { name } } } b: orders { items { customer { name } } } }"
    with count_request_queries(app.database.engine) as counts:
        body = await gql(client, query, auth)
    assert "errors" not in body, body
    expected = [{"customer": {"name": "Ada"}}, {"customer": {"name": "Bob"}}]
    assert body["data"]["a"]["items"] == body["data"]["b"]["items"] == expected
    assert relation_statements(counts) == {"customer": 2}  # one loader per root field


@pytest.fixture
async def relation_app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    """The relation-policy app (tests.apps.relationshop), its models registered only for this test."""
    built = Bast(modules=["tests.apps.relationshop"], features=ALL_FEATURES, settings=_settings(tmp_path))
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
async def relation_client(relation_app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=relation_app), base_url="http://test") as c:
        yield c


async def test_has_many_to_a_get_only_target_checks_each_record(
    relation_app: Bast, relation_client: httpx.AsyncClient
) -> None:
    from tests.support.relation_models import Crate, Widget

    org, auth = await make_member("owner@shop.io")
    async with context(actor=SYSTEM, org=org):
        for label, titles in (("a", ["x", "y"]), ("b", ["secret", "z"]), ("c", [])):
            crate = Crate(label=label)
            await crate.save()
            for title in titles:
                await Widget(crate_id=crate.id, title=title).save()
    with count_request_queries(relation_app.database.engine) as counts:
        body = await gql(relation_client, "{ crates { items { label widgets { title } } } }", auth)
    # One refused widget fails its crate's whole list; the sibling crates are untouched.
    assert [item["widgets"] for item in body["data"]["crates"]["items"]] == [[{"title": "x"}, {"title": "y"}], None, []]
    assert codes(body) == ["forbidden"]
    assert body["errors"][0]["path"] == ["crates", "items", 1, "widgets"]
    assert relation_statements(counts) == {"widgets": 1}


async def test_belongs_to_a_list_only_target_checks_the_list_policy_per_batch(
    relation_app: Bast, relation_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.relation_models import Bin, Gear

    bins_list = policies._policies["bins.list"]  # pyright: ignore[reportPrivateUsage]
    calls: list[Any] = []

    def counted(actor: Actor, record: Any | None) -> bool:
        calls.append(record)
        return bins_list(actor, record)

    monkeypatch.setitem(policies._policies, "bins.list", counted)  # pyright: ignore[reportPrivateUsage]
    org, owner = await make_member("owner@shop.io")
    viewer = await add_member(org, "viewer@shop.io", "viewer")
    async with context(actor=SYSTEM, org=org):
        for name in ("p", "q", "r"):
            box = Bin(name=name)
            await box.save()
            await Gear(bin_id=box.id, code=name).save()
    query = "{ gears { items { code bin { name } } } }"
    with count_request_queries(relation_app.database.engine) as counts:
        allowed = await gql(relation_client, query, owner)
    assert "errors" not in allowed, allowed
    assert [item["bin"]["name"] for item in allowed["data"]["gears"]["items"]] == ["p", "q", "r"]
    assert relation_statements(counts) == {"bin": 1}
    calls.clear()
    with count_request_queries(relation_app.database.engine) as counts:
        refused = await gql(relation_client, query, viewer)
    assert calls == [None]  # checked once for the batch of three, with no record
    assert [item["bin"] for item in refused["data"]["gears"]["items"]] == [None] * 3
    assert codes(refused) == ["forbidden"] * 3
    assert relation_statements(counts) == {"bin": 1}  # one load, one list-policy check for the batch


async def test_mutation_root_fields_do_not_share_cache(client: httpx.AsyncClient) -> None:
    # The same order (so the same customer row) is read before and after a sibling root field
    # renames the customer: a cache shared across root fields, or one keyed by row, would answer
    # "Old" twice. Guards the outcome, which holds because the loaders keep no cache; that loaders are
    # per root field is covered by test_aliased_root_fields_load_their_own_relations.
    org, auth = await make_member("owner@shop.io")
    order_id = await make_order(org, name="Old")
    first = await gql(client, "query($id: Int!) { order(id: $id) { customerId } }", auth, id=order_id)
    customer_id = first["data"]["order"]["customerId"]
    body = await gql(
        client,
        """mutation($id: Int!, $cid: Int!) {
            a: approveOrder(orderId: $id) { customer { name } }
            b: updateCustomer(id: $cid, name: "New") { id }
            c: approveOrder(orderId: $id) { customer { name } }
        }""",
        auth,
        id=order_id,
        cid=customer_id,
    )
    assert "errors" not in body, body
    assert body["data"]["a"]["customer"] == {"name": "Old"}
    assert body["data"]["c"]["customer"] == {"name": "New"}


async def test_root_field_cap_unchanged_with_relations(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, auth = await make_member("owner@shop.io")
    await make_order(org)
    limit = app.settings.graphql_max_root_fields
    over = "{ " + " ".join(f"o{i}: orders {{ items {{ customer {{ name }} }} }}" for i in range(limit + 1)) + " }"
    with count_request_queries(app.database.engine) as counts:
        body = await gql(client, over, auth)
    assert body["data"] is None and codes(body) == ["bad_request"]
    assert counts.statements == 0


async def test_query_depth_is_limited(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    async def spy(spec: Any, headers: Any, settings: Any, **options: Any) -> Any:
        calls.append(headers)
        raise AssertionError("must not run")

    monkeypatch.setattr(graphql_door, "resolve_caller", spy)
    deep = "{ orders { items { items { " + "order { items { " * 5 + "sku" + " } }" * 5 + " } } } }"
    body = await gql(client, deep)
    assert body["data"] is None
    assert codes(body) == ["bad_request"]
    assert "exceeds maximum operation depth" in body["errors"][0]["message"]
    assert calls == []  # refused before anything ran


async def test_failed_mutation_keeps_sibling_results(client: httpx.AsyncClient) -> None:
    _, auth = await make_member("owner@shop.io")
    body = await gql(
        client,
        """mutation {
            a: createCustomer(name: "A", email: "a@x.io") { name }
            login(email: "owner@shop.io", password: "wrong password!") { accessToken }
            b: createCustomer(name: "B", email: "b@x.io") { name }
        }""",
        auth,
    )
    # Mutations run one after another; the failed one is null with its error, and the
    # mutations before and after it still ran.
    assert body["data"] == {"a": {"name": "A"}, "login": None, "b": {"name": "B"}}
    assert codes(body) == ["unauthenticated"]
    assert body["errors"][0]["path"] == ["login"]


# --- transport ------------------------------------------------------------------------------------


async def test_transport_rules(client: httpx.AsyncClient) -> None:
    # Queries over GET are not served (no caching of authenticated data, no side effects via links).
    got = await client.get("/graphql", params={"query": "{ ping }"})
    assert got.status_code == 405
    # No GraphiQL by default.
    page = await client.get("/graphql", headers={"Accept": "text/html"})
    assert page.status_code == 405
    # Only JSON bodies: a form or text/plain post (a cross-site form) is refused.
    form = await client.post("/graphql", content=b"query={ ping }", headers={"Content-Type": "text/plain"})
    assert form.status_code == 400
    assert form.json()["error"]["code"] == "bad_request"
    broken = await client.post("/graphql", content=b"{not json", headers={"Content-Type": "application/json"})
    assert broken.status_code == 400
    # No batching.
    batch = await client.post("/graphql", json=[{"query": "{ ping }"}, {"query": "{ ping }"}])
    assert batch.status_code == 400
    # Introspection stays on.
    introspected = await gql(client, "{ __schema { queryType { name } mutationType { name } } }")
    assert introspected["data"]["__schema"] == {"queryType": {"name": "Query"}, "mutationType": {"name": "Mutation"}}


async def test_graphql_ide_setting(tmp_path: Path) -> None:
    _fresh_import()
    built = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path, graphql_ide=True))
    try:
        transport = httpx.ASGITransport(app=built)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            page = await c.get("/graphql", headers={"Accept": "text/html"})
            query = await c.get("/graphql", params={"query": "{ ping }"})
        assert page.status_code == 200 and "graphiql" in page.text.lower()
        # Serving the IDE does not enable queries over GET.
        assert query.status_code >= 400 and "pong" not in query.text, query.text
    finally:
        await built.database.engine.dispose()
        bast_db.reset()


@pytest.mark.parametrize(
    ("overrides", "served"),
    [
        ({"debug": False}, False),
        ({"debug": True}, True),
        ({"debug": True, "graphql_ide": False}, False),
        ({"debug": False, "graphql_ide": True}, True),
    ],
)
async def test_graphql_ide_follows_debug_unless_set(tmp_path: Path, overrides: dict[str, Any], served: bool) -> None:
    """GRAPHQL_IDE unset follows DEBUG (the playground is on in development); an explicit value wins."""
    _fresh_import()
    built = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path, **overrides))
    try:
        transport = httpx.ASGITransport(app=built)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            page = await c.get("/graphql", headers={"Accept": "text/html"})
            query = await c.get("/graphql", params={"query": "{ ping }"})
        if served:
            assert page.status_code == 200 and "graphiql" in page.text.lower()
        else:
            assert page.status_code == 405
        # Never queries over GET, playground or not.
        assert query.status_code >= 400 and "pong" not in query.text, query.text
    finally:
        await built.database.engine.dispose()
        bast_db.reset()


# --- the schema -----------------------------------------------------------------------------------


def test_schema_shape(app: Bast) -> None:
    sdl = app.graphql_schema.as_str()
    for expected in (
        "type Order {",
        "total: Decimal!",
        "createdAt: DateTime!",
        "customer: Customer",
        "items: [OrderItem!]",
        "type OrderItem {",
        "order: Order",
        "type OrderPage {",
        "items: [Order!]!",
        "nextCursor: String",
        "orders(first: Int, after: String, customerId: Int, total: Decimal, status: String): OrderPage\n",
        "orderItems(first: Int, after: String): OrderItemPage\n",
        "order(id: Int!): Order\n",
        "countOrders: Int\n",
        "approveOrder(orderId: Int!, note: String): Order\n",
        "createOrderNote(orderId: Int!, text: String!): String\n",
        "checkout(customerId: Int!, total: Decimal!): Order\n",
        "deleteCustomer(id: Int!): Boolean\n",
        "ping(message: String): JSON\n",
        "login(email: String!, password: String!, remember: Boolean): AuthTokens\n",
    ):
        assert expected in sdl, expected
    # Order exposes no create, so there is no createOrder; OrderItem has no get, so no orderItem(id).
    assert "createOrder(" not in sdl and "orderItem(" not in sdl
    # createOrderNote does not mutate, so it is a query; approveOrder is a mutation.
    query_block = sdl.split("type Query {")[1].split("}")[0]
    assert "createOrderNote" in query_block and "approveOrder" not in query_block


def test_name_collision_fails_app_build(tmp_path: Path) -> None:
    _fresh_import()

    class Orders(Action):
        """Clash with the generated list query."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> int:
            return 0

    with pytest.raises(ConfigurationError, match="orders"):
        Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))
    bast_db.reset()


# --- internal actions (ruling R15) ----------------------------------------------------------------


async def test_internal_action_is_not_exposed(app: Bast, client: httpx.AsyncClient) -> None:
    class Recalculate(Action):
        """Recalculate something; only ever called from code."""

        policy = "internal.recalculate"
        internal = True

        async def handle(self, ctx: Context) -> int:
            return 42

    policy("internal.recalculate")(lambda actor, record: True)
    spec = action_registry["recalculate"]
    assert spec.internal
    rebuilt = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=app.settings)
    assert "recalculate" not in {s.name for s in rebuilt.specs}
    transport = httpx.ASGITransport(app=rebuilt)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        assert (await c.post("/api/recalculate", json={})).status_code == 404
        body = (await c.post("/graphql", json={"query": "mutation { recalculate }"})).json()
        assert codes(body) == ["bad_request"]
    assert "recalculate" not in rebuilt.graphql_schema.as_str()
    # Still an action: code can run it.
    assert await run_action(spec, {}, actor=SYSTEM, organization_id=None, via="internal") == 42
    await rebuilt.database.engine.dispose()


def test_internal_flag_defaults_off() -> None:
    assert not action_registry["approve_order"].internal


async def test_returned_user_never_includes_its_password_hash(app: Bast, client: httpx.AsyncClient) -> None:
    """I-4: the GraphQL User type has no hidden field, so it cannot even be selected."""
    _, headers = await make_member("me@x.io")
    assert "passwordHash" not in app.graphql_schema.as_str()
    body = await gql(client, "{ me { id email } }", headers)
    assert body["data"]["me"]["email"] == "me@x.io"
    refused = await gql(client, "{ me { passwordHash } }", headers)
    assert codes(refused) and refused.get("data") is None


async def test_root_fields_and_aliases_are_capped(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I-5: more than `graphql_max_root_fields` root selections (aliases and fragments included)
    are refused before anything runs."""
    calls: list[object] = []
    real = graphql_door.resolve_caller

    async def spy(spec: Any, headers: Any, settings: Any, **options: Any) -> Any:
        calls.append(headers)
        return await real(spec, headers, settings, **options)

    monkeypatch.setattr(graphql_door, "resolve_caller", spy)
    limit = app.settings.graphql_max_root_fields
    assert limit == 20
    allowed = "{ " + " ".join(f"p{i}: ping" for i in range(limit)) + " }"
    body = await gql(client, allowed)
    assert body.get("errors") is None and len(body["data"]) == limit

    calls.clear()
    over = "{ " + " ".join(f"p{i}: ping" for i in range(limit + 1)) + " }"
    body = await gql(client, over)
    assert body["data"] is None and codes(body) == ["bad_request"]
    assert calls == []

    via_fragment = (
        "query { ...F p: ping } fragment F on Query { " + " ".join(f"f{i}: ping" for i in range(limit)) + " }"
    )
    body = await gql(client, via_fragment)
    assert body["data"] is None and codes(body) == ["bad_request"]
    assert calls == []


@pytest.mark.parametrize("limit", [3, 100])
async def test_root_field_limit_follows_the_setting(tmp_path: Path, limit: int) -> None:
    """`GRAPHQL_MAX_ROOT_FIELDS` sets the cap the app's schema enforces, lower or higher than 20."""
    _fresh_import()
    built = Bast(
        modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path, graphql_max_root_fields=limit)
    )
    try:
        transport = httpx.ASGITransport(app=built)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            allowed = "{ " + " ".join(f"p{i}: ping" for i in range(limit)) + " }"
            body = await gql(c, allowed)
            assert body.get("errors") is None and len(body["data"]) == limit

            over = "{ " + " ".join(f"p{i}: ping" for i in range(limit + 1)) + " }"
            body = await gql(c, over)
            assert body["data"] is None and codes(body) == ["bad_request"]
            assert f"at most {limit} are allowed" in body["errors"][0]["message"]
    finally:
        await built.database.engine.dispose()
        bast_db.reset()


async def test_relation_loads_are_capped_per_request(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I-5: past `graphql_max_relation_loads` a request's relation fields fail with bad_request."""
    assert app.settings.graphql_max_relation_loads == 2000
    org, auth = await make_member("owner@shop.io")
    for name in ("Ada", "Bob", "Cy"):
        await make_order(org, name=name)
    monkeypatch.setattr(app.settings, "graphql_max_relation_loads", 2)
    body = await gql(client, "{ orders { items { id customer { name } } } }", auth)
    customers = [item["customer"] for item in body["data"]["orders"]["items"]]
    assert customers[:2] == [{"name": "Ada"}, {"name": "Bob"}] and customers[2] is None
    assert codes(body) == ["bad_request"]


@contextmanager
def peak_connections(engine: AsyncEngine) -> Generator[list[int]]:
    """The most connections checked out of `engine`'s pool at once while open (`[peak]`)."""
    pool = engine.sync_engine.pool
    state = {"now": 0}
    peak = [0]

    def on_checkout(*_: Any) -> None:
        state["now"] += 1
        peak[0] = max(peak[0], state["now"])

    def on_checkin(*_: Any) -> None:
        state["now"] -= 1

    event.listen(pool, "checkout", on_checkout)
    event.listen(pool, "checkin", on_checkin)
    try:
        yield peak
    finally:
        event.remove(pool, "checkout", on_checkout)
        event.remove(pool, "checkin", on_checkin)


async def test_graphql_request_holds_one_connection_by_default(app: Bast, client: httpx.AsyncClient) -> None:
    """17tnw2bpq1d: query root fields run concurrently, but by default a request holds at most one
    connection at a time, so the most root fields allowed cannot take the pool."""
    assert app.settings.graphql_max_connections == 1
    org, auth = await make_member("owner@shop.io")
    await make_order(org)
    limit = app.settings.graphql_max_root_fields
    query = "{ " + " ".join(f"c{i}: countOrders" for i in range(limit)) + " }"
    with peak_connections(app.database.engine) as peak:
        body = await gql(client, query, auth)
    assert body.get("errors") is None, body
    assert body["data"] == {f"c{i}": 1 for i in range(limit)}
    assert peak == [1]


async def test_relation_loads_share_the_request_connection_limit(app: Bast, client: httpx.AsyncClient) -> None:
    """Relation batch loads take the same per-request limit as root fields: at the default, two
    root fields with nested relations still hold one connection at a time, and nothing deadlocks."""
    org, auth = await make_member("owner@shop.io")
    for name in ("Ada", "Bob", "Cy"):
        await make_order(org, name=name)
    query = "{ a: orders { items { customer { name } } } b: orders { items { customer { name } } } }"
    with peak_connections(app.database.engine) as peak:
        body = await gql(client, query, auth)
    assert body.get("errors") is None, body
    for key in ("a", "b"):
        assert sorted(item["customer"]["name"] for item in body["data"][key]["items"]) == ["Ada", "Bob", "Cy"]
    assert peak == [1]


async def test_relation_batch_takes_a_connection_turn(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relation batch loads holding one of the request's turns: with one root field (whose own turn is
    given back before its relations resolve), the turn is taken only while the batch reads."""
    from bast.models import persistence

    org, auth = await make_member("owner@shop.io")
    for name in ("Ada", "Bob"):
        await make_order(org, name=name)
    contexts: list[Any] = []
    real_init = graphql_door._RequestContext.__init__  # pyright: ignore[reportPrivateUsage]

    def capture(self: Any, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        contexts.append(self)

    held: list[bool] = []
    real_load = persistence.load_related

    async def spy(records: Any, name: str) -> Any:
        held.append(contexts[-1].slots.locked())
        return await real_load(records, name)

    monkeypatch.setattr(graphql_door._RequestContext, "__init__", capture)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(persistence, "load_related", spy)
    body = await gql(client, "{ orders { items { customer { name } } } }", auth)
    assert body.get("errors") is None, body
    assert held == [True]  # one batch for both orders, read inside a turn


_COUNT = re.compile(r"\bcount\(", re.IGNORECASE)


@contextmanager
def held_until_overlap(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, wanted: int, timeout: float = 5.0
) -> Generator[None]:
    """17tnw2bq75d: hold each count query's connection until `wanted` connections are checked out at once.

    A root field holds its connection only while its query runs, a sliver of its turn, so whether the
    turns' connections overlap is up to the event loop (a stall on a slow runner left the peak short of the
    limit). Holding them makes the overlap certain whenever the limit allows it; if `wanted` is never
    reached, the first wait gives up after `timeout` and the rest pass straight through, so a limit that is
    too tight shows as a short peak instead of a hang. Only statements calling `count(` wait (so the block's
    root fields must be the only such queries): the caller lookup runs alone, under the request's resolve lock,
    so it must not."""
    pool = engine.sync_engine.pool
    now = [0]
    overlapped = asyncio.Event()

    def on_checkout(*_: Any) -> None:
        now[0] += 1
        if now[0] >= wanted:
            overlapped.set()

    def on_checkin(*_: Any) -> None:
        now[0] -= 1

    real_execute = AsyncSession.execute

    async def execute(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
        result = await real_execute(self, statement, *args, **kwargs)
        if _COUNT.search(str(statement)):
            try:
                await asyncio.wait_for(overlapped.wait(), timeout)
            except TimeoutError:
                overlapped.set()  # give up once; the peak then tells the limit was not reached
        return result

    monkeypatch.setattr(AsyncSession, "execute", execute)
    event.listen(pool, "checkout", on_checkout)
    event.listen(pool, "checkin", on_checkin)
    try:
        yield
    finally:
        event.remove(pool, "checkout", on_checkout)
        event.remove(pool, "checkin", on_checkin)
        monkeypatch.setattr(AsyncSession, "execute", real_execute)


@pytest.mark.parametrize("limit", [2, 3])
async def test_connection_limit_follows_the_setting(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """`GRAPHQL_MAX_CONNECTIONS` bounds the connections one request holds at once."""
    monkeypatch.setattr(app.settings, "graphql_max_connections", limit)
    org, auth = await make_member("owner@shop.io")
    await make_order(org)
    query = "{ " + " ".join(f"c{i}: countOrders" for i in range(20)) + " }"
    with held_until_overlap(app.database.engine, monkeypatch, limit), peak_connections(app.database.engine) as peak:
        body = await gql(client, query, auth)
    assert body.get("errors") is None, body
    assert len(body["data"]) == 20
    assert peak == [limit]  # the limit is reached and never passed


async def test_connection_limit_is_reached_however_the_fields_interleave(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """17tnw2bq75d: holding a turn is not holding a connection. Here each root field in a turn starts its
    action a little after the last, so one field's query can end before the next one's begins (what a
    slow runner did by chance, `[2] == [3]`). Without `held_until_overlap` this gives `[1]` or `[2]` every run;
    with it the limit is reached, so the helper is what makes the lower bound hold, not timing."""
    limit = 3
    monkeypatch.setattr(app.settings, "graphql_max_connections", limit)
    org, auth = await make_member("owner@shop.io")
    await make_order(org)
    started = [0]
    real_run_served = graphql_door.run_served

    async def staggered(*args: Any, **kwargs: Any) -> Any:
        turn = started[0]
        started[0] += 1
        await asyncio.sleep(0.05 * (turn % limit))
        return await real_run_served(*args, **kwargs)

    monkeypatch.setattr(graphql_door, "run_served", staggered)
    query = "{ " + " ".join(f"c{i}: countOrders" for i in range(6)) + " }"
    with held_until_overlap(app.database.engine, monkeypatch, limit), peak_connections(app.database.engine) as peak:
        body = await gql(client, query, auth)
    assert body.get("errors") is None, body
    assert peak == [limit]


async def test_refused_root_field_releases_its_connection_slot(app: Bast, client: httpx.AsyncClient) -> None:
    """A root field that fails (here: no credentials for a non-public action) gives its turn back:
    at a limit of one, the fields after it still answer."""
    org, _ = await make_member("owner@shop.io")
    body = await gql(client, "{ a: countOrders p: ping b: countOrders q: ping }", {"X-Organization": str(org)})
    assert codes(body) == ["unauthenticated", "unauthenticated"]
    assert body["data"]["a"] is None and body["data"]["b"] is None
    assert body["data"]["p"]["reply"] == body["data"]["q"]["reply"] == "pong"


async def test_crud_create_and_update_enforce_max_length(client: httpx.AsyncClient) -> None:
    """`field(max_length=...)` bounds the generated createX/updateX arguments: one character over is
    a validation_error on both, and exactly the limit is accepted."""
    _, auth = await make_member("owner@shop.io")
    too_long, at_limit = "x" * 201, "x" * 200
    create = "mutation($name: String!) { createCustomer(name: $name, email: \"a@x.io\") { id name } }"

    refused = await gql(client, create, auth, name=too_long)
    assert refused["data"] == {"createCustomer": None}
    assert codes(refused) == ["validation_error"]
    assert list(refused["errors"][0]["extensions"]["details"]) == ["name"]

    created = await gql(client, create, auth, name=at_limit)
    customer_id = created["data"]["createCustomer"]["id"]

    update = "mutation($id: Int!, $name: String!) { updateCustomer(id: $id, name: $name) { name } }"
    patched = await gql(client, update, auth, id=customer_id, name=too_long)
    assert codes(patched) == ["validation_error"]
    assert list(patched["errors"][0]["extensions"]["details"]) == ["name"]

    fetched = await gql(client, "query($id: Int!) { customer(id: $id) { name } }", auth, id=customer_id)
    assert fetched["data"]["customer"]["name"] == at_limit


# --- root_field: the field naming rules as one public function -------------------------------------


def _spec(app: Bast, name: str) -> Any:
    return next(s for s in app.specs if s.name == name)


def test_root_field_for_crud_list_is_plural(app: Bast) -> None:
    field = graphql_door.root_field(_spec(app, "list_orders"))
    assert isinstance(field, graphql_door.RootField)
    assert (field.root, field.name) == ("query", "orders")
    assert field.arguments["first"] == "first" and field.arguments["customer_id"] == "customerId"


def test_root_field_for_crud_get_is_singular_with_id(app: Bast) -> None:
    field = graphql_door.root_field(_spec(app, "get_order"))
    assert (field.root, field.name) == ("query", "order")
    assert field.arguments["order_id"] == "id"


def test_root_field_honours_graphql_name(app: Bast) -> None:
    class Renamed(Action):
        """Served under another name."""

        policy = "public"
        mutates = True
        graphql_name = "renamedThing"

        async def handle(self, ctx: Context) -> int:
            return 0

    field = graphql_door.root_field(action_registry["renamed"])
    assert (field.root, field.name, field.arguments) == ("mutation", "renamedThing", {})


def test_root_field_matches_the_built_schema(app: Bast) -> None:
    schema = app.graphql_schema._schema  # pyright: ignore[reportPrivateUsage]
    assert app.specs
    for spec in app.specs:
        field = graphql_door.root_field(spec)
        root = schema.query_type if field.root == "query" else schema.mutation_type
        assert root is not None and field.name in root.fields, spec.name
        assert set(field.arguments.values()) == set(root.fields[field.name].args), spec.name


async def test_rate_limited_fields_answer_with_the_largest_retry_after(app: Bast) -> None:
    """Each refused field carries `extensions.retryAfter`; the response's `Retry-After` is the largest of them,
    and a sibling field that was not refused still has its data."""

    class SlowDown(Action):
        """Refuse for three seconds."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> int:
            raise RateLimited(3)

    class Wait(Action):
        """Refuse for nine seconds."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> int:
            raise RateLimited(9)

    class Fine(Action):
        """Not refused."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> int:
            return 5

    rebuilt = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=app.settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=rebuilt), base_url="http://test") as c:
        response = await c.post("/graphql", json={"query": "{ slowDown wait fine }"})
        ok = await c.post("/graphql", json={"query": "{ fine }"})
    body = response.json()
    assert response.headers["Retry-After"] == "9"
    assert body["data"] == {"slowDown": None, "wait": None, "fine": 5}
    assert [e["extensions"] for e in body["errors"]] == [
        {"code": "rate_limited", "retryAfter": 3},
        {"code": "rate_limited", "retryAfter": 9},
    ]
    assert "Retry-After" not in ok.headers
    await rebuilt.database.engine.dispose()


async def test_busy_sets_retry_after_on_the_graphql_response(app: Bast) -> None:
    class Jammed(Action):
        """Find the database busy."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> int:
            raise Busy()

    rebuilt = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=app.settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=rebuilt), base_url="http://test") as c:
        response = await c.post("/graphql", json={"query": "{ jammed }"})
    assert response.headers["Retry-After"] == str(Busy.retry_after)
    assert codes(response.json()) == ["busy"]
    await rebuilt.database.engine.dispose()


async def test_nested_has_many_values_are_formatted_like_top_level(client: httpx.AsyncClient) -> None:
    # Each request reads in its own session, so the nested items are loaded fresh by the batch.
    org, auth = await make_member("owner@shop.io")
    for name in ("Ada", "Bob"):
        order_id = await make_order(org, name=name)
        async with context(actor=SYSTEM, org=org):
            await OrderItem(order_id=order_id, sku=name[0], quantity=1, unit_price=Decimal("1.50")).save()
    top = await gql(client, "{ orderItems { items { sku unitPrice createdAt } } }", auth)
    nested = await gql(client, "{ orders { items { items { sku unitPrice createdAt } } } }", auth)
    single = await gql(client, "query($id: Int!) { order(id: $id) { items { sku unitPrice createdAt } } }", auth, id=order_id)
    assert "errors" not in top and "errors" not in nested and "errors" not in single, (top, nested, single)
    expected = top["data"]["orderItems"]["items"]
    assert all(item["createdAt"].endswith("Z") and item["unitPrice"] == "1.50" for item in expected), expected
    assert [i for o in nested["data"]["orders"]["items"] for i in o["items"]] == expected
    assert single["data"]["order"]["items"] == expected[1:]


async def test_an_unhandled_resolver_error_is_logged_without_its_message(client: httpx.AsyncClient) -> None:
    """LOG_EXCEPTION_MESSAGES is off by default: the class and the raising frame are logged, the message is not."""
    with log_output() as out:
        body = await gql(client, "{ explode }")
    assert body["errors"][0]["extensions"]["code"] == "internal_error"
    out.assert_withheld("secret-detail-1234", "RuntimeError", 'minishop.py", line')
