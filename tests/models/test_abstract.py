"""Abstract models (17tnw2bu3a8): `class Base(Model, abstract=True)` shares fields, relations and `Meta` defaults.

An abstract model has no table, no registry entry and no door; each concrete subclass is one independent
table with every inherited column. Subclassing a concrete model is refused, and a plain mixin that declares
fields is refused rather than silently dropped. The shapes are Mayventory's (gap G18 of 17tnw2btvc2): a
uid/soft-delete/test-flag base, a tenant base on top of it, audit stamps, and a one-time-code base shared by
two tables kept apart on purpose.
"""

import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any, ClassVar

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from bast import Check, HasMany, Index, Model, Trigger, field
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.base import is_abstract
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
GENERATED = {"id", "created_at", "updated_at"}


@pytest.fixture(autouse=True)
def snapshot() -> Iterator[None]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


def _shapes() -> dict[str, type[Model]]:
    """Mayventory's bases, composed as port step 1 composes them."""

    class AbStaff(Model):
        name: str = field(max_length=50)

        class Meta:
            global_model = True

    class AbSoftDeleteBase(Model, abstract=True):
        uid: uuid.UUID = field(unique=True, default=uuid.uuid4, read_only=True)
        is_deleted: bool = False
        is_test: bool = False

    class AbTenantBase(AbSoftDeleteBase, abstract=True):
        organization_id: int  # typing only: the generated tenant column

    class AbAuditStamps(Model, abstract=True):
        created_by: AbStaff | None
        updated_by: AbStaff | None

    class AbProduct(AbTenantBase, AbAuditStamps):
        name: str = field(max_length=100)

    class AbCountry(AbSoftDeleteBase):
        code: str = field(max_length=2)

        class Meta:
            global_model = True

    class AbOneTimeCode(Model, abstract=True):
        nonce: str = field(max_length=64)
        expires_at: datetime
        attempts: int = 0
        send_failed_at: datetime | None = None
        queue_failed_at: datetime | None = None

    class AbEmailCode(AbOneTimeCode):
        email: str = field(max_length=254)

    class AbResetCode(AbOneTimeCode):
        pass

    return {
        "staff": AbStaff,
        "soft_delete": AbSoftDeleteBase,
        "tenant": AbTenantBase,
        "stamps": AbAuditStamps,
        "product": AbProduct,
        "country": AbCountry,
        "one_time_code": AbOneTimeCode,
        "email_code": AbEmailCode,
        "reset_code": AbResetCode,
    }


# --- composing ---------------------------------------------------------------------------------


def test_a_concrete_model_has_every_inherited_column() -> None:
    shapes = _shapes()
    registry.configure(features=ALL)
    product = shapes["product"].__table__
    assert set(product.c.keys()) == GENERATED | {
        "organization_id", "uid", "is_deleted", "is_test", "created_by_id", "updated_by_id", "name"
    }
    assert product.c.organization_id.nullable is False
    fks = {fk.parent.name: fk.column.table.name for fk in product.foreign_keys}
    assert fks == {"organization_id": "organizations", "created_by_id": "ab_staffs", "updated_by_id": "ab_staffs"}


def test_inherited_fields_come_first_in_declaration_order() -> None:
    """Inherited fields first, in dataclass order: along the reversed MRO, so of `Product(TenantBase,
    AuditStamps)` the stamps (the last base) come before the tenant base's fields."""
    shapes = _shapes()
    assert list(shapes["product"].__bast__.declared_fields) == [
        "created_by_id", "updated_by_id", "uid", "is_deleted", "is_test", "name"
    ]


def test_a_global_child_of_an_abstract_base_has_no_organization() -> None:
    shapes = _shapes()
    registry.configure(features=ALL)
    country = shapes["country"].__table__
    assert set(country.c.keys()) == GENERATED | {"uid", "is_deleted", "is_test", "code"}


def test_inherited_defaults_and_options_apply() -> None:
    shapes = _shapes()
    registry.configure(features=ALL)
    product = shapes["product"]
    record = product(name="Widget")
    assert record.is_deleted is False and record.is_test is False
    assert isinstance(record.uid, uuid.UUID)
    uid = product.__bast__.fields["uid"]
    assert uid.unique and uid.read_only
    assert "uid" not in product.input_model().model_fields


