"""The reference shop app (examples/shop), end to end through both doors.

Every test takes the parametrised `door` fixture, so it runs once through REST, once through
GraphQL and once through the tool door, with the same assertions. Organizations, users and roles are made with the built-in auth
actions through the door under test (register, invite, accept, login, API keys).
"""

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from types import ModuleType
from typing import Any

import pytest

from bast import AuditEntry, Bast, on, run_action
from bast import graphql as graphql_door
from bast import rest as rest_door
from bast.mcp import door as tool_door
from bast._context import context, system
from bast.jobs import run_pending
from bast.mail.transports.memory import MemoryTransport
from tests.e2e.conftest import token_in
from tests.e2e.doors import Door, api_key, bearer

PASSWORD = "correct horse battery staple"
SYSTEM = system("e2e")


@dataclass(frozen=True)
class Shop:
    """An organization with one member per role, and one customer."""

    org: int
    owner: dict[str, str]
    manager: dict[str, str]
    clerk: dict[str, str]
    customer: int


async def join(door: Door, outbox: MemoryTransport, inviter: dict[str, str], org: int, email: str, role: str) -> dict[str, str]:
    """Invite `email` with `role`, accept the emailed invitation and log in; returns their headers."""
    door_role = (await door.call("invite", inviter, email=email, role=role)).ok()["role"]
    assert door_role == role
    assert await run_pending(queues=("mail",)) == 1  # the shop has `jobs`: the invitation is queued as a mail job
    token = token_in(outbox.sent[-1][0].text or "")
    accepted = (await door.call("accept", token=token, password=PASSWORD, name=role.title())).ok()
    assert accepted["organization_id"] == org
    tokens = (await door.call("login", email=email, password=PASSWORD)).ok()
    return bearer(tokens["access_token"], org)


async def open_shop(door: Door, outbox: MemoryTransport, slug: str) -> Shop:
    registered = (
        await door.call(
            "register", email=f"owner@{slug}.test", password=PASSWORD, name="Owner", organization_name=slug.title()
        )
    ).ok()
    org: int = registered["organization_id"]
    owner = bearer(registered["access_token"], org)
    manager = await join(door, outbox, owner, org, f"manager@{slug}.test", "manager")
    clerk = await join(door, outbox, owner, org, f"clerk@{slug}.test", "clerk")
    customer = (await door.call("create_customer", owner, name=f"{slug} customer", email=f"buyer@{slug}.test")).ok()
    assert customer["organization_id"] == org
    return Shop(org, owner, manager, clerk, customer["id"])


async def place_order(door: Door, shop: Shop, total: str) -> int:
    order = (await door.call("create_order", shop.owner, customer_id=shop.customer, total=total)).ok()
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


async def test_cross_door_policy_denied(door: Door, outbox: MemoryTransport) -> None:
    shop = await open_shop(door, outbox, "acme")
    order = await place_order(door, shop, "50.00")

    denied = await door.call("approve_order", shop.clerk, id=order)
    assert denied.failed_with("forbidden"), denied

    [entry] = await audit_entries(action="approve_order")
    assert entry.outcome == "denied" and entry.error == "PolicyDenied"
    assert entry.via == door.via and entry.actor_type == "user"
    assert entry.organization_id == shop.org and entry.record_id == order
    assert (await door.call("get_order", shop.manager, id=order)).ok()["status"] == "pending"

    # The manager may approve a pending order, once: an approved order is no longer pending.
    assert (await door.call("approve_order", shop.manager, id=order)).ok()["status"] == "approved"
    again = await door.call("approve_order", shop.manager, id=order)
    assert again.failed_with("forbidden"), again
    outcomes = [entry.outcome for entry in await audit_entries(action="approve_order")]
    assert outcomes == ["denied", "succeeded", "denied"]


async def test_only_owners_edit_orders_directly(door: Door, outbox: MemoryTransport) -> None:
    shop = await open_shop(door, outbox, "acme")
    order = await place_order(door, shop, "50.00")
    before = len(await audit_entries())

    for member in (shop.manager, shop.clerk):
        refused = await door.call("update_order", member, id=order, total="1.00")
        assert refused.failed_with("forbidden"), refused
    edited = (await door.call("update_order", shop.owner, id=order, total="45.00")).ok()
    assert Decimal(edited["total"]) == Decimal("45.00") and edited["status"] == "pending"

    entries = (await audit_entries())[before:]
    assert [(e.action, e.outcome) for e in entries] == [
        ("update_order", "denied"),
        ("update_order", "denied"),
        ("update_order", "succeeded"),
    ]
    for entry in entries:
        assert entry.via == door.via and entry.actor_type == "user" and entry.record_id == order
        assert entry.organization_id == shop.org


