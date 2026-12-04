from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

import pydantic
import pytest

from bast import HasMany, Model, field
from bast._context import context, system
from bast.database import Database
from bast.errors import ConfigurationError
from bast.models import registry
from tests.conftest import ALL_FEATURES
from bast.organizations import Organization
from tests.support.shop_models import (
    Country,
    Customer,
    Order,
    OrderItem,
    customer_id_of,
    order_id_of,
    organization_id_of,
)

ALL = frozenset(ALL_FEATURES)


def test_table_name_and_columns() -> None:
    assert Order.__table__.name == "orders"
    columns = set(Order.__table__.c.keys())
    assert {"id", "created_at", "updated_at", "organization_id", "customer_id", "total", "status"} <= columns
    assert "items" not in columns


def test_default_table_names_are_snake_plural() -> None:
    assert OrderItem.__table__.name == "order_items"
    assert Country.__table__.name == "countries"
    assert Organization.__table__.name == "organizations"
    assert Order.__bast__.plural == "orders"


def test_global_model_has_no_org_column() -> None:
    assert "organization_id" not in Country.__table__.c
    assert "organization_id" not in Organization.__table__.c


def test_tenant_model_org_column_is_indexed_non_null_fk() -> None:
    column = Order.__table__.c["organization_id"]
    assert column.nullable is False
    assert column.index is True
    assert {fk.target_fullname for fk in column.foreign_keys} == {"organizations.id"}


def test_relations_are_recorded_and_belongs_to_has_fk() -> None:
    registry.configure(features=ALL)
    customer = Order.__bast__.relations["customer"]
    assert (customer.kind, customer.column, customer.target) == ("belongs_to", "customer_id", Customer)
    items = Order.__bast__.relations["items"]
    assert (items.kind, items.target, items.remote_column) == ("has_many", OrderItem, "order_id")
    fks = {fk.target_fullname for fk in Order.__table__.c["customer_id"].foreign_keys}
    assert fks == {"customers.id"}
    assert Order.__table__.c["customer_id"].nullable is False


def test_registry_resolves_models_by_name() -> None:
    assert registry.resolve("Order") is Order
    assert registry.models["Organization"] is Organization
    with pytest.raises(ConfigurationError):
        registry.resolve("NoSuchModel")


def test_organization_slug_is_unique() -> None:
    assert Organization.__table__.c["slug"].unique is True


def test_literal_field_rejects_invalid_value() -> None:
    with pytest.raises(pydantic.ValidationError):
        Order.input_model(partial=False)(customer_id=1, total="9.50", status="bogus")


def test_input_model_shape() -> None:
    model = Order.input_model(partial=False)
    assert set(model.model_fields) == {"customer_id", "total", "status"}
    data = model(customer_id=1, total="9.50")
    assert data.model_dump() == {"customer_id": 1, "total": Decimal("9.50"), "status": "pending"}
    with pytest.raises(pydantic.ValidationError):
        model(customer_id=1)  # total is required
    with pytest.raises(pydantic.ValidationError):
        model(customer_id=1, total="1", organization_id=2)  # unknown fields rejected


def test_partial_input_model_makes_everything_optional() -> None:
    model = Order.input_model(partial=True)
    assert model().model_dump(exclude_unset=True) == {}
    assert model(status="approved").model_dump(exclude_unset=True) == {"status": "approved"}
    with pytest.raises(pydantic.ValidationError):
        model(status="bogus")
    with pytest.raises(pydantic.ValidationError):
        model(total=None)  # non-nullable field cannot be nulled


def test_output_model_serialises_decimal_as_string() -> None:
    now = datetime.now(UTC)
    obj = Order(
        id=1, organization_id=1, customer_id=2, total=Decimal("9.5"), created_at=now, updated_at=now
    )
    dumped = Order.output_model().model_validate(obj).model_dump(mode="json")
    assert dumped["total"] == "9.50"
    assert dumped["status"] == "pending"
    assert dumped["customer_id"] == 2
    assert "items" not in dumped


def test_instance_defaults_and_unknown_kwargs() -> None:
    assert Order(total=Decimal("1")).status == "pending"
    with pytest.raises(TypeError):
        Order(nope=1)


def test_unsupported_annotation_raises() -> None:
    with pytest.raises(ConfigurationError) as excinfo:

        class BadSetModel(Model):
            x: set[int]

    assert "BadSetModel.x" in str(excinfo.value)
    assert "BadSetModel" not in registry.models
    assert "bad_set_models" not in registry.metadata.tables