def test_inherited_relations_are_the_childs_own() -> None:
    shapes = _shapes()
    registry.configure(features=ALL)
    relations = shapes["product"].__bast__.relations
    assert {name: r.column for name, r in relations.items()} == {
        "created_by": "created_by_id", "updated_by": "updated_by_id"
    }
    assert relations["created_by"].target is shapes["staff"]


def test_two_siblings_get_two_independent_tables() -> None:
    shapes = _shapes()
    registry.configure(features=ALL)
    email, reset = shapes["email_code"].__table__, shapes["reset_code"].__table__
    assert email is not reset
    assert (email.name, reset.name) == ("ab_email_codes", "ab_reset_codes")
    shared = GENERATED | {"organization_id", "nonce", "expires_at", "attempts", "send_failed_at", "queue_failed_at"}
    assert set(email.c.keys()) == shared | {"email"}
    assert set(reset.c.keys()) == shared
    assert email.c.nonce is not reset.c.nonce


def test_autogenerate_creates_every_inherited_column() -> None:
    shapes = _shapes()
    registry.configure(features=ALL)
    ours = {model.__bast__.table_name for model in shapes.values() if not is_abstract(model)}

    def include(obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any) -> bool:
        table = obj if type_ == "table" else getattr(obj, "table", None)
        return table is None or getattr(table, "name", None) in ours

    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        diffs = compare_metadata(MigrationContext.configure(conn, opts={"include_object": include}), registry.metadata)
    created = {diff[1].name: set(diff[1].c.keys()) for diff in diffs if diff[0] == "add_table"}
    assert set(created) == ours
    assert created["ab_products"] == set(shapes["product"].__table__.c.keys())
    assert {"uid", "is_deleted", "is_test", "created_by_id", "updated_by_id"} <= created["ab_products"]
    assert {"nonce", "send_failed_at"} <= created["ab_email_codes"] & created["ab_reset_codes"]


# --- an abstract model has no table, no registry entry and no door --------------------------------


def test_an_abstract_model_is_not_registered_and_has_no_table() -> None:
    shapes = _shapes()
    registry.configure(features=ALL)
    for key in ("soft_delete", "tenant", "stamps", "one_time_code"):
        abstract = shapes[key]
        assert abstract.__name__ not in registry.models
        assert "__table__" not in vars(abstract)
    assert not {"ab_soft_delete_bases", "ab_tenant_bases", "ab_audit_stamps", "ab_one_time_codes"} & set(
        registry.metadata.tables
    )


def test_a_registry_snapshot_restore_leaves_abstract_bases_out() -> None:
    """Restoring the registry neither brings an abstract base in nor leaves a child with its base's sentinel."""
    from bast.models.base import ModelInfo

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        shapes = _shapes()
        registry.configure(features=ALL)
    assert not {"AbSoftDeleteBase", "AbTenantBase", "AbAuditStamps", "AbProduct"} & set(registry.models)
    assert isinstance(vars(shapes["product"])["__bast__"], ModelInfo)
    assert shapes["product"].__bast__.table_name == "ab_products"


def test_an_abstract_models_sentinel_answers_dunder_probes_as_absent() -> None:
    """hasattr, getattr with a default, copy and pickle probe dunders: they see an absent attribute, not an error."""
    import copy

    info = _shapes()["soft_delete"].__bast__
    assert hasattr(info, "__deepcopy__") is False
    assert getattr(info, "__getstate_probe__", None) is None
    copy.deepcopy(info)
    with pytest.raises(ConfigurationError, match="AbSoftDeleteBase is an abstract model"):
        info.fields  # noqa: B018


def test_a_global_abstract_base_cannot_declare_organization_id() -> None:
    with pytest.raises(
        ConfigurationError, match=r"^AbGlobalOrgBase\.organization_id: only a tenant model has organization_id$"
    ):

        class AbGlobalOrgBase(Model, abstract=True):
            organization_id: int

            class Meta:
                global_model = True


