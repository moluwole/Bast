"""`Query.update(**values)` (17tnw2bv7wd): one scoped UPDATE that returns how many rows it changed.

The rows it writes are exactly the rows the same query reads: the context's organization, the live rows of a soft
delete model, the actor's scopes, then the filters. So a filter on a value that must still hold makes it a
compare-and-set (0 or 1), and a wider one a bulk update. The statement never reaches the flush, so `update()`
checks the flush's rules itself: a context, a writable one, an organization for a tenant model, known and writable
fields, valid values and references; `updated_at` moves and `updated_by` is stamped. Models whose every write
must be recorded row by row are refused: change-logged, append-only, and those with realtime subscriptions.
"""

from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import event

import bast
from bast import Model, Q, SoftDelete, field
from bast._context import Actor, context, open_context, system
from bast.audit import AuditEntry
from bast.auth import UserStamps
from bast.change_log import ChangeEntry
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, MissingContextError, PolicyDenied
from bast.models import registry
from bast.models.query import Query
from bast.organizations import Organization
from bast.policies import scope
from tests.conftest import ALL_FEATURES
from tests.support.shop_models import Country, Customer, Order

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")
USER = Actor(type="user", id="5", roles=frozenset())


@pytest.fixture
def models() -> Iterator[dict[str, Any]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class UpTicket(SoftDelete):
            title: str = field(max_length=50)
            step: int = 1
            completed_at: datetime | None = None
            score: float | None = None
            due_on: date | None = None

            class Meta:
                global_model = True

        class UpCode(Model):
            code: str = field(max_length=20, unique=True)

            class Meta:
                global_model = True

        class UpLogged(bast.ChangeLogged):
            name: str

            class Meta:
                global_model = True

        class UpWatched(Model):
            name: str

            class Meta:
                global_model = True
                expose = ["list", "get"]
                subscriptions = ["updated"]

        class UpStamped(UserStamps):
            text: str

            class Meta:
                global_model = True

        class UpSeat(Model):  # a global model whose rows belong to an organization, as Membership's do
            organization: Organization
            role: str = "member"

            class Meta:
                global_model = True

        class UpGrant(Model):  # the same, through a column of another name
            owner_org: Organization
            level: int = 1

            class Meta:
                global_model = True

        registry.configure(features=frozenset(ALL_FEATURES))
        yield {
            "ticket": UpTicket,
            "code": UpCode,
            "logged": UpLogged,
            "watched": UpWatched,
            "stamped": UpStamped,
            "seat": UpSeat,
            "grant": UpGrant,
        }


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def make_orders(org_id: int, totals: list[str], customer_name: str = "Ada") -> list[int]:
    async with context(actor=SYSTEM, org=org_id):
        customer = Customer(name=customer_name, email=f"{customer_name.lower()}@example.com")
        await customer.save()
        ids: list[int] = []
        for total in totals:
            order = Order(customer_id=customer.id, total=Decimal(total))
            await order.save()
            ids.append(order.id)
        return ids


async def statuses(org_id: int) -> dict[int, str]:
    async with context(actor=SYSTEM, org=org_id):
        return {order.id: order.status for order in await Order.query().get()}


async def tickets(model: type[Model], *titles: str) -> list[int]:
    async with context(actor=SYSTEM, org=None):
        made = [model(title=title) for title in titles]
        for record in made:
            await record.save()
        return [record.id for record in made]


# --- bulk and conditional ----------------------------------------------------------------------


async def test_a_bulk_update_writes_every_matching_row_in_one_statement(database: Database) -> None:
    org = await make_org("one")
    small, big, bigger = await make_orders(org, ["5", "50", "500"])
    statements: list[str] = []

    def note(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if statement.lstrip().upper().startswith("UPDATE"):
            statements.append(statement)

    event.listen(database.engine.sync_engine, "before_cursor_execute", note)
    try:
        async with context(actor=SYSTEM, org=org):
            changed = await Order.where(total__gte=Decimal("50")).update(status="approved")
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", note)
    assert changed == 2
    assert len(statements) == 1
    assert await statuses(org) == {small: "pending", big: "approved", bigger: "approved"}


async def test_a_conditional_update_changes_the_row_once_and_then_reports_zero(
    models: dict[str, Any], database: Database
) -> None:
    ticket = models["ticket"]
    (tid,) = await tickets(ticket, "onboarding")
    async with context(actor=SYSTEM, org=None):
        assert await ticket.where(id=tid, completed_at=None).update(completed_at=datetime(2026, 12, 21, 9, 0)) == 1
    async with context(actor=SYSTEM, org=None):
        assert await ticket.where(id=tid, completed_at=None).update(step=3) == 0
    async with context(actor=SYSTEM, org=None):
        stored = await ticket.find_or_fail(tid)
        assert stored.step == 1
        assert stored.completed_at is not None


async def test_an_update_matching_nothing_returns_zero(database: Database) -> None:
    org = await make_org("one")
    await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=org):
        assert await Order.where(total__gt=Decimal("1000")).update(status="approved") == 0


async def test_an_update_may_filter_with_q(database: Database) -> None:
    org = await make_org("one")
    small, middle, big = await make_orders(org, ["5", "50", "500"])
    async with context(actor=SYSTEM, org=org):
        query = Order.where(Q(total__lt=Decimal("10")) | Q(total__gt=Decimal("100")))
        assert await query.update(status="rejected") == 2
    assert await statuses(org) == {small: "rejected", middle: "pending", big: "rejected"}


# --- the read scope is the write scope ---------------------------------------------------------


async def test_an_update_never_reaches_another_organization(database: Database) -> None:
    mine, theirs = await make_org("one"), await make_org("two")
    (my_order,) = await make_orders(mine, ["5"])
    (their_order,) = await make_orders(theirs, ["5"])
    async with context(actor=SYSTEM, org=mine):
        assert await Order.query().update(status="approved") == 1
        assert await Order.where(id=their_order).update(status="approved") == 0
    assert await statuses(mine) == {my_order: "approved"}
    assert await statuses(theirs) == {their_order: "pending"}


async def test_an_update_leaves_out_the_rows_a_scope_hides(database: Database) -> None:
    org = await make_org("one")
    (ada_order,) = await make_orders(org, ["5"], customer_name="Ada")
    (bob_order,) = await make_orders(org, ["5"], customer_name="Bob")
    async with context(actor=SYSTEM, org=org):
        ada = await Customer.where(name="Ada").first_or_fail()

    @scope(Order)
    def own(actor: Actor, query: Query[Order]) -> Query[Order]:
        return query.where(customer_id=ada.id)

    async with context(actor=USER, org=org):
        assert await Order.query().update(status="approved") == 1
    assert await statuses(org) == {ada_order: "approved", bob_order: "pending"}


async def test_an_update_leaves_deleted_rows_alone_unless_asked(models: dict[str, Any], database: Database) -> None:
    ticket = models["ticket"]
    kept, gone = await tickets(ticket, "kept", "gone")
    async with context(actor=SYSTEM, org=None):
        record = await ticket.find_or_fail(gone)
        await record.soft_delete()
    async with context(actor=SYSTEM, org=None):
        assert await ticket.query().update(step=2) == 1
        assert await ticket.query().with_deleted().update(step=3) == 2
        steps = {t.id: t.step for t in await ticket.query().with_deleted().get()}
    assert steps == {kept: 3, gone: 3}


# --- the context rules -------------------------------------------------------------------------


async def test_an_update_needs_a_context(database: Database) -> None:
    with pytest.raises(MissingContextError):
        await Order.query().update(status="approved")


async def test_an_update_is_refused_in_a_read_only_context(database: Database) -> None:
    org = await make_org("one")
    (order,) = await make_orders(org, ["5"])
    with pytest.raises(ConfigurationError, match="read-only"):
        async with open_context(
            actor=SYSTEM, org=org, via="internal", label="read", defer_events=False, read_only=True, audit_writes=False
        ):
            await Order.query().update(status="approved")
    assert await statuses(org) == {order: "pending"}


async def test_an_update_of_a_tenant_model_without_an_organization_is_denied(database: Database) -> None:
    org = await make_org("one")
    await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(PolicyDenied, match="Order"):
            await Order.query().update(status="approved")


async def test_a_global_model_updates_without_an_organization(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        await Country(name="Ghana", code="gh").save()
        assert await Country.where(code="gh").update(name="Republic of Ghana") == 1
        assert (await Country.where(code="gh").first_or_fail()).name == "Republic of Ghana"


# --- values ------------------------------------------------------------------------------------


async def test_an_update_needs_at_least_one_value(database: Database) -> None:
    org = await make_org("one")
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(InvalidInput, match="at least one"):
            await Order.query().update()


async def test_an_unknown_field_is_invalid_input(database: Database) -> None:
    org = await make_org("one")
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(InvalidInput) as caught:
            await Order.query().update(colour="red")
    assert caught.value.details == {"colour": [{"code": "unknown_field", "message": "Unknown field of Order"}]}


@pytest.mark.parametrize("name", ["id", "created_at", "updated_at", "organization_id"])
async def test_a_generated_column_cannot_be_set(database: Database, name: str) -> None:
    org = await make_org("one")
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(InvalidInput) as caught:
            await Order.query().update(**{name: 1})
    assert caught.value.details == {name: [{"code": "cannot_be_updated", "message": "Cannot be updated"}]}


async def test_is_deleted_cannot_be_set_on_a_soft_delete_model(models: dict[str, Any], database: Database) -> None:
    ticket = models["ticket"]
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput, match="soft_delete") as caught:
            await ticket.query().update(is_deleted=True)
    assert caught.value.details == {"is_deleted": [{"code": "cannot_be_updated", "message": "Cannot be updated"}]}


async def test_a_bad_value_is_invalid_input(database: Database) -> None:
    org = await make_org("one")
    (order,) = await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(InvalidInput) as caught:
            await Order.query().update(total="lots")
    assert caught.value.details == {"total": [{"code": "decimal_type", "message": "Input should be a Decimal or a whole number"}]}
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(InvalidInput):
            await Order.query().update(status="lost")
    assert await statuses(org) == {order: "pending"}


async def test_none_is_refused_for_a_required_field(database: Database) -> None:
    org = await make_org("one")
    await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(InvalidInput) as caught:
            await Order.query().update(total=None)
    assert caught.value.details == {"total": [{"code": "missing", "message": "A value is required"}]}


async def test_none_clears_a_nullable_field(models: dict[str, Any], database: Database) -> None:
    ticket = models["ticket"]
    (tid,) = await tickets(ticket, "t")
    async with context(actor=SYSTEM, org=None):
        await ticket.where(id=tid).update(completed_at=datetime(2026, 1, 1))
        assert await ticket.where(id=tid).update(completed_at=None) == 1
        assert (await ticket.find_or_fail(tid)).completed_at is None


async def test_a_unique_clash_is_invalid_input(models: dict[str, Any], database: Database) -> None:
    code = models["code"]
    async with context(actor=SYSTEM, org=None):
        await code(code="a").save()
        await code(code="b").save()
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput, match="conflicts"):
            await code.where(code="b").update(code="a")


