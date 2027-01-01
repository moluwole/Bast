"""The reference shop app (examples/shop), end to end through every door.

Every test takes the parametrised `door` fixture, so it runs once through REST, once through
GraphQL, once through the tool door and once through the in-process pipeline, with the same assertions,
on `bast.testing`'s `TestClient`: `view.call(action, inputs, via=door)`. The organizations, users, roles
and API keys are seeded (`client.orgs`, `client.users`, `client.api_keys`); the built-in auth flows
have their own tests. The tests of actions that are not tools (an import, a job's status, a signed
link) say which doors serve them.
"""

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from types import ModuleType
from typing import Any

import pytest
from graphql import build_schema, parse, validate

from bast import AuditEntry, Bast, on, run_action
from bast import doors as bast_doors
from bast._context import context, system
from bast._graphql_shape import shape_error
from bast.jobs import run_pending
from bast.testing import ALL_DOORS, JobsFake, MailFake, TestClient, Via
from bast.testing import doors as testing_doors
from bast.testing.graphql_docs import document_for
from tests.e2e.conftest import token_in

SYSTEM = system("e2e")

NOT_TOOLS = pytest.mark.parametrize("door", [via for via in ALL_DOORS if via != "tool"])
"""The shop's import, job status and invoice link are not tools: every other door serves them."""


@dataclass(frozen=True)
class Shop:
    """An organization with one member per role (each a view of the client calling as them), and one customer."""

    org: int
    owner: TestClient
    manager: TestClient
    clerk: TestClient
    customer: int


async def open_shop(client: TestClient, door: Via, slug: str) -> Shop:
    org = await client.orgs.create(slug.title())
    members = {
        role: client.as_user(await client.users.create(email=f"{role}@{slug}.test", name=role.title(), org=org, role=role), org)
        for role in ("owner", "manager", "clerk")
    }
    customer = (
        await members["owner"].call("create_customer", {"name": f"{slug} customer", "email": f"buyer@{slug}.test"}, via=door)
    ).ok()
    assert customer["organization_id"] == org.id
    assert org.id is not None
    return Shop(org.id, members["owner"], members["manager"], members["clerk"], customer["id"])


async def place_order(door: Via, shop: Shop, total: str) -> int:
    order = (await shop.owner.call("create_order", {"customer_id": shop.customer, "total": total}, via=door)).ok()
    assert order["status"] == "pending" and Decimal(order["total"]) == Decimal(total)
    return order["id"]


async def audit_entries(**filters: Any) -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return await AuditEntry.where(**filters).order_by("id").get()


def ids(page: dict[str, Any]) -> list[int]:
    return [item["id"] for item in page["items"]]


# --- the app itself ----------------------------------------------------------------------------------


def test_shop_app_is_importable_as_instance_and_factory(shop: ModuleType) -> None:
    assert isinstance(shop.app, Bast)
    names = {spec.name for spec in shop.app.specs}
    assert {"list_orders", "get_order", "create_order", "update_order", "approve_order", "checkout"} <= names
    assert {"list_customers", "get_customer", "create_customer"} <= names
    assert not {"delete_order", "update_customer", "delete_customer"} & names


def test_shop_tools_say_what_cannot_be_undone(shop: ModuleType) -> None:
    """The shop's two hand-written tools are the ones an agent can change things with: each tells the
    agent what it does and what it cannot take back (the shop has no unapprove, and no order delete)."""
    specs = {spec.name: spec for spec in shop.app.specs}
    for name, does in (("approve_order", "approve"), ("checkout", "place")):
        description = specs[name].tool_description
        assert description is not None, name
        assert does in description.lower(), description
        assert "cannot be undone" in description, description


# --- policies -----------------------------------------------------------------------------------------