def test_an_abstract_model_cannot_be_queried_or_built() -> None:
    shapes = _shapes()
    registry.configure(features=ALL)
    base = shapes["soft_delete"]
    with pytest.raises(ConfigurationError, match="AbSoftDeleteBase is an abstract model"):
        base.query()
    with pytest.raises(ConfigurationError, match="AbSoftDeleteBase is an abstract model"):
        base()
    with pytest.raises(ConfigurationError, match="AbSoftDeleteBase is an abstract model"):
        base.output_model()


def test_an_abstract_model_is_on_no_door() -> None:
    """The doors serve the generated CRUD actions; an exposed abstract base gets none, its child does."""
    from bast import actions
    from bast.app import _configure_models  # pyright: ignore[reportPrivateUsage]

    class AbExposedBase(Model, abstract=True):
        label: str = field(max_length=20)

        class Meta:
            expose = ["list", "get"]

    class AbExposed(AbExposedBase):
        pass

    with actions._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        _configure_models(ALL)
        names = set(actions.registry)
    assert {"list_ab_exposeds", "get_ab_exposed"} <= names
    assert not {name for name in names if "exposed_base" in name}
    assert AbExposed.__bast__.expose == ("list", "get")


# --- what is refused ------------------------------------------------------------------------------


def test_subclassing_a_concrete_model_stays_refused() -> None:
    class AbConcrete(Model):
        name: str = field(max_length=10)

    with pytest.raises(ConfigurationError, match="subclassing another model is not supported"):

        class AbChild(AbConcrete):
            pass

    with pytest.raises(ConfigurationError, match="subclassing another model is not supported"):

        class AbAbstractChild(AbConcrete, abstract=True):
            pass

    assert "AbChild" not in registry.models


def test_a_mixin_with_fields_is_refused_not_dropped() -> None:
    class Stamps:
        created_note: str
        _private: int
        tag: ClassVar[str] = "x"

        def helper(self) -> str:
            return "kept"

    with pytest.raises(ConfigurationError, match=r"mixin Stamps declares field\(s\) created_note") as excinfo:

        class AbMixed(Model, Stamps):
            name: str = field(max_length=10)

    assert "class Stamps(Model, abstract=True)" in str(excinfo.value)
    assert "AbMixed" not in registry.models


def test_a_mixin_with_a_meta_is_refused_not_ignored() -> None:
    class Opts:
        class Meta:
            expose = ["list"]

    with pytest.raises(ConfigurationError, match=r"mixin Opts declares a Meta, which would not be read") as excinfo:

        class AbMetaMixed(Model, Opts):
            name: str = field(max_length=10)

    assert "class Opts(Model, abstract=True)" in str(excinfo.value)
    assert "AbMetaMixed" not in registry.models


def test_a_mixin_without_fields_is_allowed() -> None:
    class Helpers:
        _cache: int
        tag: ClassVar[str] = "x"

        def shout(self) -> str:
            return "hi"

    class AbHelped(Model, Helpers):
        name: str = field(max_length=10)

    assert list(AbHelped.__bast__.declared_fields) == ["name"]
    assert AbHelped.tag == "x"


def test_an_inherited_reserved_name_is_refused_naming_the_base() -> None:
    with pytest.raises(ConfigurationError, match="'id' is reserved by Bast"):

        class AbReservedBase(Model, abstract=True):
            id: str = field(max_length=10)


def test_a_field_redeclared_differently_is_refused() -> None:
    class AbSharedBase(Model, abstract=True):
        code: str = field(max_length=10)

    with pytest.raises(ConfigurationError, match=r"AbOverride\.code.*declared differently.*AbSharedBase"):

        class AbOverride(AbSharedBase):
            code: str = field(max_length=20)

    assert "AbOverride" not in registry.models


def test_two_bases_declaring_one_field_differently_are_refused() -> None:
    class AbLeft(Model, abstract=True):
        note: str = field(max_length=10)

    class AbRight(Model, abstract=True):
        note: int = 0

    with pytest.raises(ConfigurationError, match=r"AbBoth\.note: declared differently by AbRight and AbLeft"):

        class AbBoth(AbLeft, AbRight):
            pass