async def test_a_reference_to_another_organizations_row_is_refused(database: Database) -> None:
    mine, theirs = await make_org("one"), await make_org("two")
    (order,) = await make_orders(mine, ["5"])
    await make_orders(theirs, ["5"], customer_name="Eve")
    async with context(actor=SYSTEM, org=theirs):
        eve = await Customer.where(name="Eve").first_or_fail()
    async with context(actor=SYSTEM, org=mine):
        with pytest.raises(InvalidInput) as caught:
            await Order.where(id=order).update(customer_id=eve.id)
    assert caught.value.details == {"customer_id": [{"code": "not_found", "message": "No Customer with this id"}]}


async def test_a_reference_in_the_organization_is_written(database: Database) -> None:
    org = await make_org("one")
    (order,) = await make_orders(org, ["5"], customer_name="Ada")
    await make_orders(org, [], customer_name="Bob")
    async with context(actor=SYSTEM, org=org):
        bob = await Customer.where(name="Bob").first_or_fail()
        assert await Order.where(id=order).update(customer_id=bob.id) == 1
        assert (await Order.find_or_fail(order)).customer_id == bob.id


# --- what a write records ----------------------------------------------------------------------


async def test_updated_at_moves(models: dict[str, Any], database: Database) -> None:
    ticket = models["ticket"]
    (tid,) = await tickets(ticket, "t")
    async with context(actor=SYSTEM, org=None):
        before = (await ticket.find_or_fail(tid)).updated_at
    async with context(actor=SYSTEM, org=None):
        await ticket.where(id=tid).update(step=2)
    async with context(actor=SYSTEM, org=None):
        assert (await ticket.find_or_fail(tid)).updated_at > before