async def test_cross_door_policy_denied(client: TestClient, door: Via) -> None:
    shop = await open_shop(client, door, "acme")
    order = await place_order(door, shop, "50.00")

    denied = await shop.clerk.call("approve_order", {"order_id": order}, via=door)
    assert denied.failed_with("forbidden"), denied

    [entry] = await audit_entries(action="approve_order")
    assert entry.outcome == "denied" and entry.error == "PolicyDenied"
    assert entry.via == door and entry.actor_type == "user"
    assert entry.organization_id == shop.org and entry.record_id == order
    assert (await shop.manager.call("get_order", {"order_id": order}, via=door)).ok()["status"] == "pending"

    # The manager may approve a pending order, once: an approved order is no longer pending.
    assert (await shop.manager.call("approve_order", {"order_id": order}, via=door)).ok()["status"] == "approved"
    again = await shop.manager.call("approve_order", {"order_id": order}, via=door)
    assert again.failed_with("forbidden"), again
    outcomes = [entry.outcome for entry in await audit_entries(action="approve_order")]
    assert outcomes == ["denied", "succeeded", "denied"]


async def test_only_owners_edit_orders_directly(client: TestClient, door: Via) -> None:
    shop = await open_shop(client, door, "acme")
    order = await place_order(door, shop, "50.00")
    before = len(await audit_entries())

    for member in (shop.manager, shop.clerk):
        refused = await member.call("update_order", {"order_id": order, "total": "1.00"}, via=door)
        assert refused.failed_with("forbidden"), refused
    edited = (await shop.owner.call("update_order", {"order_id": order, "total": "45.00"}, via=door)).ok()
    assert Decimal(edited["total"]) == Decimal("45.00") and edited["status"] == "pending"

    entries = (await audit_entries())[before:]
    assert [(e.action, e.outcome) for e in entries] == [
        ("update_order", "denied"),
        ("update_order", "denied"),
        ("update_order", "succeeded"),
    ]
    for entry in entries:
        assert entry.via == door and entry.actor_type == "user" and entry.record_id == order
        assert entry.organization_id == shop.org


GRAPHQL_CANNOT_TAKE_STATUS = pytest.mark.parametrize("door", [via for via in ALL_DOORS if via != "graphql"])
"""GraphQL has no `status` argument to send (its schema is the proof, below): the call itself cannot be made."""


@GRAPHQL_CANNOT_TAKE_STATUS
async def test_status_is_never_client_input(client: TestClient, door: Via) -> None:
    """Order.status is read-only (ruling R16): no create or update can set it, whatever the role, so
    approval only happens through ApproveOrder and its policy."""
    shop = await open_shop(client, door, "acme")
    order = await place_order(door, shop, "50.00")
    before = len(await audit_entries())

    for member in (shop.clerk, shop.manager, shop.owner):
        created = await member.call(
            "create_order", {"customer_id": shop.customer, "total": "5.00", "status": "approved"}, via=door
        )
        assert created.failed_with("validation_error"), created
        edited = await member.call("update_order", {"order_id": order, "status": "approved"}, via=door)
        assert edited.failed_with("validation_error"), edited

    page = (await shop.owner.call("list_orders", via=door)).ok()
    assert [(item["id"], item["status"]) for item in page["items"]] == [(order, "pending")]
    assert (await audit_entries())[before:] == []  # refused before anything ran


async def test_graphql_has_no_status_argument_on_create_or_update_order(client: TestClient) -> None:
    query = '{ mutation: __type(name: "Mutation") { fields { name args { name } } } }'
    fields = {f["name"]: {a["name"] for a in f["args"]} for f in (await client.graphql(query))["data"]["mutation"]["fields"]}
    assert "status" not in fields["createOrder"] | fields["updateOrder"]
    assert {"customerId", "total"} <= fields["createOrder"]


# --- tenancy (Review Focus 1) ----------------------------------------------------------------------------


async def test_cross_org_read_is_not_found(client: TestClient, door: Via) -> None:
    acme = await open_shop(client, door, "acme")
    globex = await open_shop(client, door, "globex")
    theirs = await place_order(door, globex, "75.00")

    fetched = await acme.manager.call("get_order", {"order_id": theirs}, via=door)
    assert fetched.failed_with("not_found"), fetched
    missing = await acme.manager.call("get_order", {"order_id": theirs + 1000}, via=door)
    # Another organization's order is indistinguishable from one that does not exist.
    assert (fetched.error, fetched.message, fetched.status) == (missing.error, missing.message, missing.status)

    # Its own members still see it.
    own = (await globex.manager.call("get_order", {"order_id": theirs}, via=door)).ok()
    assert own["id"] == theirs and own["organization_id"] == globex.org