def test_a_field_reached_twice_through_one_base_is_one_field() -> None:
    class AbRoot(Model, abstract=True):
        note: str = field(max_length=10)

    class AbLeftOf(AbRoot, abstract=True):
        pass

    class AbRightOf(AbRoot, abstract=True):
        pass

    class AbDiamond(AbLeftOf, AbRightOf):
        pass

    assert list(AbDiamond.__bast__.declared_fields) == ["note"]


def test_a_relation_to_an_abstract_model_is_refused() -> None:
    class AbTarget(Model, abstract=True):
        note: str = field(max_length=10)

    message = (
        r"^{}: AbTarget is an abstract model, which has no table; point the relation at a concrete model"
    )
    with pytest.raises(ConfigurationError, match=message.format(r"AbPointer\.target")):

        class AbPointer(Model):
            target: AbTarget

    with pytest.raises(ConfigurationError, match=message.format(r"AbManyPointer\.targets")):

        class AbManyPointer(Model):
            targets: HasMany[AbTarget]

    assert not {"AbPointer", "AbManyPointer"} & set(registry.models)


class AbTree(Model, abstract=True):
    parent: "AbTree | None"


def test_a_child_of_a_base_whose_relation_names_the_base_is_refused() -> None:
    with pytest.raises(
        ConfigurationError,
        match=r"^AbLeaf\.parent \(inherited from AbTree\): AbTree is an abstract model, which has no table; "
        r"point the relation at a concrete model",
    ):

        class AbLeaf(AbTree):
            name: str = field(max_length=10)

    assert "AbLeaf" not in registry.models


def test_an_abstract_base_is_validated_when_declared() -> None:
    with pytest.raises(ConfigurationError, match=r"AbBadBase\.x"):

        class AbBadBase(Model, abstract=True):
            x: set[int]


# --- Meta -----------------------------------------------------------------------------------------


def test_meta_defaults_are_inherited_option_by_option() -> None:
    class AbMetaBase(Model, abstract=True):
        label: str = field(max_length=20)

        class Meta:
            expose = ["list", "get"]
            global_model = True

    class AbMetaChild(AbMetaBase):
        class Meta:
            expose = ["list"]

    class AbMetaPlain(AbMetaBase):
        pass

    assert AbMetaChild.__bast__.expose == ("list",)
    assert AbMetaChild.__bast__.global_model is True
    assert AbMetaPlain.__bast__.expose == ("list", "get")
    assert AbMetaPlain.__bast__.table_name == "ab_meta_plains"


@pytest.mark.parametrize("option", ["table", "plural"])
def test_an_abstract_meta_cannot_name_a_table(option: str) -> None:
    meta = type("Meta", (), {option: "things"})
    with pytest.raises(ConfigurationError, match=rf"AbNamedBase\.Meta\.{option}.*per model"):
        type("AbNamedBase", (Model,), {"__module__": __name__, "Meta": meta}, abstract=True)


def test_an_unknown_option_on_an_abstract_meta_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="globel"):

        class AbTypoBase(Model, abstract=True):
            class Meta:
                globel = True


# --- public ids (#174) ----------------------------------------------------------------------------


def test_an_inherited_meta_public_id_names_the_inherited_uid() -> None:
    class AbPublicBase(Model, abstract=True):
        uid: uuid.UUID = field(unique=True, default=uuid.uuid4, read_only=True)

        class Meta:
            public_id = "uid"

    class AbPublicChild(AbPublicBase):
        name: str = field(max_length=10)

    registry.configure(features=ALL)
    assert AbPublicChild.__bast__.public_id == "uid"


def test_the_apps_public_ids_use_an_inherited_uid_rather_than_generating_one() -> None:
    shapes = _shapes()
    registry.configure(features=ALL, public_ids="uid")
    product = shapes["product"].__bast__
    assert product.public_id == "uid"
    assert product.fields["uid"] is product.declared_fields["uid"]


# --- inherited annotations, features and generated columns ---------------------------------------