def test_unknown_meta_option_raises() -> None:
    with pytest.raises(ConfigurationError, match="globel"):

        class BadMetaModel(Model):
            name: str

            class Meta:
                globel = True

    assert "BadMetaModel" not in registry.models


def test_reserved_field_name_raises() -> None:
    with pytest.raises(ConfigurationError, match="created_at"):

        class BadReservedModel(Model):
            created_at: str

    assert "BadReservedModel" not in registry.models


def test_explicit_fk_annotation_is_the_generated_column() -> None:
    registry.configure(features=ALL)
    assert list(Order.__bast__.fields) == ["customer_id", "total", "status"]
    assert Order.__bast__.fields["customer_id"].relation == "customer"
    assert list(OrderItem.__bast__.fields)[0] == "order_id"  # annotated before its belongs-to
    assert OrderItem.__bast__.fields["order_id"].relation == "order"
    assert {fk.target_fullname for fk in OrderItem.__table__.c["order_id"].foreign_keys} == {"orders.id"}
    assert set(Order.input_model(partial=False).model_fields) == {"customer_id", "total", "status"}
    assert "organization_id" not in Customer.input_model(partial=False).model_fields
    order = Order(customer_id=7, total=Decimal("1"))
    assert customer_id_of(order) == 7
    assert order_id_of(OrderItem(order_id=3)) == 3
    assert organization_id_of(Customer(organization_id=5)) == 5


def test_explicit_nullable_fk_annotation_must_match() -> None:
    class DeclOptionalFk(Model):
        customer: Customer | None
        customer_id: int | None

    try:
        registry.configure(features=ALL)
        assert DeclOptionalFk.__table__.c["customer_id"].nullable is True
    finally:
        registry.unregister("DeclOptionalFk")


@pytest.mark.parametrize(
    "build",
    [
        lambda: type("BadFkStr", (Model,), {"__annotations__": {"customer": Customer, "customer_id": str}}),
        lambda: type(
            "BadFkFirst", (Model,), {"__annotations__": {"customer_id": "int | None", "customer": Customer}}
        ),
        lambda: type(
            "BadFkNullable", (Model,), {"__annotations__": {"customer": Customer | None, "customer_id": int}}
        ),
        lambda: type(
            "BadFkDefault",
            (Model,),
            {"__annotations__": {"customer": Customer, "customer_id": int}, "customer_id": 1},
        ),
        lambda: type("BadOrgId", (Model,), {"__annotations__": {"organization_id": "int | None"}}),
    ],
)
def test_mismatched_generated_column_annotation_raises(build: Any) -> None:
    with pytest.raises(ConfigurationError, match="_id"):
        build()
    assert not any(name.startswith("Bad") for name in registry.models)


def test_belongs_to_organization_on_tenant_model_clashes() -> None:
    with pytest.raises(ConfigurationError, match="organization_id"):

        class BadOrgModel(Model):
            organization: Organization

    assert "BadOrgModel" not in registry.models


def test_duplicate_model_name_raises() -> None:
    with pytest.raises(ConfigurationError, match="Order"):

        class Order(Model):  # noqa: F811 - deliberately clashes with the shop model
            name: str


def test_unknown_relation_target_fails_configure_without_side_effects() -> None:
    class DeclDangling(Model):
        thing: "NoSuchThing"  # type: ignore[name-defined]  # noqa: F821

    try:
        with pytest.raises(ConfigurationError, match="NoSuchThing"):
            registry.configure(features=ALL)
    finally:
        registry.unregister("DeclDangling")
    assert "DeclDangling" not in registry.models
    assert "decl_danglings" not in registry.metadata.tables
    registry.configure(features=ALL)  # the rest of the registry is still healthy


def test_string_annotations_and_field_options() -> None:
    class DeclNote(Model):
        customer: "Customer | None"
        body: str = field(max_length=200, index=True)
        tag: str = field(unique=True, max_length=40, default="general")
        extra: "dict[str, Any] | None" = None
        flagged: bool = False
        due: datetime | None = None

    try:
        registry.configure(features=ALL)
        table = DeclNote.__table__
        assert table.c["customer_id"].nullable is True
        assert table.c["body"].index is True
        assert table.c["extra"].nullable is True
        # unique on a tenant model is unique per organization
        assert table.c["tag"].unique is not True
        assert any(
            {c.name for c in constraint.columns} == {"organization_id", "tag"}
            for constraint in table.constraints
            if constraint.__class__.__name__ == "UniqueConstraint"
        )
        model = DeclNote.input_model(partial=False)
        with pytest.raises(pydantic.ValidationError):
            model(body="x" * 201)
        assert model(body="hi").model_dump() == {
            "customer_id": None,
            "body": "hi",
            "tag": "general",
            "extra": None,
            "flagged": False,
            "due": None,
        }
    finally:
        registry.unregister("DeclNote")