async def test_a_shop_role_is_reached_by_invitation(client: TestClient, mail: MailFake, door: Via) -> None:
    shop = await open_shop(client, door, "acme")

    invited = (await shop.owner.call("invite_member", {"email": "new@acme.test", "role": "clerk"}, via="rest")).ok()
    assert invited["role"] == "clerk"
    await JobsFake.for_app(client.app).run_all()
    token = token_in(mail.assert_sent(to="new@acme.test").text or "")
    anonymous = client.anonymous()
    accepted = (await anonymous.call("accept_invitation", {"token": token, "password": "correct horse battery", "name": "New"}, via="rest")).ok()
    assert accepted["organization_id"] == shop.org
    tokens = (await anonymous.call("login", {"email": "new@acme.test", "password": "correct horse battery"}, via="rest")).ok()

    organization_header = client.app.settings.organization_header
    newcomer = client.with_headers({"Authorization": f"Bearer {tokens['access_token']}", organization_header: str(shop.org)})
    order = await place_order(door, shop, "10.00")
    assert ids((await newcomer.call("list_orders", via=door)).ok()) == [order]  # a clerk sees small orders
    assert (await newcomer.call("update_order", {"order_id": order, "total": "1.00"}, via=door)).failed_with("forbidden")


async def test_graphql_reads_an_orders_customer_through_the_relation(client: TestClient) -> None:
    shop = await open_shop(client, "graphql", "globex")
    order = await place_order("graphql", shop, "75.00")

    selection = "id customer { id name }"
    own = (await shop.manager.call("get_order", {"order_id": order}, via="graphql", select=selection)).ok()
    assert own["customer"] == {"id": shop.customer, "name": "globex customer"}


async def test_the_shops_graphql_documents_are_well_within_the_shape_bounds(client: TestClient) -> None:
    """17tnw2bt6k1: the document each shop action is called with over GraphQL (every scalar of its result), and a
    relation read, stay far below `GRAPHQL_MAX_SELECTIONS` and `GRAPHQL_MAX_OVERLAPS`."""
    app = client.app
    schema = app.graphql_schema
    documents = [document_for(schema, spec, {}, select=None)[0] for spec in app.specs]
    # The deepest relation read the shop exposes: an order's customer (its lines' model is not exposed).
    reads = ["{ orders { items { id total status customer { id name email } } } }"]
    for read in reads:
        assert validate(build_schema(str(schema)), parse(read)) == [], read
    assert len(documents) > 10
    for document in [*documents, *reads]:
        assert shape_error(parse(document), max_selections=100, max_overlaps=0) is None, document


async def test_cross_org_mutation_is_not_found(client: TestClient, door: Via) -> None:
    acme = await open_shop(client, door, "acme")
    globex = await open_shop(client, door, "globex")
    theirs = await place_order(door, globex, "75.00")

    approved = await acme.manager.call("approve_order", {"order_id": theirs}, via=door)
    assert approved.failed_with("not_found"), approved
    edited = await acme.owner.call("update_order", {"order_id": theirs, "total": "1.00"}, via=door)
    assert edited.failed_with("not_found"), edited
    checked_out = await acme.manager.call(
        "checkout",
        {"customer_id": globex.customer, "items": [{"sku": "A", "quantity": 1, "unit_price": "1.00"}]},
        via=door,
    )
    assert checked_out.failed_with("not_found"), checked_out
    pointed = await acme.owner.call("create_order", {"customer_id": globex.customer, "total": "1.00"}, via=door)
    assert pointed.failed_with("validation_error"), pointed  # a reference to another org's record (R9)

    unchanged = (await globex.manager.call("get_order", {"order_id": theirs}, via=door)).ok()
    assert unchanged["status"] == "pending" and Decimal(unchanged["total"]) == Decimal("75.00")
    # Ids of records the caller cannot see are refused while loading, before anything runs: no
    # entry. The create ran and was rejected when saving (R9, at flush), so it is audited as failed.
    entries = await audit_entries(organization_id=acme.org, action__in=["approve_order", "update_order", "checkout", "create_order"])
    assert [(e.action, e.outcome, e.error) for e in entries] == [("create_order", "failed", "InvalidInput")]
    assert entries[0].via == door and entries[0].actor_type == "user"


