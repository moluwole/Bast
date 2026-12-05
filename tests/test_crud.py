"""generate_crud: Meta.expose becomes ordinary actions that run through the one pipeline."""

from decimal import Decimal
from typing import Any

import pytest

from bast import run_action
from bast.actions import ActionSpec, registry
from bast.audit import AuditEntry
from bast._context import Actor, context, system
from bast.crud import generate_crud
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, NotFound, PolicyDenied
from bast import Model, field
from bast.models import registry as models_registry
from bast.models.query import Page
from bast.policies import _policies, ensure_registered, policy  # pyright: ignore[reportPrivateUsage]
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES
from tests.support.shop_models import Country, Customer, Order, OrderItem

SYSTEM = system("test")
USER = Actor(type="user", id="1", roles=frozenset())


@pytest.fixture(autouse=True)
def crud_policies() -> None:
    for name in ("customers", "orders"):
        for op in ("list", "get", "create", "update", "delete"):

            @policy(f"{name}.{op}")
            def allow(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
                return actor.type == "user"


async def make_org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug.title(), slug=slug)
        await org.save()
        return org.id


async def call(spec: ActionSpec, org: int | None, **raw: Any) -> Any:
    return await run_action(spec, raw, actor=USER, organization_id=org, via="internal")


def by_name(specs: list[ActionSpec]) -> dict[str, ActionSpec]:
    return {spec.name: spec for spec in specs}


def test_only_exposed_ops_generated() -> None:
    customers = generate_crud(Customer)
    assert {spec.crud_op for spec in customers} == {"list", "get", "create", "update", "delete"}
    assert set(by_name(customers)) == {
        "list_customers",
        "get_customer",
        "create_customer",
        "update_customer",
        "delete_customer",
    }
    orders = generate_crud(Order)
    assert set(by_name(orders)) == {"list_orders", "get_order"}
    assert generate_crud(OrderItem) == []
    assert "create_order" not in registry
    assert registry["get_order"] is by_name(orders)["get_order"]
    descriptions = {spec.crud_op: spec.description for spec in customers}
    assert descriptions == {
        "list": "List customers.",
        "get": "Get a customer by id.",
        "create": "Create a customer.",
        "update": "Update a customer.",
        "delete": "Delete a customer.",
    }


def test_generate_is_idempotent() -> None:
    first = generate_crud(Customer)
    assert generate_crud(Customer) == first
    assert [spec.name for spec in generate_crud(Customer)] == [spec.name for spec in first]


def test_crud_policy_names() -> None:
    specs = by_name(generate_crud(Customer))
    assert {name: (s.policy, s.mutates) for name, s in specs.items()} == {
        "list_customers": ("customers.list", False),
        "get_customer": ("customers.get", False),
        "create_customer": ("customers.create", True),
        "update_customer": ("customers.update", True),
        "delete_customer": ("customers.delete", True),
    }
    assert specs["get_customer"].record_params == {"customer": Customer}
    assert specs["get_customer"].resource is Customer
    assert specs["update_customer"].record_params == {"customer": Customer}
    assert specs["create_customer"].record_params == {}
    assert specs["create_customer"].resource is Customer
    assert specs["list_customers"].resource is Customer
    assert set(specs["list_customers"].input_model.model_fields) == {"first", "after", "name", "email", "nickname"}
    assert set(by_name(generate_crud(Order))["list_orders"].input_model.model_fields) == {
        "first",
        "after",
        "customer_id",
        "total",
        "status",
    }
    assert set(specs["create_customer"].input_model.model_fields) == {"name", "email", "nickname"}
    assert set(specs["update_customer"].input_model.model_fields) == {"customer_id", "name", "email", "nickname"}


async def test_create_then_get_roundtrip_via_pipeline(database: Database) -> None:
    org = await make_org("acme")
    specs = by_name(generate_crud(Customer))
    created = await call(specs["create_customer"], org, name="Ada", email="ada@example.com")
    assert isinstance(created, Customer) and created.name == "Ada" and created.nickname is None
    fetched = await call(specs["get_customer"], org, customer_id=created.id)
    assert isinstance(fetched, Customer) and fetched.email == "ada@example.com"
    other = await make_org("globex")
    with pytest.raises(NotFound):
        await call(specs["get_customer"], other, customer_id=created.id)
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.query().order_by("id").get()
    entries = [e for e in entries if e.action != "context"]  # setup contexts' own entries
    assert [(e.action, e.outcome, e.record_id) for e in entries] == [("create_customer", "succeeded", created.id)]