def test_has_many_requires_back_reference() -> None:
    class DeclLonely(Model):
        children: HasMany["Country"]

    try:
        with pytest.raises(ConfigurationError, match="children"):
            registry.configure(features=ALL)
    finally:
        registry.unregister("DeclLonely")


async def test_round_trip_through_database(database: Database) -> None:
    async with context(actor=system("t"), org=None) as ctx:
        org = Organization(name="Acme", slug="acme")
        ctx.session.add(org)
    async with context(actor=system("t"), org=org.id) as ctx:
        customer = Customer(name="Ada", email="ada@example.com", organization_id=org.id)
        ctx.session.add(customer)
        await ctx.session.flush()
        order = Order(customer_id=customer.id, total=Decimal("9.5"), organization_id=org.id)
        ctx.session.add(order)
        await ctx.session.flush()
        ctx.session.add(
            OrderItem(
                order_id=order.id, sku="A-1", quantity=2, unit_price=Decimal("4.75"), organization_id=org.id
            )
        )
        order_id = order.id

    async with context(actor=system("t"), org=org.id) as ctx:
        loaded: Any = await ctx.session.get(Order, order_id)
        assert loaded is not None
        assert loaded.total == Decimal("9.50")
        assert loaded.status == "pending"
        assert loaded.created_at.tzinfo is not None
        assert loaded.created_at.utcoffset().total_seconds() == 0
        dumped = Order.output_model().model_validate(loaded).model_dump(mode="json")
        assert dumped["total"] == "9.50"


def test_registry_snapshot_sets_models_aside_and_restores_them() -> None:
    """Test isolation for a second app whose models reuse names (the e2e shop): `keep` sets the
    rest aside with their tables; everything declared inside is forgotten on exit."""
    original_customer = registry.models["Customer"]
    original_table = registry.metadata.tables["customers"]
    before_models = dict(registry.models)
    before_tables = dict(registry.metadata.tables)

    with registry._registry_snapshot(keep=lambda model: model.__module__.startswith("bast.")):  # pyright: ignore[reportPrivateUsage]
        assert "Customer" not in registry.models and "customers" not in registry.metadata.tables
        assert "Organization" in registry.models and "organizations" in registry.metadata.tables

        class Customer(Model):  # the same name and table as the shared test model
            nickname: str

        assert registry.models["Customer"] is Customer
        registry.configure(features=ALL)
        assert registry.metadata.tables["customers"] is Customer.__table__

    assert registry.models == before_models and registry.models["Customer"] is original_customer
    assert dict(registry.metadata.tables) == before_tables
    assert registry.metadata.tables["customers"] is original_table


def test_registry_snapshot_without_keep_forgets_new_models() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        class DeclSnapshotOnly(Model):
            title: str

        assert "DeclSnapshotOnly" in registry.models
    assert "DeclSnapshotOnly" not in registry.models
    assert "decl_snapshot_onlies" not in registry.metadata.tables
    assert "Customer" in registry.models


def test_read_only_field_is_output_only() -> None:
    """Ruling R16: `field(read_only=True)` keeps a field out of create and update input; its value
    comes from the default or from action code, and it is still in the output."""

    class DeclTicket(Model):
        title: str
        state: Literal["open", "closed"] = field(read_only=True, default="open")
        closed_by: str | None = field(read_only=True, default=None)

    try:
        assert DeclTicket.__bast__.fields["state"].read_only is True
        assert DeclTicket.__bast__.fields["title"].read_only is False
        assert set(DeclTicket.input_model(partial=False).model_fields) == {"title"}
        assert set(DeclTicket.input_model(partial=True).model_fields) == {"title"}
        with pytest.raises(pydantic.ValidationError):
            DeclTicket.input_model(partial=False)(title="x", state="closed")  # extra="forbid"
        assert {"state", "closed_by"} <= set(DeclTicket.output_model().model_fields)
        ticket = DeclTicket(title="x")
        assert ticket.state == "open"
        ticket.state = "closed"  # code may set it
        assert DeclTicket(title="y", state="closed").state == "closed"
    finally:
        registry.unregister("DeclTicket")