# --- record scope -------------------------------------------------------------------------------------------


async def test_record_scope_on_lists(client: TestClient, door: Via) -> None:
    shop = await open_shop(client, door, "acme")
    small = [await place_order(door, shop, total) for total in ("10.00", "999.99")]
    large = [await place_order(door, shop, total) for total in ("1000.00", "2500.00")]

    assert ids((await shop.clerk.call("list_orders", via=door)).ok()) == small
    assert ids((await shop.manager.call("list_orders", via=door)).ok()) == small + large
    assert ids((await shop.owner.call("list_orders", via=door)).ok()) == small + large

    # The scope narrows every read, not only lists: a large order is not found for the clerk.
    hidden = await shop.clerk.call("get_order", {"order_id": large[0]}, via=door)
    assert hidden.failed_with("not_found"), hidden
    assert (await shop.clerk.call("get_order", {"order_id": small[1]}, via=door)).ok()["id"] == small[1]


# --- audit ----------------------------------------------------------------------------------------------------


async def test_every_mutation_audited_once(client: TestClient, door: Via) -> None:
    shop = await open_shop(client, door, "acme")
    before = len(await audit_entries())

    created = (await shop.manager.call("create_order", {"customer_id": shop.customer, "total": "20.00"}, via=door)).ok()
    approved = (await shop.manager.call("approve_order", {"order_id": created["id"]}, via=door)).ok()
    checked_out = (
        await shop.manager.call(
            "checkout",
            {"customer_id": shop.customer, "items": [{"sku": "A", "quantity": 2, "unit_price": "5.00"}]},
            via=door,
        )
    ).ok()
    # Reads are not audited.
    await shop.manager.call("list_orders", via=door)
    await shop.manager.call("get_order", {"order_id": created["id"]}, via=door)

    entries = (await audit_entries())[before:]
    assert [entry.action for entry in entries] == ["create_order", "approve_order", "checkout"]
    for entry in entries:
        assert entry.outcome == "succeeded" and entry.error is None
        assert entry.via == door and entry.actor_type == "user" and entry.actor_id is not None
        assert entry.organization_id == shop.org
    assert [entry.record_id for entry in entries] == [created["id"], approved["id"], shop.customer]
    assert checked_out["id"] not in (created["id"], approved["id"])


async def test_api_key_actor_audited_as_api_key(client: TestClient, door: Via) -> None:
    shop = await open_shop(client, door, "acme")
    key = await client.api_keys.create(org=shop.org, role="manager", name="till")
    till = client.as_api_key(key)

    order = (
        await till.call(
            "checkout",
            {"customer_id": shop.customer, "items": [{"sku": "A", "quantity": 1, "unit_price": "9.99"}]},
            via=door,
        )
    ).ok()
    assert (await till.call("approve_order", {"order_id": order["id"]}, via=door)).ok()["status"] == "approved"

    entries = await audit_entries(action__in=["checkout", "approve_order"])
    assert [entry.action for entry in entries] == ["checkout", "approve_order"]
    for entry in entries:
        assert entry.actor_type == "api_key" and entry.actor_id == str(key.model.id)
        assert entry.via == door and entry.outcome == "succeeded" and entry.organization_id == shop.org


async def test_creating_an_api_key_is_audited_without_its_secret(client: TestClient) -> None:
    shop = await open_shop(client, "rest", "acme")

    issued = (await shop.owner.call("create_api_key", {"name": "till", "role": "manager"}, via="rest")).ok()

    [created_key] = await audit_entries(action="create_api_key")
    assert created_key.actor_type == "user" and created_key.via == "rest"
    assert issued["api_key"] not in str(created_key.inputs)


_REFUSED_AS: dict[str, str] = {"websocket": "realtime.connect"}
"""The action a caller refused through a door is audited as, when it is not the action called."""