async def test_updated_by_is_stamped_with_the_acting_user(models: dict[str, Any], database: Database) -> None:
    from bast.auth import User

    stamped = models["stamped"]
    async with context(actor=SYSTEM, org=None):
        user = User(email="u@example.com", password_hash="x", name="U")
        await user.save()
        note = stamped(text="a")
        await note.save()
    actor = Actor(type="user", id=str(user.id), roles=frozenset())
    async with context(actor=actor, org=None):
        assert await stamped.where(id=note.id).update(text="b") == 1
    async with context(actor=SYSTEM, org=None):
        stored = await stamped.find_or_fail(note.id)
        assert stored.updated_by_id == user.id
        assert stored.created_by_id is None


async def test_a_record_loaded_before_the_update_reads_the_new_value(database: Database) -> None:
    org = await make_org("one")
    (order,) = await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=org):
        loaded = await Order.find_or_fail(order)
        await Order.where(id=order).update(status="approved")
        assert loaded.status == "approved"


async def test_pending_changes_are_written_before_the_update(database: Database) -> None:
    org = await make_org("one")
    (order,) = await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=org):
        loaded = await Order.find_or_fail(order)
        loaded.total = Decimal("80")  # not saved: the update's statement must see it
        assert await Order.where(total__gte=Decimal("50")).update(status="approved") == 1
    assert await statuses(org) == {order: "approved"}