async def test_create_validates_input(database: Database) -> None:
    org = await make_org("acme")
    spec = by_name(generate_crud(Customer))["create_customer"]
    with pytest.raises(InvalidInput):
        await call(spec, org, name="Ada")
    with pytest.raises(InvalidInput):
        await call(spec, org, name="Ada", email="a@x.io", bogus=1)


async def test_update_partial(database: Database) -> None:
    org = await make_org("acme")
    specs = by_name(generate_crud(Customer))
    created = await call(specs["create_customer"], org, name="Ada", email="ada@example.com", nickname="A")
    updated = await call(specs["update_customer"], org, customer_id=created.id, name="Ada L")
    assert (updated.name, updated.email, updated.nickname) == ("Ada L", "ada@example.com", "A")
    cleared = await call(specs["update_customer"], org, customer_id=created.id, nickname=None)
    assert (cleared.name, cleared.nickname) == ("Ada L", None)
    with pytest.raises(InvalidInput):
        await call(specs["update_customer"], org, customer_id=created.id, name=None)
    with pytest.raises(InvalidInput):
        await call(specs["update_customer"], org, customer_id=created.id, email=None)
    again = await call(specs["get_customer"], org, customer_id=created.id)
    assert (again.name, again.email) == ("Ada L", "ada@example.com")
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.query().order_by("id").get()
    update_entries = [e for e in entries if e.action == "update_customer"]
    assert update_entries[0].inputs == {"customer_id": created.id, "name": "Ada L"}


async def test_delete(database: Database) -> None:
    org = await make_org("acme")
    specs = by_name(generate_crud(Customer))
    created = await call(specs["create_customer"], org, name="Ada", email="ada@example.com")
    assert await call(specs["delete_customer"], org, customer_id=created.id) is None
    with pytest.raises(NotFound):
        await call(specs["get_customer"], org, customer_id=created.id)


async def test_list_filters_and_pages(database: Database) -> None:
    org = await make_org("acme")
    cust = by_name(generate_crud(Customer))
    orders = by_name(generate_crud(Order))
    ada = await call(cust["create_customer"], org, name="Ada", email="ada@example.com")
    bob = await call(cust["create_customer"], org, name="Bob", email="bob@example.com", nickname="B")
    async with context(actor=SYSTEM, org=org):
        for owner, total, status in [(ada, "1.00", "pending"), (ada, "2.00", "approved"), (bob, "3.00", "approved")]:
            await Order(customer_id=owner.id, total=Decimal(total), status=status).save()
    everyone = await call(cust["list_customers"], org)
    assert isinstance(everyone, Page) and [c.name for c in everyone.items] == ["Ada", "Bob"]
    assert [c.name for c in (await call(cust["list_customers"], org, nickname="B")).items] == ["Bob"]
    first = await call(orders["list_orders"], org, first=2)
    assert len(first.items) == 2 and first.next_cursor is not None
    rest = await call(orders["list_orders"], org, first=2, after=first.next_cursor)
    assert len(rest.items) == 1 and rest.next_cursor is None
    approved = await call(orders["list_orders"], org, status="approved")
    assert [o.total for o in approved.items] == [Decimal("2.00"), Decimal("3.00")]
    by_customer = await call(orders["list_orders"], org, customer_id=ada.id, status="approved")
    assert [o.total for o in by_customer.items] == [Decimal("2.00")]
    with pytest.raises(InvalidInput):
        await call(orders["list_orders"], org, status="bogus")
    with pytest.raises(InvalidInput):
        await call(orders["list_orders"], org, total="not-a-number")
    other = await make_org("globex")
    assert (await call(orders["list_orders"], other)).items == []


async def test_policy_applies_to_crud(database: Database) -> None:
    org = await make_org("acme")
    spec = by_name(generate_crud(Customer))["create_customer"]
    with pytest.raises(PolicyDenied):
        await run_action(
            spec,
            {"name": "A", "email": "a@x.io"},
            actor=Actor(type="api_key", id="k", roles=frozenset()),
            organization_id=org,
            via="internal",
        )


def test_missing_crud_policy_fails_ensure_registered() -> None:
    specs = generate_crud(Country)
    assert specs == []  # not exposed: nothing to register
    names = [spec.policy for spec in generate_crud(Customer)]
    ensure_registered(names)  # registered by the fixture
    with pytest.raises(ConfigurationError, match="customers.create"):
        del _policies["customers.create"]
        ensure_registered(names)


def test_input_schemas_emit_no_warnings() -> None:
    import warnings

    for model in (Customer, Order):
        for spec in generate_crud(model):
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                spec.input_model.model_json_schema()
    update = by_name(generate_crud(Customer))["update_customer"].input_model.model_json_schema()
    assert update["required"] == ["customer_id"]