def test_inherited_string_annotation_resolves_in_the_bases_module() -> None:
    """`Moment` exists only in the base's module: evaluated in this module it would be taken for a model
    name and turn `reviewed_at` into a relation."""
    from tests.support.abstract_bases import AbModuleAuditBase

    assert "Moment" not in globals()

    class AbModuleStaff(Model):
        name: str = field(max_length=50)

        class Meta:
            global_model = True

    class AbModuleNote(AbModuleAuditBase):
        body: str = field(max_length=100)

    registry.configure(features=ALL)
    info = AbModuleNote.__bast__
    assert info.fields["reviewed_at"].python_type is datetime and info.fields["reviewed_at"].nullable
    assert set(info.relations) == {"created_by"}
    assert info.relations["created_by"].target is AbModuleStaff
    assert {fk.parent.name for fk in AbModuleNote.__table__.foreign_keys} == {"organization_id", "created_by_id"}


def test_an_inherited_requires_field_drops_with_its_feature() -> None:
    class AbAuditedBase(Model, abstract=True):
        audit_note: str | None = field(requires="audit", default=None, max_length=50)

    class AbAuditedOne(AbAuditedBase):
        name: str = field(max_length=10)

    class AbAuditedTwo(AbAuditedBase):
        pass

    registry.configure(features=frozenset({"database"}))
    for model in (AbAuditedOne, AbAuditedTwo):
        assert "audit_note" not in model.__bast__.fields
        assert "audit_note" not in model.__table__.c
        assert "audit_note" not in model.input_model().model_fields
    registry.configure(features=ALL)
    for model in (AbAuditedOne, AbAuditedTwo):
        assert "audit_note" in model.__table__.c


def test_an_inherited_relations_id_column_may_be_annotated_on_the_child() -> None:
    class AbOwner(Model):
        name: str = field(max_length=10)

    class AbOwnedBase(Model, abstract=True):
        owner: AbOwner | None = field(requires="audit")

    class AbOwned(AbOwnedBase):
        owner_id: int | None  # typing only, for the inherited `owner`

    relation = AbOwned.__bast__.declared_relations["owner"]
    assert relation.keeps_column  # annotated: the column stays when `audit` is off
    assert list(AbOwned.__bast__.declared_fields) == ["owner_id"]
    registry.configure(features=frozenset({"database"}))
    assert "owner_id" in AbOwned.__table__.c and "owner" not in AbOwned.__bast__.relations

    with pytest.raises(ConfigurationError, match=r"AbMistyped\.owner_id: a generated id column must be annotated `int \| None`"):

        class AbMistyped(AbOwnedBase):
            owner_id: int

    assert "AbMistyped" not in registry.models


def test_a_global_child_of_the_tenant_base_is_refused() -> None:
    shapes = _shapes()
    with pytest.raises(
        ConfigurationError,
        match=r"^AbGlobalChild\.organization_id \(inherited from AbTenantBase\): only a tenant model has organization_id",
    ):

        class AbGlobalChild(shapes["tenant"]):
            class Meta:
                global_model = True

    assert "AbGlobalChild" not in registry.models


def test_an_inherited_error_names_the_owner() -> None:
    class AbStrictBase(Model, abstract=True):
        code: str = field(max_length=767, unique=True)  # fits a global key, not a tenant one

        class Meta:
            global_model = True

    with pytest.raises(ConfigurationError, match=r"^AbTenantStrict\.code \(inherited from AbStrictBase\)"):

        class AbTenantStrict(AbStrictBase):
            class Meta:
                global_model = False


def test_global_model_is_inherited_through_multiple_bases_unless_restated() -> None:
    class AbTenantPart(Model, abstract=True):
        label: str = field(max_length=20)

    class AbGlobalPart(Model, abstract=True):
        code: str = field(max_length=20)

        class Meta:
            global_model = True

    class AbBecomesGlobal(AbTenantPart, AbGlobalPart):
        pass

    class AbStaysTenant(AbTenantPart, AbGlobalPart):
        class Meta:
            global_model = False

    registry.configure(features=ALL)
    assert AbBecomesGlobal.__bast__.global_model is True
    assert "organization_id" not in AbBecomesGlobal.__table__.c
    assert AbStaysTenant.__bast__.global_model is False
    assert "organization_id" in AbStaysTenant.__table__.c