async def test_status_is_never_client_input(door: Door, outbox: MemoryTransport) -> None:
    """Order.status is read-only (ruling R16): no create or update can set it, whatever the role, so
    approval only happens through ApproveOrder and its policy."""
    shop = await open_shop(door, outbox, "acme")
    order = await place_order(door, shop, "50.00")
    # REST and the tool door validate the input (422); GraphQL has no such argument, so the query itself is refused.
    refused_code = "bad_request" if door.via == "graphql" else "validation_error"
    before = len(await audit_entries())

    for member in (shop.clerk, shop.manager, shop.owner):
        created = await door.call("create_order", member, customer_id=shop.customer, total="5.00", status="approved")
        assert created.failed_with(refused_code), created
        edited = await door.call("update_order", member, id=order, status="approved")
        assert edited.failed_with(refused_code), edited

    page = (await door.call("list_orders", shop.owner)).ok()
    assert [(item["id"], item["status"]) for item in page["items"]] == [(order, "pending")]
    assert (await audit_entries())[before:] == []  # refused before anything ran


# --- tenancy (Review Focus 1) ----------------------------------------------------------------------------


async def test_cross_org_read_is_not_found(door: Door, outbox: MemoryTransport) -> None:
    acme = await open_shop(door, outbox, "acme")
    globex = await open_shop(door, outbox, "globex")
    theirs = await place_order(door, globex, "75.00")

    fetched = await door.call("get_order", acme.manager, id=theirs)
    assert fetched.failed_with("not_found"), fetched
    missing = await door.call("get_order", acme.manager, id=theirs + 1000)
    # Another organization's order is indistinguishable from one that does not exist.
    assert (fetched.error, fetched.message, fetched.status) == (missing.error, missing.message, missing.status)

    # Its owner still sees it, with its customer through the nested relation (GraphQL).
    own = (await door.call("get_order", globex.manager, id=theirs)).ok()
    assert own["id"] == theirs and own["organization_id"] == globex.org
    if door.via == "graphql":
        assert own["customer"] == {"id": globex.customer, "name": "globex customer"}


async def test_cross_org_mutation_is_not_found(door: Door, outbox: MemoryTransport) -> None:
    acme = await open_shop(door, outbox, "acme")
    globex = await open_shop(door, outbox, "globex")
    theirs = await place_order(door, globex, "75.00")

    approved = await door.call("approve_order", acme.manager, id=theirs)
    assert approved.failed_with("not_found"), approved
    edited = await door.call("update_order", acme.owner, id=theirs, total="1.00")
    assert edited.failed_with("not_found"), edited
    checked_out = await door.call(
        "checkout", acme.manager, customer_id=globex.customer, items=[{"sku": "A", "quantity": 1, "unit_price": "1.00"}]
    )
    assert checked_out.failed_with("not_found"), checked_out
    pointed = await door.call("create_order", acme.owner, customer_id=globex.customer, total="1.00")
    assert pointed.failed_with("validation_error"), pointed  # a reference to another org's record (R9)

    unchanged = (await door.call("get_order", globex.manager, id=theirs)).ok()
    assert unchanged["status"] == "pending" and Decimal(unchanged["total"]) == Decimal("75.00")
    # Ids of records the caller cannot see are refused while loading, before anything runs: no
    # entry. The create ran and was rejected when saving (R9, at flush), so it is audited as failed.
    entries = await audit_entries(organization_id=acme.org, action__in=["approve_order", "update_order", "checkout", "create_order"])
    assert [(e.action, e.outcome, e.error) for e in entries] == [("create_order", "failed", "InvalidInput")]
    assert entries[0].via == door.via and entries[0].actor_type == "user"


# --- record scope -------------------------------------------------------------------------------------------


async def test_record_scope_on_lists(door: Door, outbox: MemoryTransport) -> None:
    shop = await open_shop(door, outbox, "acme")
    small = [await place_order(door, shop, total) for total in ("10.00", "999.99")]
    large = [await place_order(door, shop, total) for total in ("1000.00", "2500.00")]

    assert ids((await door.call("list_orders", shop.clerk)).ok()) == small
    assert ids((await door.call("list_orders", shop.manager)).ok()) == small + large
    assert ids((await door.call("list_orders", shop.owner)).ok()) == small + large

    # The scope narrows every read, not only lists: a large order is not found for the clerk.
    hidden = await door.call("get_order", shop.clerk, id=large[0])
    assert hidden.failed_with("not_found"), hidden
    assert (await door.call("get_order", shop.clerk, id=small[1])).ok()["id"] == small[1]