async def test_refused_caller_is_audited_for_mutations(client: TestClient, door: Via) -> None:
    """A member of org A claiming org B is refused while resolving the caller, and audited (I-2)."""
    acme = await open_shop(client, door, "acme")
    globex = await open_shop(client, door, "globex")
    claimed = acme.owner.in_org(globex.org)

    refused = await claimed.call("create_customer", {"name": "Mallory", "email": "m@acme.test"}, via=door)
    assert refused.failed_with("forbidden"), refused
    # Over a WebSocket the caller is refused at `auth`, before any action: audited as the connection.
    [entry] = await audit_entries(action=_REFUSED_AS.get(door, "create_customer"), outcome="denied")
    assert (entry.via, entry.error, entry.actor_type) == (door, "PolicyDenied", "user")
    assert entry.actor_id is not None and entry.organization_id is None and entry.record_id is None
    assert entry.inputs == {"claimed_organization": str(globex.org)}

    # Reads refused the same way are not audited.
    assert (await claimed.call("list_customers", via=door)).failed_with("forbidden")
    assert await audit_entries(action="list_customers") == []


async def test_bad_credentials_are_audited_for_mutations(client: TestClient, door: Via) -> None:
    shop = await open_shop(client, door, "acme")
    organization_header = client.app.settings.organization_header
    forged = client.with_headers({"Authorization": "Bearer not-a-token", organization_header: str(shop.org)})
    no_such_key = client.with_headers({"X-API-Key": "bast_nope_nope"})
    new_customer = {"name": "M", "email": "m@acme.test"}
    assert (await forged.call("create_customer", new_customer, via=door)).failed_with("unauthenticated")
    assert (await no_such_key.call("create_customer", new_customer, via=door)).failed_with("unauthenticated")
    entries = await audit_entries(action=_REFUSED_AS.get(door, "create_customer"), outcome="denied")
    assert [(e.actor_type, e.actor_id, e.error, e.via) for e in entries] == [("anonymous", None, "Unauthenticated", door)] * 2
    assert [e.inputs for e in entries] == [{"claimed_organization": str(shop.org)}, {"claimed_organization": None}]
    assert all(e.organization_id is None for e in entries)

    # No credentials at all: the request is not an attempt to authenticate, so nothing extra is written.
    before = len(await audit_entries(outcome="denied"))
    only_org = client.with_headers({organization_header: str(shop.org)})
    assert (await only_org.call("create_customer", {"name": "M", "email": "m@x.test"}, via=door)).failed_with("unauthenticated")
    assert len(await audit_entries(outcome="denied")) == before


# --- concurrency (Review Focus 3) -------------------------------------------------------------------------------


async def test_concurrent_requests_different_orgs(client: TestClient, door: Via, monkeypatch: pytest.MonkeyPatch) -> None:
    acme = await open_shop(client, door, "acme")
    globex = await open_shop(client, door, "globex")
    expected = {
        acme.org: [await place_order(door, acme, total) for total in ("1.00", "2.00", "3.00")],
        globex.org: [await place_order(door, globex, total) for total in ("4.00", "5.00")],
    }
    callers = [(acme.org, acme.manager), (globex.org, globex.manager)] * 10  # interleaved

    # Count actions in flight, so the test fails if the requests ever stop overlapping.
    in_flight = 0
    most_in_flight = 0

    async def counted(*args: Any, **kwargs: Any) -> Any:
        nonlocal in_flight, most_in_flight
        in_flight += 1
        most_in_flight = max(most_in_flight, in_flight)
        try:
            return await run_action(*args, **kwargs)
        finally:
            in_flight -= 1

    for module in (bast_doors, testing_doors):  # the HTTP doors run actions through `run_served`; internal directly
        monkeypatch.setattr(module, "run_action", counted)

    results = await asyncio.gather(*(who.call("list_orders", via=door) for _, who in callers))

    assert len(results) == 20
    assert most_in_flight > 1, "the requests ran one after another"
    for (org, _), outcome in zip(callers, results, strict=True):
        page = outcome.ok()
        assert ids(page) == expected[org]
        assert {item["organization_id"] for item in page["items"]} == {org}


# --- checkout and events ------------------------------------------------------------------------------------------