# --- refused models and queries ----------------------------------------------------------------


async def test_a_change_logged_model_is_refused_by_name(models: dict[str, Any], database: Database) -> None:
    logged = models["logged"]
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(ConfigurationError, match="UpLogged is ChangeLogged"):
            await logged.query().update(name="x")


async def test_a_model_with_realtime_subscriptions_is_refused(models: dict[str, Any], database: Database) -> None:
    watched = models["watched"]
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(ConfigurationError, match="UpWatched has realtime subscriptions"):
            await watched.query().update(name="x")


async def test_an_append_only_model_is_refused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(ConfigurationError, match="ChangeEntry is append-only"):
            await ChangeEntry.query().update(action="x")


async def test_a_query_with_an_order_or_a_limit_is_refused(database: Database) -> None:
    org = await make_org("one")
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(ConfigurationError, match="order_by"):
            await Order.query().order_by("-total").update(status="approved")
        with pytest.raises(ConfigurationError, match="limit"):
            await Order.query().limit(1).update(status="approved")


# --- round 2: audit, soft delete with Q, the count, values --------------------------------------


async def test_an_update_alone_is_audited_like_a_save(database: Database) -> None:
    org = await make_org("one")
    await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=org, label="approve-all"):
        assert await Order.query().update(status="approved") == 1
    async with context(actor=SYSTEM, org=org, label="read-only-look"):
        await Order.query().count()
    async with context(actor=SYSTEM, org=None):
        assert [e.action for e in await AuditEntry.where(Q(action="approve-all") | Q(action="read-only-look")).get()] == [
            "approve-all"
        ]


async def test_an_or_never_reaches_deleted_rows(models: dict[str, Any], database: Database) -> None:
    ticket = models["ticket"]
    kept, gone = await tickets(ticket, "kept", "gone")
    async with context(actor=SYSTEM, org=None):
        await (await ticket.find_or_fail(gone)).soft_delete()
    async with context(actor=SYSTEM, org=None):
        assert await ticket.where(Q(id=gone) | Q(title="kept")).update(step=2) == 1
        assert await ticket.where(Q(id=gone) | Q(title="kept")).only_deleted().update(step=3) == 1
        assert await ticket.where(Q(id=gone) | Q(title="kept")).with_deleted().update(step=4) == 2
        steps = {t.id: t.step for t in await ticket.query().with_deleted().get()}
    assert steps == {kept: 4, gone: 4}


async def test_a_row_set_to_its_own_value_still_counts(database: Database) -> None:
    org = await make_org("one")
    await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=org):
        assert await Order.where(status="pending").update(status="pending") == 1


@pytest.mark.parametrize(
    ("values", "field_name", "code"),
    [
        ({"step": "5"}, "step", "int_type"),
        ({"step": True}, "step", "int_type"),
        ({"step": 2**63}, "step", "bigint_range"),
        ({"title": "x" * 51}, "title", "string_too_long"),
        ({"score": float("nan")}, "score", "finite_number"),
        ({"score": float("inf")}, "score", "finite_number"),
        ({"score": 10**400}, "score", "bigint_range"),
        ({"due_on": datetime(2026, 1, 1)}, "due_on", "date_type"),
        ({"completed_at": date(2026, 1, 1)}, "completed_at", "datetime_type"),
    ],
)
async def test_a_value_the_field_does_not_hold_is_invalid_input(
    models: dict[str, Any], database: Database, values: dict[str, Any], field_name: str, code: str
) -> None:
    ticket = models["ticket"]
    await tickets(ticket, "one")
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput) as caught:
            await ticket.query().update(**values)
    assert {name: [entry["code"] for entry in found] for name, found in (caught.value.details or {}).items()} == {field_name: [code]}