def test_reserved_filter_names_are_a_configuration_error() -> None:
    class Paged(Model):
        first: str

        class Meta:
            expose = ["list"]

    try:
        with pytest.raises(ConfigurationError, match="first"):
            generate_crud(Paged)
    finally:
        models_registry.unregister("Paged")


async def test_read_only_field_is_not_crud_input(database: Database) -> None:
    """Ruling R16: generated create and update never accept a read-only field (sending it is a
    validation error, nothing is written or audited); it is still returned, and an action's code
    may set it."""

    class CrudTicket(Model):
        title: str
        state: str = field(read_only=True, default="open")

        class Meta:
            expose = ["create", "update"]

    try:
        models_registry.configure(features=frozenset(ALL_FEATURES))
        async with database.engine.begin() as conn:
            await conn.run_sync(CrudTicket.__table__.create)
        policy("crud_tickets.create")(lambda actor, record: True)
        policy("crud_tickets.update")(lambda actor, record: True)
        specs = by_name(generate_crud(CrudTicket))
        assert set(specs["create_crud_ticket"].input_model.model_fields) == {"title"}
        assert set(specs["update_crud_ticket"].input_model.model_fields) == {"crud_ticket_id", "title"}

        org = await make_org("acme")
        with pytest.raises(InvalidInput) as refused:
            await call(specs["create_crud_ticket"], org, title="x", state="closed")
        assert refused.value.code == "validation_error"
        created = await call(specs["create_crud_ticket"], org, title="x")
        assert created.state == "open"
        with pytest.raises(InvalidInput):
            await call(specs["update_crud_ticket"], org, crud_ticket_id=created.id, state="closed")

        async with context(actor=SYSTEM, org=org):  # an action's code may set it
            ticket = await CrudTicket.find_or_fail(created.id)
            ticket.state = "closed"
            await ticket.save()
        async with context(actor=SYSTEM, org=org):
            assert (await CrudTicket.find_or_fail(created.id)).state == "closed"
        async with context(actor=SYSTEM, org=None):
            entries = await AuditEntry.query().get()
        assert [(e.action, e.outcome) for e in entries if e.action != "context"] == [("create_crud_ticket", "succeeded")]
    finally:
        async with database.engine.begin() as conn:
            await conn.run_sync(CrudTicket.__table__.drop, checkfirst=True)
        models_registry.unregister("CrudTicket")


def test_read_only_field_needs_a_value_when_create_is_exposed() -> None:
    class CrudBadge(Model):
        label: str = field(read_only=True)

        class Meta:
            expose = ["create"]

    try:
        with pytest.raises(ConfigurationError, match="read_only"):
            generate_crud(CrudBadge)
    finally:
        models_registry.unregister("CrudBadge")


def test_hidden_field_is_never_output_or_a_list_filter() -> None:
    """I-4: `field(hidden=True)` leaves the output model and the list filters (and so both doors)."""

    class CrudVault(Model):
        label: str
        secret_digest: str = field(hidden=True)

        class Meta:
            expose = ["list", "get"]

    try:
        models_registry.configure(features=frozenset(ALL_FEATURES))
        assert set(CrudVault.output_model().model_fields) == {
            "id", "label", "organization_id", "created_at", "updated_at"
        }
        specs = by_name(generate_crud(CrudVault))
        assert "secret_digest" not in specs["list_crud_vaults"].input_model.model_fields
        assert "label" in specs["list_crud_vaults"].input_model.model_fields
    finally:
        models_registry.unregister("CrudVault")


def test_built_in_secret_hashes_are_hidden() -> None:
    from bast.auth.models import ApiKey, PasswordReset, RefreshToken, User
    from bast.organizations.models import Invitation

    assert "password_hash" not in User.output_model().model_fields
    assert "secret_hash" not in ApiKey.output_model().model_fields
    for model in (RefreshToken, PasswordReset, Invitation):
        assert "token_hash" not in model.output_model().model_fields


async def test_create_and_update_enforce_max_length(database: Database) -> None:
    """The generated input carries `field(max_length=...)`, like `Model.input_model()` does."""
    org = await make_org("acme")
    specs = by_name(generate_crud(Customer))
    with pytest.raises(InvalidInput) as refused:
        await call(specs["create_customer"], org, name="x" * 201, email="a@x.io")
    assert refused.value.code == "validation_error"
    created = await call(specs["create_customer"], org, name="x" * 200, email="a@x.io")
    with pytest.raises(InvalidInput):
        await call(specs["update_customer"], org, customer_id=created.id, name="x" * 201)


