"""run_action: validate, open a context, load, check the policy, handle, audit."""

from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError

from bast import Action, Context, run_action
from bast.actions import spec_for
from bast.audit import AuditEntry
from bast.context import Actor, context, system
from bast.db import Database
from bast.errors import InvalidInput, NotFound, PolicyDenied
from bast.policies import policy
from bast.tenancy import Organization
from tests.support.shop_actions import ApproveOrder, Checkout, CountOrders
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")
MANAGER = Actor(type="user", id="1", roles=frozenset({"manager"}))
CLERK = Actor(type="user", id="2", roles=frozenset({"clerk"}))


@pytest.fixture(autouse=True)
def order_policies() -> None:
    @policy("orders.approve")
    def can_approve(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return actor.has_role("manager") and isinstance(record, Order)

    @policy("orders.create")
    def can_create(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return actor.type == "user"


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def make_order(org: int) -> int:
    async with context(actor=SYSTEM, org=org):
        customer = Customer(name="Ada", email="ada@example.com")
        await customer.save()
        order = Order(customer_id=customer.id, total=Decimal("10.00"))
        await order.save()
        return order.id


async def status_of(org: int, order_id: int) -> str:
    async with context(actor=SYSTEM, org=org):
        return (await Order.find_or_fail(order_id)).status


async def audit_entries() -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return await AuditEntry.query().order_by("id").get()


async def test_pipeline_success_commits_and_audits(database: Database) -> None:
    org = await make_org("acme")
    order_id = await make_order(org)
    result = await run_action(
        spec_for(ApproveOrder), {"order_id": order_id, "note": "ok"}, actor=MANAGER, organization_id=org, via="internal"
    )
    assert isinstance(result, Order) and result.status == "approved"
    assert await status_of(org, order_id) == "approved"
    [entry] = await audit_entries()
    assert entry.outcome == "succeeded"
    assert entry.via == "internal"
    assert entry.action == "approve_order"
    assert (entry.actor_type, entry.actor_id) == ("user", "1")
    assert entry.organization_id == org
    assert entry.record_id == order_id
    assert entry.inputs == {"order_id": order_id, "note": "ok"}
    assert entry.error is None


async def test_pipeline_denied_rolls_back_and_audits_denied(database: Database) -> None:
    org = await make_org("acme")
    order_id = await make_order(org)
    with pytest.raises(PolicyDenied):
        await run_action(spec_for(ApproveOrder), {"order_id": order_id}, actor=CLERK, organization_id=org, via="rest")
    assert await status_of(org, order_id) == "pending"
    [entry] = await audit_entries()
    assert (entry.outcome, entry.error, entry.via, entry.record_id) == ("denied", "PolicyDenied", "rest", order_id)


async def test_pipeline_failure_rolls_back_and_audits_failed(database: Database) -> None:
    class ExplodeOrder(Action):
        """Approve, then fail."""

        policy = "orders.approve"

        async def handle(self, ctx: Context, order: Order) -> None:
            order.status = "approved"
            await order.save()
            raise RuntimeError("secret detail")

    org = await make_org("acme")
    order_id = await make_order(org)
    with pytest.raises(RuntimeError):
        await run_action(spec_for(ExplodeOrder), {"order_id": order_id}, actor=MANAGER, organization_id=org,
                         via="graphql")
    assert await status_of(org, order_id) == "pending"
    [entry] = await audit_entries()
    assert (entry.outcome, entry.error, entry.action) == ("failed", "RuntimeError", "explode_order")


async def test_other_org_record_is_not_found(database: Database) -> None:
    acme, other = await make_org("acme"), await make_org("other")
    order_id = await make_order(other)
    with pytest.raises(NotFound):
        await run_action(spec_for(ApproveOrder), {"order_id": order_id}, actor=MANAGER, organization_id=acme,
                         via="internal")
    assert await status_of(other, order_id) == "pending"
    assert await audit_entries() == []


async def test_invalid_input_raises_invalid_input_with_details(database: Database) -> None:
    with pytest.raises(InvalidInput) as info:
        await run_action(spec_for(ApproveOrder), {"order_id": "abc", "password": "hunter2"}, actor=MANAGER,
                         organization_id=None, via="internal")
    details = info.value.details
    assert isinstance(details, list)
    locs = {tuple(d["loc"]) for d in details}  # pyright: ignore[reportUnknownVariableType,reportUnknownArgumentType]
    assert locs == {("order_id",), ("password",)}
    assert "hunter2" not in repr(details)  # submitted values are not echoed back
    assert await audit_entries() == []


async def test_reads_not_audited_by_default(database: Database) -> None:
    org = await make_org("acme")
    await make_order(org)
    assert await run_action(spec_for(CountOrders), {}, actor=CLERK, organization_id=org, via="internal") == 1
    assert await audit_entries() == []


async def test_audit_reads_opt_in(database: Database) -> None:
    class AuditedCount(Action):
        """Count orders, audited."""

        policy = "authenticated"
        mutates = False
        audit_reads = True

        async def handle(self, ctx: Context) -> int:
            return await Order.query().count()

    org = await make_org("acme")
    assert await run_action(spec_for(AuditedCount), {}, actor=CLERK, organization_id=org, via="tool") == 0
    [entry] = await audit_entries()
    assert (entry.outcome, entry.via, entry.record_id) == ("succeeded", "tool", None)


async def test_created_record_id_is_audited(database: Database) -> None:
    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org):
        customer = Customer(name="Ada", email="ada@example.com")
        await customer.save()
        customer_id = customer.id
    result = await run_action(spec_for(Checkout), {"customer_id": customer_id, "total": "5.00"}, actor=MANAGER,
                              organization_id=org, via="internal")
    assert isinstance(result, Order)
    [entry] = await audit_entries()
    assert entry.record_id == customer_id  # the first record param wins over the created record
    assert entry.inputs == {"customer_id": customer_id, "total": "5.00"}


async def test_record_id_of_created_model_without_record_params(database: Database) -> None:
    class CreateOrganization(Action):
        """Create an organization (no record parameters)."""

        policy = "public"

        async def handle(self, ctx: Context, slug: str) -> Organization:
            org = Organization(name=slug.title(), slug=slug)
            await org.save()
            return org

    created = await run_action(spec_for(CreateOrganization), {"slug": "new"}, actor=SYSTEM, organization_id=None,
                               via="internal")
    assert isinstance(created, Organization)
    [entry] = await audit_entries()
    assert entry.record_id == created.id


async def test_not_found_inside_handle_is_audited_failed(database: Database) -> None:
    class LookupMissing(Action):
        """Look up a missing order."""

        policy = "public"

        async def handle(self, ctx: Context) -> Order:
            return await Order.find_or_fail(999)

    org = await make_org("acme")
    with pytest.raises(NotFound):
        await run_action(spec_for(LookupMissing), {}, actor=MANAGER, organization_id=org, via="internal")
    [entry] = await audit_entries()
    assert (entry.outcome, entry.error) == ("failed", "NotFound")


async def test_database_errors_become_invalid_input(database: Database) -> None:
    class DuplicateSlug(Action):
        """Create an organization with a slug that is taken."""

        policy = "public"

        async def handle(self, ctx: Context, slug: str) -> None:
            await Organization(name="Dup", slug=slug).save()

    await make_org("taken")
    with pytest.raises(InvalidInput) as info:
        await run_action(spec_for(DuplicateSlug), {"slug": "taken"}, actor=SYSTEM, organization_id=None,
                         via="internal")
    assert isinstance(info.value.__cause__, IntegrityError)  # kept for logs, never in the message
    assert "UNIQUE" not in info.value.message and "slug" not in info.value.message.lower()
    [entry] = await audit_entries()
    assert (entry.outcome, entry.error) == ("failed", "InvalidInput")


async def test_optional_record_param_none_skips_load(database: Database) -> None:
    seen: list[Any] = []

    @policy("seen")
    def record_seen(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        seen.append(record)
        return True

    class MaybeOrder(Action):
        """Optionally takes an order."""

        policy = "seen"
        mutates = False

        async def handle(self, ctx: Context, order: Order | None = None) -> bool:
            return order is None

    assert await run_action(spec_for(MaybeOrder), {}, actor=MANAGER, organization_id=None, via="internal") is True
    assert seen == [None]


async def test_events_dispatch_after_commit(database: Database) -> None:
    from bast.events import on

    got: list[str] = []

    @on("order.approved")
    async def handler(payload: Any) -> None:  # pyright: ignore[reportUnusedFunction]
        got.append(payload.status)

    org = await make_org("acme")
    order_id = await make_order(org)
    await run_action(spec_for(ApproveOrder), {"order_id": order_id}, actor=MANAGER, organization_id=org,
                     via="internal")
    assert got == ["approved"]