async def test_an_int_is_a_float_and_a_decimal_as_for_a_save(models: dict[str, Any], database: Database) -> None:
    ticket = models["ticket"]
    (tid,) = await tickets(ticket, "one")
    org = await make_org("one")
    (order,) = await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=None):
        assert await ticket.where(id=tid).update(score=3) == 1
        assert (await ticket.find_or_fail(tid)).score == 3.0
    async with context(actor=SYSTEM, org=org):
        assert await Order.where(id=order).update(total=7) == 1
        assert (await Order.find_or_fail(order)).total == Decimal("7")


async def test_a_decimal_past_the_column_precision_is_invalid_input(database: Database) -> None:
    org = await make_org("one")
    await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(InvalidInput) as caught:
            await Order.query().update(total=Decimal("1e40"))
    assert caught.value.details == {
        "total": [{"code": "decimal_whole_digits", "message": "Decimal input should have no more than 16 digits before the decimal point"}]
    }


async def test_an_or_naming_another_organization_s_row_never_writes_it(database: Database) -> None:
    mine, theirs = await make_org("one"), await make_org("two")
    (own,) = await make_orders(mine, ["5"])
    (foreign,) = await make_orders(theirs, ["5"], customer_name="Bob")
    async with context(actor=SYSTEM, org=mine):
        assert await Order.where(Q(id=foreign) | Q(id=own)).update(status="approved") == 1
    assert await statuses(mine) == {own: "approved"}
    assert await statuses(theirs) == {foreign: "pending"}



# --- global models whose rows belong to an organization ----------------------------------------


async def seats(model: type[Model], column: str, *orgs: int) -> list[int]:
    async with context(actor=SYSTEM, org=None):
        made = [model(**{column: org}) for org in orgs]
        for record in made:
            await record.save()
        return [record.id for record in made]


@pytest.mark.parametrize(("key", "column"), [("seat", "organization_id"), ("grant", "owner_org_id")])
@pytest.mark.parametrize("org_in_context", [True, False])
async def test_an_update_of_an_organization_s_rows_must_filter_its_organization(
    models: dict[str, Any], database: Database, key: str, column: str, org_in_context: bool
) -> None:
    model = models[key]
    one, two = await make_org("one"), await make_org("two")
    await seats(model, column, one, two)
    value = {"role": "admin"} if key == "seat" else {"level": 2}
    async with context(actor=SYSTEM, org=one if org_in_context else None):
        with pytest.raises(ConfigurationError, match=rf"{model.__name__}.*{column}"):
            await model.query().update(**value)
        with pytest.raises(ConfigurationError, match=column):
            await model.where(Q(**{column: one}) | Q(id=1)).update(**value)  # an OR does not hold it to one


async def test_a_filter_on_the_organization_column_lets_the_update_run(models: dict[str, Any], database: Database) -> None:
    seat, grant = models["seat"], models["grant"]
    one, two = await make_org("one"), await make_org("two")
    mine, theirs = await seats(seat, "organization_id", one, two)
    await seats(grant, "owner_org_id", one, two)
    async with context(actor=SYSTEM, org=one):
        assert await seat.where(organization_id=one).update(role="admin") == 1
        assert await seat.where(Q(organization_id=one) & Q(role="admin")).update(role="owner") == 1
        assert await seat.where(organization_id__in=[one]).update(role="owner") == 1
        assert await grant.where(owner_org_id=one).update(level=2) == 1
    async with context(actor=SYSTEM, org=None):
        assert {s.id: s.role for s in await seat.query().get()} == {mine: "owner", theirs: "member"}
        assert sorted(g.level for g in await grant.query().get()) == [1, 2]


async def test_an_update_never_moves_an_organization_s_row(models: dict[str, Any], database: Database) -> None:
    grant = models["grant"]
    one, two = await make_org("one"), await make_org("two")
    await seats(grant, "owner_org_id", one)
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput) as caught:
            await grant.where(owner_org_id=one).update(owner_org_id=two)
    assert caught.value.details == {"owner_org_id": [{"code": "cannot_be_updated", "message": "Cannot be updated"}]}


async def test_a_decimal_with_more_places_than_its_field_is_refused_not_rounded(database: Database) -> None:
    org = await make_org("one")
    (order,) = await make_orders(org, ["5"])
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(InvalidInput) as caught:
            await Order.query().update(total=Decimal("1.234"))
    assert caught.value.details == {
        "total": [{"code": "decimal_max_places", "message": "Decimal input should have no more than 2 decimal places"}]
    }
    async with context(actor=SYSTEM, org=org):
        assert await Order.query().update(total=Decimal("1.230")) == 1  # trailing zeros fit two places
        assert (await Order.find(order)).total == Decimal("1.23")