async def test_checkout_emits_event(client: TestClient, door: Via) -> None:
    shop = await open_shop(client, door, "acme")
    received: list[tuple[int, int, bool]] = []

    @on("order.created")
    async def remember(order: Any) -> None:
        # Delivered after the commit: the order and its items are visible to a new transaction.
        async with context(actor=SYSTEM, org=order.organization_id):
            from examples.shop.models import Order, OrderItem

            stored = await Order.find(order.id)
            items = await OrderItem.where(order_id=order.id).get()
        received.append((order.id, len(items), stored is not None))

    order = (
        await shop.clerk.call(
            "checkout",
            {
                "customer_id": shop.customer,
                "items": [
                    {"sku": "TEA", "quantity": 3, "unit_price": "4.50"},
                    {"sku": "MUG", "quantity": 1, "unit_price": "12.00"},
                ],
            },
            via=door,
        )
    ).ok()

    assert Decimal(order["total"]) == Decimal("25.50")
    assert order["status"] == "pending" and order["customer_id"] == shop.customer
    assert received == [(order["id"], 2, True)]
    [entry] = await audit_entries(action="checkout")
    assert entry.outcome == "succeeded" and entry.via == door and entry.actor_type == "user"
    assert entry.organization_id == shop.org and entry.record_id == shop.customer


async def test_checkout_rejects_bad_items(client: TestClient, door: Via) -> None:
    shop = await open_shop(client, door, "acme")
    for items in ([], [{"sku": "A", "quantity": 0, "unit_price": "1.00"}], [{"sku": "A", "quantity": 1, "unit_price": "-1"}]):
        refused = await shop.manager.call("checkout", {"customer_id": shop.customer, "items": items}, via=door)
        assert refused.failed_with("validation_error"), (items, refused)
    assert ids((await shop.manager.call("list_orders", via=door)).ok()) == []
    assert await audit_entries(action="checkout") == []  # invalid input is refused before anything runs


async def test_checkout_errors_are_the_same_through_every_door(client: TestClient, door: Via) -> None:
    shop = await open_shop(client, door, "acme")
    items = [{"sku": "A", "quantity": 1, "unit_price": "1.00"}, {"sku": "B", "quantity": 0, "unit_price": "2.00"}]
    refused = await shop.manager.call("checkout", {"customer_id": shop.customer, "items": items}, via=door)
    assert refused.failed_with("validation_error"), refused
    # The REST keys and paths, whichever door the request came through.
    assert refused.details == {"items.1.quantity": [{"code": "greater_than", "message": "Input should be greater than 0"}]}, refused.details


async def test_graphql_describes_object_inputs(client: TestClient) -> None:
    query = """{
      mutation: __type(name: "Mutation") { fields { name args { name type { kind ofType { kind ofType { kind ofType { name } } } } } } }
      item: __type(name: "CheckoutItemInput") { kind inputFields { name type { kind name ofType { name } } } }
    }"""
    data = (await client.graphql(query))["data"]

    checkout = next(f for f in data["mutation"]["fields"] if f["name"] == "checkout")
    items = next(a for a in checkout["args"] if a["name"] == "items")["type"]
    # [CheckoutItemInput!]!
    assert items["kind"] == "NON_NULL" and items["ofType"]["kind"] == "LIST"
    assert items["ofType"]["ofType"]["kind"] == "NON_NULL" and items["ofType"]["ofType"]["ofType"]["name"] == "CheckoutItemInput"

    assert data["item"]["kind"] == "INPUT_OBJECT"
    fields = {f["name"]: (f["type"]["kind"], f["type"]["ofType"]["name"]) for f in data["item"]["inputFields"]}
    assert fields == {"sku": ("NON_NULL", "String"), "quantity": ("NON_NULL", "Int"), "unitPrice": ("NON_NULL", "Decimal")}