def test_read_only_is_for_plain_fields() -> None:
    with pytest.raises(ConfigurationError, match="read_only"):

        class DeclReadOnlyRef(Model):  # pyright: ignore[reportUnusedClass]
            customer: Customer = field(read_only=True)

    with pytest.raises(ConfigurationError, match="read_only"):

        class DeclReadOnlyFk(Model):  # pyright: ignore[reportUnusedClass]
            customer: Customer
            customer_id: int = field(read_only=True)

    assert "DeclReadOnlyRef" not in registry.models and "DeclReadOnlyFk" not in registry.models


# --- tables follow features ----------------------------------------------------------------------


def test_tenant_model_has_no_org_column_without_organizations():
    registry.configure(features=frozenset({"database"}))
    assert "organization_id" not in Customer.__table__.c


def test_tenant_model_gets_org_column_with_organizations():
    registry.configure(features=frozenset({"database", "auth", "organizations"}))
    col = Customer.__table__.c.organization_id
    assert not col.nullable and {fk.column.table.name for fk in col.foreign_keys} == {"organizations"}


def test_metadata_holds_only_enabled_modules_tables():
    registry.configure(features=frozenset({"database"}))
    assert not {"organizations", "users", "bast_audit_entries", "memberships"} & set(registry.metadata.tables)


def test_audit_table_without_organizations_has_no_fk():
    registry.configure(features=frozenset({"database", "audit"}))
    assert not registry.metadata.tables["bast_audit_entries"].c.organization_id.foreign_keys


def test_built_in_models_of_disabled_features_are_unmapped():
    from bast.audit import AuditEntry
    from bast.auth import User

    registry.configure(features=frozenset({"database"}))
    for model in (Organization, User, AuditEntry):
        assert not model.__bast__.mapped and not hasattr(model, "__table__")
    assert Customer.__bast__.mapped and not Customer.__bast__.tenant
    registry.configure(features=ALL)  # and back: built again, tenant again
    assert Organization.__bast__.mapped and Customer.__bast__.tenant
    assert "organization_id" in Customer.__table__.c


def test_meta_requires_and_excluded_by():
    class DeclAuditOnly(Model):
        note: str

        class Meta:
            requires = ("audit",)

    class DeclWithoutOrgs(Model):
        note: str

        class Meta:
            excluded_by = ["organizations"]

    try:
        registry.configure(features=frozenset({"database", "audit"}))
        assert {"decl_audit_onlies", "decl_without_orgses"} <= set(registry.metadata.tables)
        registry.configure(features=ALL)
        assert "decl_audit_onlies" in registry.metadata.tables
        assert "decl_without_orgses" not in registry.metadata.tables and not DeclWithoutOrgs.__bast__.mapped
        registry.configure(features=frozenset({"database"}))
        assert "decl_audit_onlies" not in registry.metadata.tables
    finally:
        registry.unregister("DeclAuditOnly")
        registry.unregister("DeclWithoutOrgs")


@pytest.mark.parametrize("meta", [{"requires": ("databse",)}, {"excluded_by": "audit"}])
def test_meta_feature_lists_must_name_features(meta: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError, match="feature names"):
        type("DeclBadMetaFeatures", (Model,), {"__annotations__": {"x": str}, "Meta": type("Meta", (), meta)})
    assert "DeclBadMetaFeatures" not in registry.models


def test_field_requires_a_feature():
    class DeclOptionalNote(Model):
        title: str
        audit_note: str | None = field(requires="audit", default=None)
        customer: Customer | None = field(requires="audit")

    try:
        registry.configure(features=ALL)
        assert {"audit_note", "customer_id"} <= set(DeclOptionalNote.__table__.c.keys())
        assert "customer" in DeclOptionalNote.__bast__.relations
        registry.configure(features=frozenset({"database"}))
        assert set(DeclOptionalNote.__table__.c.keys()) == {"id", "title", "created_at", "updated_at"}
        assert set(DeclOptionalNote.input_model().model_fields) == {"title"}
        assert "customer" not in DeclOptionalNote.__bast__.relations
    finally:
        registry.unregister("DeclOptionalNote")


def test_field_requires_must_name_a_feature():
    with pytest.raises(ConfigurationError, match="requires"):

        class DeclBadRequires(Model):  # pyright: ignore[reportUnusedClass]
            title: str = field(requires="nope")


def test_relation_to_a_model_of_a_disabled_feature_names_the_feature():
    class DeclUserNote(Model):
        author: "User"  # type: ignore[name-defined]  # noqa: F821

    try:
        with pytest.raises(ConfigurationError, match="'auth'"):
            registry.configure(features=frozenset({"database"}))
    finally:
        registry.unregister("DeclUserNote")
