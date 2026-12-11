"""run_action: validate, open a context, load, check the policy, handle, audit."""

import asyncio
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from bast import Action, Bast, Context, Settings, run_action
from bast.actions import spec_for
from bast.audit import AuditEntry
from bast._context import Actor, context, system
from bast.database import Database
from bast.errors import Busy, ConfigurationError, InvalidInput, NotFound, PolicyDenied, Unauthenticated
from bast.pipeline import _sole_refusal  # pyright: ignore[reportPrivateUsage]
from bast.policies import policy
from bast.organizations import Organization
from tests.support.shop_actions import ApproveOrder, Checkout, CountOrders
from tests.support.shop_models import Country, Customer, Order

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
        entries = await AuditEntry.query().order_by("id").get()
    return [entry for entry in entries if entry.action != "context"]  # setup contexts' own entries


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
    # Neither chained (the IntegrityError holds the row's values) nor in the message; the summary names the code.
    assert [info.value.__cause__, info.value.__context__] == [None, None]
    assert info.value.database is not None and info.value.database.error == "IntegrityError"
    assert "UNIQUE" not in info.value.message and "slug" not in info.value.message.lower()
    [entry] = await audit_entries()
    assert (entry.outcome, entry.error) == ("failed", "InvalidInput")


async def test_a_lock_timeout_becomes_busy_chained_to_nothing(database: Database) -> None:
    class Locked(Action):
        """Fail as a lock wait that timed out, holding a bound value."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            raise OperationalError("UPDATE users SET email = ?", ("secret-person@example.com",), _Locked("database is locked"))

    with pytest.raises(Busy) as info:
        await run_action(spec_for(Locked), {}, actor=SYSTEM, organization_id=None, via="internal")
    assert [info.value.__cause__, info.value.__context__] == [None, None]
    assert info.value.database is not None and info.value.database.error == "OperationalError"
    assert "secret-person" not in f"{info.value} {info.value.database!r}"


class _Locked(Exception):
    """A driver error saying the database is locked (SQLite's busy timeout)."""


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


async def test_policy_gets_first_record_param_even_when_none(database: Database) -> None:
    seen: list[Any] = []

    @policy("orders.move")
    def record_seen(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        seen.append(record)
        return True

    class MoveOrder(Action):
        """Optionally move an order to a customer."""

        policy = "orders.move"

        async def handle(self, ctx: Context, order: Order | None, customer: Customer) -> int:
            return customer.id

    org = await make_org("acme")
    order_id = await make_order(org)
    async with context(actor=SYSTEM, org=org):
        customer_id = (await Order.find_or_fail(order_id)).customer_id
    spec = spec_for(MoveOrder)
    assert spec.resource is Order
    await run_action(spec, {"order_id": None, "customer_id": customer_id}, actor=MANAGER, organization_id=org,
                     via="internal")
    assert seen == [None]  # never the Customer: the policy is for the resource, Order
    [entry] = await audit_entries()
    assert entry.record_id is None


async def test_multi_record_action_loads_all_scoped(database: Database) -> None:
    seen: list[Any] = []

    @policy("orders.move")
    def record_seen(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        seen.append(record)
        return True

    class MoveOrder(Action):
        """Move an order to a customer."""

        policy = "orders.move"

        async def handle(self, ctx: Context, order: Order, customer: Customer) -> tuple[int, int]:
            return order.id, customer.id

    acme, other = await make_org("acme"), await make_org("other")
    order_id = await make_order(acme)
    async with context(actor=SYSTEM, org=acme):
        customer_id = (await Order.find_or_fail(order_id)).customer_id
    other_order = await make_order(other)
    async with context(actor=SYSTEM, org=other):
        other_customer = (await Order.find_or_fail(other_order)).customer_id
    spec = spec_for(MoveOrder)
    assert await run_action(spec, {"order_id": order_id, "customer_id": customer_id}, actor=MANAGER,
                            organization_id=acme, via="internal") == (order_id, customer_id)
    assert [type(r) for r in seen] == [Order]
    with pytest.raises(NotFound):  # the second record param is org-scoped too
        await run_action(spec, {"order_id": order_id, "customer_id": other_customer}, actor=MANAGER,
                         organization_id=acme, via="internal")
    assert [e.record_id for e in await audit_entries()] == [order_id]


async def test_cancellation_is_audited_failed_and_rolled_back(database: Database) -> None:
    class CancelOrder(Action):
        """Approve, then get cancelled."""

        policy = "orders.approve"

        async def handle(self, ctx: Context, order: Order) -> None:
            order.status = "approved"
            await order.save()
            raise asyncio.CancelledError()

    org = await make_org("acme")
    order_id = await make_order(org)
    with pytest.raises(asyncio.CancelledError):
        await run_action(spec_for(CancelOrder), {"order_id": order_id}, actor=MANAGER, organization_id=org,
                         via="internal")
    assert await status_of(org, order_id) == "pending"
    [entry] = await audit_entries()
    assert (entry.outcome, entry.error) == ("failed", "CancelledError")


async def test_policy_denied_while_loading_is_audited_denied(database: Database, monkeypatch: pytest.MonkeyPatch
                                                             ) -> None:
    org = await make_org("acme")
    order_id = await make_order(org)

    async def denied(cls: type[Order], id: int) -> Order:
        raise PolicyDenied()

    monkeypatch.setattr(Order, "find_or_fail", classmethod(denied))
    with pytest.raises(PolicyDenied):
        await run_action(spec_for(ApproveOrder), {"order_id": order_id}, actor=MANAGER, organization_id=org,
                         via="internal")
    [entry] = await audit_entries()
    assert (entry.outcome, entry.error) == ("denied", "PolicyDenied")


async def test_success_is_audited_before_events_dispatch(database: Database) -> None:
    from bast.events import on

    outcomes: list[list[str]] = []

    @on("order.approved")
    async def handler(payload: Any) -> None:  # pyright: ignore[reportUnusedFunction]
        outcomes.append([e.outcome for e in await audit_entries()])

    org = await make_org("acme")
    order_id = await make_order(org)
    await run_action(spec_for(ApproveOrder), {"order_id": order_id}, actor=MANAGER, organization_id=org,
                     via="internal")
    assert outcomes == [["succeeded"]]


@pytest.mark.parametrize("actor", [CLERK, MANAGER])
async def test_events_not_dispatched_on_denied_or_failed(database: Database, actor: Actor) -> None:
    from bast.events import on

    got: list[Any] = []

    @on("order.approved")
    async def handler(payload: Any) -> None:  # pyright: ignore[reportUnusedFunction]
        got.append(payload)

    class ApproveThenFail(Action):
        """Approve and emit, then fail."""

        policy = "orders.approve"

        async def handle(self, ctx: Context, order: Order) -> None:
            ctx.emit("order.approved", order)
            raise RuntimeError("boom")

    org = await make_org("acme")
    order_id = await make_order(org)
    spec = spec_for(ApproveOrder if actor is CLERK else ApproveThenFail)
    with pytest.raises(PolicyDenied if actor is CLERK else RuntimeError):
        await run_action(spec, {"order_id": order_id}, actor=actor, organization_id=org, via="internal")
    assert got == []
    [entry] = await audit_entries()
    assert entry.outcome == ("denied" if actor is CLERK else "failed")


async def test_read_only_action_cannot_write(database: Database) -> None:
    """I-3: `mutates = False` runs in a read-only context; a write fails the action and is audited."""
    from bast.errors import ConfigurationError
    @policy("sneaky")
    def anyone(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return True

    class Sneaky(Action):
        """Claims to read, writes."""

        policy = "sneaky"
        mutates = False

        async def handle(self, ctx: Context) -> None:
            await Country(name="Ghana", code="GH").save()

    with pytest.raises(ConfigurationError):
        await run_action(spec_for(Sneaky), {}, actor=MANAGER, organization_id=None, via="internal")
    async with context(actor=SYSTEM, org=None):
        assert await Country.query().get() == []
    entries = [e for e in await audit_entries() if e.action == "sneaky"]
    assert [(e.outcome, e.error) for e in entries] == [("failed", "ConfigurationError")]


async def test_read_only_action_cannot_run_bulk_dml(database: Database) -> None:
    from sqlalchemy import update

    from bast.errors import ConfigurationError

    @policy("sneaky")
    def anyone(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return True

    class SneakyBulk(Action):
        """Claims to read, updates in bulk."""

        policy = "sneaky"
        mutates = False

        async def handle(self, ctx: Context) -> None:
            await ctx.session.execute(update(Order.__table__).values(status="approved"))

    with pytest.raises(ConfigurationError):
        await run_action(spec_for(SneakyBulk), {}, actor=MANAGER, organization_id=None, via="internal")


async def test_pipeline_context_is_not_audited_twice(database: Database) -> None:
    org = await make_org("acme")
    order_id = await make_order(org)
    await run_action(spec_for(ApproveOrder), {"order_id": order_id}, actor=MANAGER, organization_id=org, via="internal")
    assert [e.action for e in await audit_entries() if e.action != "context"] == ["approve_order"]


async def test_action_whose_required_feature_is_off_is_refused(settings: Settings, fresh_process: None) -> None:
    from bast.auth.actions import RequestPasswordReset

    Bast(features=["database", "auth"], settings=settings)  # no mail: nothing would be sent
    with pytest.raises(ConfigurationError, match="needs the 'mail' feature"):
        await run_action(
            spec_for(RequestPasswordReset), {"email": "a@example.com"}, actor=SYSTEM, organization_id=None, via="internal"
        )


async def test_action_excluded_by_an_enabled_feature_is_refused(settings: Settings, fresh_process: None) -> None:
    from bast.auth.actions import AssignRole

    Bast(features=["database", "auth", "organizations"], settings=settings)  # UserRole is not mapped
    with pytest.raises(ConfigurationError, match="is not available when 'organizations' is on"):
        await run_action(
            spec_for(AssignRole), {"user_id": 1, "role": "editor"}, actor=SYSTEM, organization_id=None, via="internal"
        )


# --- a refusal inside an exception group (a TaskGroup child that refused) --------------------------


def test_the_sole_refusal_of_a_group_is_its_only_leaf_when_that_is_a_bast_error() -> None:
    gone = NotFound("gone")
    assert _sole_refusal(ExceptionGroup("one", [gone])) is gone
    assert _sole_refusal(ExceptionGroup("outer", [ExceptionGroup("inner", [gone])])) is gone
    # Never "the first of many", nor a leaf that is not a refusal, nor an error that is no group.
    assert _sole_refusal(ExceptionGroup("two", [gone, Unauthenticated("no")])) is None
    assert _sole_refusal(ExceptionGroup("outer", [ExceptionGroup("a", [gone]), ExceptionGroup("b", [NotFound("x")])])) is None
    assert _sole_refusal(ExceptionGroup("plain", [RuntimeError("boom")])) is None
    assert _sole_refusal(BaseExceptionGroup("cancelled", [asyncio.CancelledError()])) is None
    assert _sole_refusal(gone) is None


@pytest.mark.parametrize("ending", ["succeeded", "denied", "failed"])
async def test_the_contexts_chunk_count_goes_into_the_entry(database: Database, ending: str) -> None:
    """The committed-chunk count of the action's context (a job's `ctx.chunks` loop) is audited, whatever the outcome."""

    class Chunked(Action):
        """Commit two chunks, then end as asked."""

        policy = "public"

        async def handle(self, ctx: Context, ending: str) -> None:
            ctx.chunks_committed = 2
            if ending == "denied":
                raise PolicyDenied()
            if ending == "failed":
                raise RuntimeError("boom")

    if ending == "succeeded":
        await run_action(spec_for(Chunked), {"ending": ending}, actor=MANAGER, organization_id=None, via="internal")
    else:
        with pytest.raises(PolicyDenied if ending == "denied" else RuntimeError):
            await run_action(spec_for(Chunked), {"ending": ending}, actor=MANAGER, organization_id=None, via="internal")
    [entry] = await audit_entries()
    assert (entry.outcome, entry.chunks) == (ending, 2)


async def test_an_entry_without_chunks_has_no_count(database: Database) -> None:
    org = await make_org("acme")
    order_id = await make_order(org)
    await run_action(spec_for(ApproveOrder), {"order_id": order_id}, actor=MANAGER, organization_id=org, via="internal")
    [entry] = await audit_entries()
    assert entry.chunks is None