@NOT_TOOLS
async def test_customer_import_runs_as_a_job(client: TestClient, door: Via) -> None:
    shop = await open_shop(client, door, "acme")
    people = [{"name": "Ada", "email": "ada@acme.test"}, {"name": "Grace", "email": "grace@acme.test"}]

    queued = (await shop.owner.call("queue_customer_import", {"customers": people}, via=door)).ok()
    job_id = queued["job_id"]
    waiting = (await shop.owner.call("job_status", {"job_id": job_id}, via=door)).ok()
    assert waiting["state"] == "queued" and waiting["name"] == "import_customers"

    assert await run_pending() == 1

    done = (await shop.owner.call("job_status", {"job_id": job_id}, via=door)).ok()
    assert (done["state"], done["done"], done["total"], done["note"]) == ("succeeded", 2, 2, "imported Grace")
    listed = (await shop.owner.call("list_customers", via=door)).ok()
    assert {item["name"] for item in listed["items"]} >= {"Ada", "Grace"}
    # Nobody else in the organization sees it, and a clerk may not queue an import.
    assert (await shop.clerk.call("job_status", {"job_id": job_id}, via=door)).error == "not_found"
    assert (await shop.clerk.call("queue_customer_import", {"customers": people}, via=door)).error == "forbidden"


@NOT_TOOLS
async def test_the_shops_schedule_counts_pending_orders_in_each_organization(client: TestClient, door: Via) -> None:
    import time

    from bast.jobs.runtime import runtime
    from bast.jobs.scheduler import run_due

    acme = await open_shop(client, door, "acme")
    await place_order(door, acme, "50.00")
    await place_order(door, acme, "70.00")
    # What `panther --app examples.shop.app:app scheduler` serves: the schedule `create_app` read
    # from the shop's own config package, with no PYTHONPATH.
    entries = runtime().schedule
    assert [(e.name, e.cron, e.per_organization) for e in entries] == [("pending-orders", "0 * * * *", True)]

    top_of_hour = time.time() // 3600 * 3600
    (job_id,) = await run_due(entries, since=top_of_hour - 60, until=top_of_hour)  # one fire
    assert await run_pending() == 1
    status = (await acme.owner.call("job_status", {"job_id": job_id}, via=door)).ok()
    assert (status["state"], status["note"]) == ("succeeded", "2 orders waiting for approval")
    assert (await acme.clerk.call("job_status", {"job_id": job_id}, via=door)).error == "not_found"


@NOT_TOOLS
async def test_an_orders_invoice_is_downloaded_through_an_expiring_link(client: TestClient, door: Via) -> None:
    from urllib.parse import urlsplit

    from bast.storage import disk

    acme = await open_shop(client, door, "acme")
    globex = await open_shop(client, door, "globex")
    order = await place_order(door, acme, "50.00")
    unbilled = await place_order(door, acme, "60.00")
    invoice = b"%PDF-1.4 invoice for the acme order"
    await disk(unscoped=True).for_organization(acme.org).put(f"invoices/order-{order}.pdf", invoice, content_type="application/pdf")

    # A clerk may ask for the link of an order they can see; it is a short-lived signed URL on the local disk.
    link = (await acme.clerk.call("order_invoice_link", {"order_id": order}, via=door)).ok()
    assert link["expires_in"] == 300
    url = urlsplit(str(link["url"]))
    assert url.path == f"/storage/local/org-{acme.org}/invoices/order-{order}.pdf"
    download = await client.rest.get(f"{url.path}?{url.query}")  # no token: the signature is the authority
    assert download.status_code == 200 and download.content == invoice
    assert download.headers["content-type"] == "application/pdf"
    assert download.headers["x-content-type-options"] == "nosniff"

    # No invoice yet, another organization's order, and bad credentials never yield a link.
    assert (await acme.owner.call("order_invoice_link", {"order_id": unbilled}, via=door)).error == "not_found"
    assert (await globex.owner.call("order_invoice_link", {"order_id": order}, via=door)).error == "not_found"
    forged = client.with_headers({"Authorization": "Bearer not-a-token", client.app.settings.organization_header: str(acme.org)})
    assert (await forged.call("order_invoice_link", {"order_id": order}, via=door)).error == "unauthenticated"
    # Handing out access to a file is audited though the action reads: one entry per attempt that got as far as the action.
    outcomes = [(e.outcome, e.record_id) for e in await audit_entries(action="order_invoice_link", organization_id=acme.org)]
    assert outcomes == [("succeeded", order), ("failed", unbilled)]
    # The link is for that one file: another path under the same signature is refused.
    forged_link = await client.rest.get(f"{url.path.replace('order-' + str(order), 'order-' + str(unbilled))}?{url.query}")
    assert forged_link.status_code == 403