# --- audit ----------------------------------------------------------------------------------------------------


async def test_every_mutation_audited_once(door: Door, outbox: MemoryTransport) -> None:
    shop = await open_shop(door, outbox, "acme")
    before = len(await audit_entries())

    created = (await door.call("create_order", shop.manager, customer_id=shop.customer, total="20.00")).ok()
    approved = (await door.call("approve_order", shop.manager, id=created["id"])).ok()
    checked_out = (
        await door.call(
            "checkout", shop.manager, customer_id=shop.customer, items=[{"sku": "A", "quantity": 2, "unit_price": "5.00"}]
        )
    ).ok()
    # Reads are not audited.
    await door.call("list_orders", shop.manager)
    await door.call("get_order", shop.manager, id=created["id"])

    entries = (await audit_entries())[before:]
    assert [entry.action for entry in entries] == ["create_order", "approve_order", "checkout"]
    for entry in entries:
        assert entry.outcome == "succeeded" and entry.error is None
        assert entry.via == door.via and entry.actor_type == "user" and entry.actor_id is not None
        assert entry.organization_id == shop.org
    assert [entry.record_id for entry in entries] == [created["id"], approved["id"], shop.customer]
    assert checked_out["id"] not in (created["id"], approved["id"])


async def test_api_key_actor_audited_as_api_key(door: Door, outbox: MemoryTransport) -> None:
    shop = await open_shop(door, outbox, "acme")
    issued = (await door.call("create_api_key", shop.owner, name="till", role="manager")).ok()
    key = api_key(issued["api_key"])

    order = (
        await door.call("checkout", key, customer_id=shop.customer, items=[{"sku": "A", "quantity": 1, "unit_price": "9.99"}])
    ).ok()
    assert (await door.call("approve_order", key, id=order["id"])).ok()["status"] == "approved"

    [created_key] = await audit_entries(action="create_api_key")
    # Creating a key is no tool: the tool door sends it through REST.
    assert created_key.actor_type == "user" and created_key.via == ("rest" if door.via == "tool" else door.via)
    assert issued["api_key"] not in str(created_key.inputs)
    entries = await audit_entries(action__in=["checkout", "approve_order"])
    assert [entry.action for entry in entries] == ["checkout", "approve_order"]
    for entry in entries:
        assert entry.actor_type == "api_key" and entry.actor_id == str(issued["id"])
        assert entry.via == door.via and entry.outcome == "succeeded" and entry.organization_id == shop.org


async def test_refused_caller_is_audited_for_mutations(door: Door, outbox: MemoryTransport) -> None:
    """A member of org A claiming org B is refused while resolving the caller, and audited (I-2)."""
    acme = await open_shop(door, outbox, "acme")
    globex = await open_shop(door, outbox, "globex")
    claimed = {**acme.owner, "X-Organization": str(globex.org)}

    refused = await door.call("create_customer", claimed, name="Mallory", email="m@acme.test")
    assert refused.failed_with("forbidden"), refused
    [entry] = await audit_entries(action="create_customer", outcome="denied")
    assert (entry.via, entry.error, entry.actor_type) == (door.via, "PolicyDenied", "user")
    assert entry.actor_id is not None and entry.organization_id is None and entry.record_id is None
    assert entry.inputs == {"claimed_organization": str(globex.org)}

    # Reads refused the same way are not audited.
    assert (await door.call("list_customers", claimed)).failed_with("forbidden")
    assert await audit_entries(action="list_customers") == []


async def test_bad_credentials_are_audited_for_mutations(door: Door, outbox: MemoryTransport) -> None:
    shop = await open_shop(door, outbox, "acme")
    forged = bearer("not-a-token", shop.org)
    assert (await door.call("create_customer", forged, name="M", email="m@acme.test")).failed_with("unauthenticated")
    assert (await door.call("create_customer", api_key("bast_nope_nope"), name="M", email="m@acme.test")).failed_with(
        "unauthenticated"
    )
    entries = await audit_entries(action="create_customer", outcome="denied")
    assert [(e.actor_type, e.actor_id, e.error, e.via) for e in entries] == [
        ("anonymous", None, "Unauthenticated", door.via)
    ] * 2
    assert [e.inputs for e in entries] == [{"claimed_organization": str(shop.org)}, {"claimed_organization": None}]
    assert all(e.organization_id is None for e in entries)

    # No credentials at all: the request is not an attempt to authenticate, so nothing extra is written.
    before = len(await audit_entries(outcome="denied"))
    assert (await door.call("create_customer", {"X-Organization": str(shop.org)}, name="M", email="m@x.test")).failed_with(
        "unauthenticated"
    )
    assert len(await audit_entries(outcome="denied")) == before