def test_a_bare_and_a_subscripted_classvar_are_not_fields_on_a_base_and_a_model() -> None:
    class AbVarBase(Model, abstract=True):
        label: str = field(max_length=20)
        bare: ClassVar = 1
        sub: ClassVar[int] = 2

    class AbVarChild(AbVarBase):
        pass

    class AbVarConcrete(Model):
        name: str = field(max_length=10)
        bare: ClassVar = 3

    assert list(AbVarChild.__bast__.declared_fields) == ["label"]
    assert AbVarChild.bare == 1
    assert AbVarChild.sub == 2
    assert list(AbVarConcrete.__bast__.declared_fields) == ["name"]


# --- table-level schema (17tnw2bu3a6) -------------------------------------------------------------


def test_a_check_and_index_on_an_abstract_base_reach_each_child() -> None:
    class AbRatedBase(Model, abstract=True):
        rate: int = 0

        class Meta:
            checks = [Check("rate >= 0", name="rate_positive")]
            indexes = [Index("rate")]

    class AbRatedOne(AbRatedBase):
        label: str = field(max_length=10)

        class Meta:
            checks = [Check("rate <= 100", name="rate_max")]
            indexes = [Index("label")]

    class AbRatedTwo(AbRatedBase):
        pass

    assert [check.name for check in AbRatedOne.__bast__.table_schema.checks] == ["rate_positive", "rate_max"]
    registry.configure(features=ALL)

    def checks(table: sa.Table) -> set[str]:
        return {str(c.name) for c in table.constraints if isinstance(c, sa.CheckConstraint)}

    one, two = AbRatedOne.__table__, AbRatedTwo.__table__
    assert checks(one) == {"ck_ab_rated_ones_rate_positive", "ck_ab_rated_ones_rate_max"}
    assert checks(two) == {"ck_ab_rated_twos_rate_positive"}
    assert {"ix_ab_rated_ones_organization_id_rate", "ix_ab_rated_ones_organization_id_label"} <= {
        str(index.name) for index in one.indexes
    }
    assert "ix_ab_rated_twos_organization_id_rate" in {str(index.name) for index in two.indexes}


def test_a_child_check_named_as_its_bases_is_refused() -> None:
    class AbCheckedBase(Model, abstract=True):
        rate: int = 0

        class Meta:
            checks = [Check("rate >= 0", name="rate_ok")]

    with pytest.raises(ConfigurationError, match=r"AbCheckedTwice\.Meta\.checks: two checks named rate_ok"):

        class AbCheckedTwice(AbCheckedBase):
            class Meta:
                checks = [Check("rate < 10", name="rate_ok")]

    assert "AbCheckedTwice" not in registry.models


def test_an_abstract_bases_index_is_checked_against_its_fields() -> None:
    with pytest.raises(ConfigurationError, match=r"AbBadIndexBase\.Meta\.indexes: unknown field 'nope'"):

        class AbBadIndexBase(Model, abstract=True):
            rate: int = 0

            class Meta:
                indexes = [Index("nope")]


def test_an_abstract_meta_cannot_name_an_index() -> None:
    with pytest.raises(
        ConfigurationError,
        match=r"AbNamedIndexBase\.Meta\.indexes: an index on an abstract model cannot set name; its name is made per table",
    ):

        class AbNamedIndexBase(Model, abstract=True):
            rate: int = 0

            class Meta:
                indexes = [Index("rate", name="ix_rate")]


@pytest.mark.parametrize(
    "option, value",
    [
        ("triggers", [Trigger("ab_append_only", create="SELECT 1", drop="SELECT 1")]),
        ("external", ["ix_by_hand"]),
    ],
)
def test_an_abstract_meta_cannot_set_triggers_or_external(option: str, value: Any) -> None:
    meta = type("Meta", (), {option: value})
    with pytest.raises(
        ConfigurationError,
        match=rf"^AbOneTableBase\.Meta\.{option}: names objects on one table; set it on each concrete model",
    ):
        type("AbOneTableBase", (Model,), {"__module__": __name__, "Meta": meta}, abstract=True)