# --- hidden implies read-only ---------------------------------------------------------------------


def test_hidden_field_is_read_only_by_default() -> None:
    class CrudKey(Model):
        label: str
        digest: str | None = field(default=None, hidden=True)

        class Meta:
            expose = ["create", "update"]

    try:
        models_registry.configure(features=frozenset(ALL_FEATURES))
        assert CrudKey.__bast__.fields["digest"].read_only is True
        assert "digest" not in CrudKey.input_model().model_fields
        assert "digest" not in CrudKey.input_model(partial=True).model_fields
        specs = by_name(generate_crud(CrudKey))
        assert "digest" not in specs["create_crud_key"].input_model.model_fields
        assert "digest" not in specs["update_crud_key"].input_model.model_fields
    finally:
        models_registry.unregister("CrudKey")


def test_hidden_field_with_read_only_false_is_write_only() -> None:
    class CrudPin(Model):
        label: str
        pin: str = field(hidden=True, read_only=False)

    try:
        models_registry.configure(features=frozenset(ALL_FEATURES))
        assert CrudPin.__bast__.fields["pin"].read_only is False
        assert "pin" in CrudPin.input_model().model_fields
        assert "pin" not in CrudPin.output_model().model_fields
    finally:
        models_registry.unregister("CrudPin")


def test_explicit_read_only_flags_unchanged_for_plain_fields() -> None:
    class CrudPlain(Model):
        plain: str
        ro: str = field(read_only=True, default="x")

    try:
        fields = CrudPlain.__bast__.fields
        assert fields["plain"].read_only is False
        assert fields["ro"].read_only is True
    finally:
        models_registry.unregister("CrudPlain")


def test_hidden_field_without_default_fails_when_create_is_exposed() -> None:
    class CrudSecret(Model):
        secret: str = field(hidden=True)

        class Meta:
            expose = ["create"]

    try:
        with pytest.raises(ConfigurationError, match="read_only=False"):
            generate_crud(CrudSecret)
    finally:
        models_registry.unregister("CrudSecret")


async def test_hidden_field_is_refused_by_generated_create_and_update(database: Database) -> None:
    class CrudToken(Model):
        label: str
        digest: str | None = field(default=None, hidden=True)

        class Meta:
            expose = ["create", "update"]

    try:
        models_registry.configure(features=frozenset(ALL_FEATURES))
        async with database.engine.begin() as conn:
            await conn.run_sync(CrudToken.__table__.create)
        policy("crud_tokens.create")(lambda actor, record: True)
        policy("crud_tokens.update")(lambda actor, record: True)
        specs = by_name(generate_crud(CrudToken))
        org = await make_org("acme")
        with pytest.raises(InvalidInput) as refused:
            await call(specs["create_crud_token"], org, label="a", digest="x")
        assert refused.value.code == "validation_error"
        created = await call(specs["create_crud_token"], org, label="a")
        with pytest.raises(InvalidInput):
            await call(specs["update_crud_token"], org, crud_token_id=created.id, digest="x")
        async with context(actor=SYSTEM, org=org):
            token = await CrudToken.find_or_fail(created.id)
            assert token.digest is None
            token.digest = "set-by-code"
            await token.save()
        async with context(actor=SYSTEM, org=org):
            assert (await CrudToken.find_or_fail(created.id)).digest == "set-by-code"
    finally:
        async with database.engine.begin() as conn:
            await conn.run_sync(CrudToken.__table__.drop, checkfirst=True)
        models_registry.unregister("CrudToken")


def test_hidden_field_requiring_a_feature_is_read_only() -> None:
    class CrudGated(Model):
        label: str
        digest: str | None = field(default=None, hidden=True, requires="organizations")

    try:
        models_registry.configure(features=frozenset(ALL_FEATURES))
        assert CrudGated.__bast__.fields["digest"].read_only is True
        assert "digest" not in CrudGated.input_model().model_fields
    finally:
        models_registry.unregister("CrudGated")


def test_feature_gated_hidden_field_without_default_needs_the_feature_to_refuse_create() -> None:
    class CrudGatedSecret(Model):
        secret: str = field(hidden=True, requires="organizations")

        class Meta:
            expose = ["create"]

    try:
        models_registry.configure(features=frozenset(ALL_FEATURES))
        with pytest.raises(ConfigurationError, match="read_only=False"):
            generate_crud(CrudGatedSecret)
        models_registry.configure(features=frozenset(set(ALL_FEATURES) - {"organizations"}))
        generate_crud(CrudGatedSecret)  # the field does not exist with the feature off
    finally:
        models_registry.unregister("CrudGatedSecret")