# --- concurrency (Review Focus 3) -------------------------------------------------------------------------------


async def test_concurrent_requests_different_orgs(
    door: Door, outbox: MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = await open_shop(door, outbox, "acme")
    globex = await open_shop(door, outbox, "globex")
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

    monkeypatch.setattr(rest_door, "run_action", counted)
    monkeypatch.setattr(graphql_door, "run_action", counted)
    monkeypatch.setattr(tool_door, "run_action", counted)

    results = await asyncio.gather(*(door.call("list_orders", auth) for _, auth in callers))

    assert len(results) == 20
    assert most_in_flight > 1, "the requests ran one after another"
    for (org, _), outcome in zip(callers, results, strict=True):
        page = outcome.ok()
        assert ids(page) == expected[org]
        assert {item["organization_id"] for item in page["items"]} == {org}


# --- checkout and events ------------------------------------------------------------------------------------------


async def test_checkout_emits_event(door: Door, outbox: MemoryTransport) -> None:
    shop = await open_shop(door, outbox, "acme")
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
        await door.call(
            "checkout",
            shop.clerk,
            customer_id=shop.customer,
            items=[
                {"sku": "TEA", "quantity": 3, "unit_price": "4.50"},
                {"sku": "MUG", "quantity": 1, "unit_price": "12.00"},
            ],
        )
    ).ok()

    assert Decimal(order["total"]) == Decimal("25.50")
    assert order["status"] == "pending" and order["customer_id"] == shop.customer
    assert received == [(order["id"], 2, True)]
    [entry] = await audit_entries(action="checkout")
    assert entry.outcome == "succeeded" and entry.via == door.via and entry.actor_type == "user"
    assert entry.organization_id == shop.org and entry.record_id == shop.customer


async def test_checkout_rejects_bad_items(door: Door, outbox: MemoryTransport) -> None:
    shop = await open_shop(door, outbox, "acme")
    for items in ([], [{"sku": "A", "quantity": 0, "unit_price": "1.00"}], [{"sku": "A", "quantity": 1, "unit_price": "-1"}]):
        refused = await door.call("checkout", shop.manager, customer_id=shop.customer, items=items)
        assert refused.failed_with("validation_error"), (items, refused)
    assert ids((await door.call("list_orders", shop.manager)).ok()) == []
    assert await audit_entries(action="checkout") == []  # invalid input is refused before anything runs


async def test_checkout_errors_are_the_same_through_both_doors(door: Door, outbox: MemoryTransport) -> None:
    shop = await open_shop(door, outbox, "acme")
    items = [{"sku": "A", "quantity": 1, "unit_price": "1.00"}, {"sku": "B", "quantity": 0, "unit_price": "2.00"}]
    refused = await door.call("checkout", shop.manager, customer_id=shop.customer, items=items)
    assert refused.failed_with("validation_error"), refused
    # The REST keys and paths, whichever door the request came through.
    assert [(tuple(d["loc"]), d["type"]) for d in refused.details] == [(("items", 1, "quantity"), "greater_than")], refused.details


async def test_graphql_describes_object_inputs(door: Door) -> None:
    if door.via != "graphql":
        pytest.skip("GraphQL schema")
    query = """{
      mutation: __type(name: "Mutation") { fields { name args { name type { kind ofType { kind ofType { kind ofType { name } } } } } } }
      item: __type(name: "CheckoutItemInput") { kind inputFields { name type { kind name ofType { name } } } }
    }"""
    response = await door.client.post("/graphql", json={"query": query})
    data = response.json()["data"]

    checkout = next(f for f in data["mutation"]["fields"] if f["name"] == "checkout")
    items = next(a for a in checkout["args"] if a["name"] == "items")["type"]
    # [CheckoutItemInput!]!
    assert items["kind"] == "NON_NULL" and items["ofType"]["kind"] == "LIST"
    assert items["ofType"]["ofType"]["kind"] == "NON_NULL" and items["ofType"]["ofType"]["ofType"]["name"] == "CheckoutItemInput"

    assert data["item"]["kind"] == "INPUT_OBJECT"
    fields = {f["name"]: (f["type"]["kind"], f["type"]["ofType"]["name"]) for f in data["item"]["inputFields"]}
    assert fields == {"sku": ("NON_NULL", "String"), "quantity": ("NON_NULL", "Int"), "unitPrice": ("NON_NULL", "String")}


async def test_customer_import_runs_as_a_job(door: Door, outbox: MemoryTransport) -> None:
    from bast.jobs import run_pending

    shop = await open_shop(door, outbox, "acme")
    people = [{"name": "Ada", "email": "ada@acme.test"}, {"name": "Grace", "email": "grace@acme.test"}]

    queued = (await door.call("queue_import", shop.owner, customers=people)).ok()
    job_id = queued["job_id"]
    waiting = (await door.call("job_status", shop.owner, job_id=job_id)).ok()
    assert waiting["state"] == "queued" and waiting["name"] == "import_customers"

    assert await run_pending() == 1

    done = (await door.call("job_status", shop.owner, job_id=job_id)).ok()
    assert (done["state"], done["done"], done["total"], done["note"]) == ("succeeded", 2, 2, "imported Grace")
    listed = (await door.call("list_customers", shop.owner)).ok()
    assert {item["name"] for item in listed["items"]} >= {"Ada", "Grace"}
    # Nobody else in the organization sees it, and a clerk may not queue an import.
    assert (await door.call("job_status", shop.clerk, job_id=job_id)).error == "not_found"
    assert (await door.call("queue_import", shop.clerk, customers=people)).error == "forbidden"


async def test_the_shops_schedule_counts_pending_orders_in_each_organization(door: Door, outbox: MemoryTransport) -> None:
    import time

    from bast.jobs import run_pending
    from bast.jobs.runtime import runtime
    from bast.jobs.scheduler import run_due

    acme = await open_shop(door, outbox, "acme")
    await place_order(door, acme, "50.00")
    await place_order(door, acme, "70.00")
    # What `panther --app examples.shop.app:app scheduler` serves: the schedule `create_app` read
    # from the shop's own config package, with no PYTHONPATH.
    entries = runtime().schedule
    assert [(e.name, e.cron, e.per_organization) for e in entries] == [("pending-orders", "0 * * * *", True)]

    top_of_hour = time.time() // 3600 * 3600
    (job_id,) = await run_due(entries, since=top_of_hour - 60, until=top_of_hour)  # one fire
    assert await run_pending() == 1
    status = (await door.call("job_status", acme.owner, job_id=job_id)).ok()
    assert (status["state"], status["note"]) == ("succeeded", "2 orders waiting for approval")
    assert (await door.call("job_status", acme.clerk, job_id=job_id)).error == "not_found"


async def test_an_orders_invoice_is_downloaded_through_an_expiring_link(door: Door, outbox: MemoryTransport) -> None:
    from urllib.parse import urlsplit

    from bast.storage import disk

    acme = await open_shop(door, outbox, "acme")
    globex = await open_shop(door, outbox, "globex")
    order = await place_order(door, acme, "50.00")
    unbilled = await place_order(door, acme, "60.00")
    invoice = b"%PDF-1.4 invoice for the acme order"
    await disk(unscoped=True).for_organization(acme.org).put(f"invoices/order-{order}.pdf", invoice, content_type="application/pdf")

    # A clerk may ask for the link of an order they can see; it is a short-lived signed URL on the local disk.
    link = (await door.call("invoice_link", acme.clerk, id=order)).ok()
    assert link["expires_in"] == 300
    url = urlsplit(str(link["url"]))
    assert url.path == f"/storage/local/org-{acme.org}/invoices/order-{order}.pdf"
    download = await door.client.get(f"{url.path}?{url.query}")  # no token: the signature is the authority
    assert download.status_code == 200 and download.content == invoice
    assert download.headers["content-type"] == "application/pdf"
    assert download.headers["x-content-type-options"] == "nosniff"

    # No invoice yet, another organization's order, and bad credentials never yield a link.
    assert (await door.call("invoice_link", acme.owner, id=unbilled)).error == "not_found"
    assert (await door.call("invoice_link", globex.owner, id=order)).error == "not_found"
    assert (await door.call("invoice_link", bearer("not-a-token", acme.org), id=order)).error == "unauthenticated"
    # Handing out access to a file is audited though the action reads: one entry per attempt that got as far as the action.
    outcomes = [(e.outcome, e.record_id) for e in await audit_entries(action="order_invoice_link", organization_id=acme.org)]
    assert outcomes == [("succeeded", order), ("failed", unbilled)]
    # The link is for that one file: another path under the same signature is refused.
    forged = await door.client.get(f"{url.path.replace('order-' + str(order), 'order-' + str(unbilled))}?{url.query}")
    assert forged.status_code == 403
