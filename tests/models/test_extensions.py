"""Model extensions (17tnw2bu3a4), the registry layer: `registry.configure(extensions=...)`.

An app attaches abstract models to a built-in model (User, Organization, Membership). Their fields and
relations become columns of the built-in model's own table, after its own, and their `Meta.indexes` and
`Meta.checks` are named for that table. These tests are pure: `registry.configure` only, no database. The
autouse `configured_models` fixture configures the registry afresh before every test, so a test that
configured extensions leaves the next one plain tables.
"""

import abc
import enum
import functools
import sys
import types
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol, cast

import pytest
import sqlalchemy as sa

import bast.auth
import bast.organizations
from bast import AppendOnly, Check, Index, Model, field
from bast.auth import CreatedBy
from bast.auth.models import ApiKey, User
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.base import is_abstract
from bast.organizations.models import Invitation, Membership, Organization
from tests.conftest import ALL_FEATURES

if TYPE_CHECKING:
    from bast.models.extensions import Extensions

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)


class AccountFields(Model, abstract=True):
    is_test: bool = False
    nickname: str | None = field(default=None, max_length=40)
    secret_note: str | None = field(default=None, hidden=True)


class Second(Model, abstract=True):
    timezone: str = field(default="UTC", max_length=40)
    score: int | None = None


class OrgFields(Model, abstract=True):
    onboarding_step: int = 0
    created_by: User | None = field(on_delete="set_null")

    class Meta:
        checks = [Check("onboarding_step >= 0", name="onboarding_step_positive")]


class MemberFields(Model, abstract=True):
    all_locations: bool = True


class Kind(enum.StrEnum):
    A = "a"
    B = "b"


class Defaults(Model, abstract=True):
    label: str = field(default="x", max_length=8)
    choice: Literal["a", "b"] = "a"
    kind: str = field(default=Kind.B, max_length=8)
    token: uuid.UUID = field(default=uuid.uuid4)
    rate: Decimal = Decimal("1.50")
    note: str | None = None
    flag: bool | None = True


class NicknameIndex(Model, abstract=True):
    handle: str | None = field(default=None, max_length=40)

    class Meta:
        indexes = [Index("handle")]


@pytest.fixture(autouse=True)
def snapshot() -> Iterator[None]:
    """App models declared in a test are forgotten after it, and the registry starts over."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


def _region() -> type[Model]:
    class XtRegion(Model):
        name: str = field(max_length=40)

        class Meta:
            global_model = True

    return XtRegion


def _warehouse() -> type[Model]:
    class XtWarehouse(Model):  # a tenant model
        name: str = field(max_length=40)

    return XtWarehouse


def _table(name: str) -> sa.Table:
    return registry.metadata.tables[name]


def _server_default(table: str, column: str) -> str | None:
    default = _table(table).c[column].server_default
    return None if default is None else str(cast(Any, default).arg)


def test_columns_join_the_builtin_table() -> None:
    registry.configure(features=ALL, extensions={User: (AccountFields,)})

    columns = [column.name for column in _table("users").columns]
    at = columns.index("email_verified")
    assert columns[at + 1 : at + 4] == ["is_test", "nickname", "secret_note"]
    assert "is_test" in User.__bast__.fields
    assert "is_test" not in User.__bast__.declared_fields
    assert registry.configured_extensions() == {User: (AccountFields,)}


def test_several_extensions_in_order() -> None:
    registry.configure(features=ALL, extensions={User: (AccountFields, Second)})

    columns = [column.name for column in _table("users").columns]
    at = columns.index("email_verified")
    assert columns[at + 1 : at + 6] == ["is_test", "nickname", "secret_note", "timezone", "score"]


def test_server_defaults() -> None:
    registry.configure(
        features=ALL,
        extensions={User: (AccountFields, Defaults), Organization: (OrgFields,), Membership: (MemberFields,)},
    )

    assert _server_default("users", "is_test") == "0"
    assert _server_default("memberships", "all_locations") == "1"
    assert _server_default("organizations", "onboarding_step") == "0"
    assert _server_default("users", "label") == "x"
    assert _server_default("users", "choice") == "a"
    assert _server_default("users", "kind") == "b"
    assert _server_default("users", "token") is None
    assert _server_default("users", "rate") is None
    assert _server_default("users", "note") is None
    assert _server_default("users", "flag") is None
    assert _server_default("users", "nickname") is None
    assert _server_default("memberships", "status") == "active"  # the built-in default stays


class Unbounded(Model, abstract=True):
    plan: str = "free"
    bounded_plan: str = field(default="free", max_length=20)
    unbounded_kind: str = Kind.A
    bounded_choice: Literal["basic", "pro"] = "basic"


def test_no_server_default_on_unbounded_text() -> None:
    """MySQL and MariaDB refuse a literal DEFAULT on a TEXT column (error 1101): a `str` with no max_length is
    TEXT, so it keeps only its Python default. A Literal is a bounded string (its longest value), so it keeps one."""
    registry.configure(features=ALL, extensions={User: (Unbounded,)})

    assert _server_default("users", "plan") is None
    assert _server_default("users", "bounded_plan") == "free"
    assert _server_default("users", "unbounded_kind") is None
    assert _server_default("users", "bounded_choice") == "basic"
    assert isinstance(_table("users").c["plan"].type, sa.Text)
    assert isinstance(_table("users").c["bounded_choice"].type, sa.String)
    assert not isinstance(_table("users").c["bounded_choice"].type, sa.Text)


def test_a_target_that_is_not_enabled_is_skipped() -> None:
    registry.configure(features=frozenset({"database", "auth"}), extensions={Organization: (OrgFields,)})

    assert "organizations" not in registry.metadata.tables
    assert "users" in registry.metadata.tables
    assert "onboarding_step" not in Organization.__bast__.fields


def test_a_refused_configure_does_not_leave_its_extensions_configured() -> None:
    registry.configure(features=ALL, extensions={User: (AccountFields,)})
    refused: "Extensions" = {User: (AccountFields,), Membership: _clash_relation()[Membership]}
    with pytest.raises(ConfigurationError):
        registry.configure(features=ALL, extensions=refused)
    assert registry.configured_extensions() == {}

    xt_warehouse = _warehouse()

    class TenantLink(Model, abstract=True):
        warehouse: xt_warehouse | None  # pyright: ignore[reportInvalidTypeForm]

    with pytest.raises(ConfigurationError, match="belongs to one organization"):  # refused after relations resolve
        registry.configure(features=ALL, extensions={Membership: (TenantLink,)})
    assert registry.configured_extensions() == {}


def test_check_and_index_named_for_target() -> None:
    registry.configure(features=ALL, extensions={User: (NicknameIndex,), Organization: (OrgFields,)})

    checks = {constraint.name for constraint in _table("organizations").constraints if isinstance(constraint, sa.CheckConstraint)}
    assert "ck_organizations_onboarding_step_positive" in checks
    assert "ix_users_handle" in {index.name for index in _table("users").indexes}


def test_belongs_to_another_builtin_and_global_model() -> None:
    xt_region = _region()

    class MemberRegion(Model, abstract=True):
        region: xt_region | None  # pyright: ignore[reportInvalidTypeForm]

    registry.configure(features=ALL, extensions={Organization: (OrgFields,), Membership: (MemberRegion,)})

    (created_by,) = _table("organizations").c["created_by_id"].foreign_keys
    assert created_by.target_fullname == "users.id"
    assert created_by.ondelete == "SET NULL"
    assert _table("organizations").c["created_by_id"].nullable
    (region_fk,) = _table("memberships").c["region_id"].foreign_keys
    assert region_fk.target_fullname == "xt_regions.id"
    assert "region" in Membership.__bast__.relations


def test_without_extensions_the_table_is_plain() -> None:
    registry.configure(features=ALL, extensions={User: (AccountFields,)})
    assert "is_test" in _table("users").c

    registry.configure(features=ALL)
    assert "is_test" not in _table("users").c
    assert "is_test" not in User.__bast__.fields
    assert not hasattr(User, "is_test")
    assert registry.configured_extensions() == {}

    registry.configure(features=ALL, extensions={User: (AccountFields,)})
    assert "is_test" in _table("users").c
    assert hasattr(User, "is_test")


def _abstract(name: str, namespace: dict[str, Any]) -> type[Model]:
    """An abstract model declared at run time, so a declaration error is raised inside the test."""
    return types.new_class(name, (Model,), {"abstract": True}, lambda body: body.update(namespace))


def _clash_email() -> "Extensions":
    class ClashEmail(Model, abstract=True):
        email: str | None = None

    return {User: (ClashEmail,)}


def _clash_relation() -> "Extensions":
    class ClashUser(Model, abstract=True):
        user: str | None = None

    return {Membership: (ClashUser,)}


def _clash_column() -> "Extensions":
    class ClashUserId(Model, abstract=True):
        user_id: int | None = None

    return {Membership: (ClashUserId,)}


def _clash_between() -> "Extensions":
    class AlsoTest(Model, abstract=True):
        is_test: bool = False

    return {User: (AccountFields, AlsoTest)}


def _reserved(name: str) -> Callable[[], "Extensions"]:
    def build() -> "Extensions":
        extension = _abstract(f"Reserved_{name}", {"__annotations__": {name: int}})
        return {User: (extension,)}

    return build


def _no_default() -> "Extensions":
    class PhoneFields(Model, abstract=True):
        phone: str

    return {User: (PhoneFields,)}


def _invitation_no_default() -> "Extensions":
    class CodeFields(Model, abstract=True):
        code: str = field(max_length=12)

    return {Invitation: (CodeFields,)}


def _required_belongs_to() -> "Extensions":
    xt_region = _region()

    class OwnerFields(Model, abstract=True):
        owner: xt_region  # pyright: ignore[reportInvalidTypeForm]

    return {Membership: (OwnerFields,)}


META_VALUES: dict[str, Any] = {
    "expose": ["list"],
    "global_model": True,
    "public_id": "nickname",
    "search": {"text": {"nickname": 1}},
    "table": "account_fields",
    "requires": ["auth"],
}


def _meta(option: str) -> Callable[[], "Extensions"]:
    def build() -> "Extensions":
        meta = type("Meta", (), {option: META_VALUES[option]})
        namespace: dict[str, Any] = {
            "__annotations__": {"nickname": str | None},
            "nickname": field(default=None, max_length=40),
            "Meta": meta,
        }
        extension = _abstract("MetaFields", namespace)
        return {User: (extension,)}

    return build


REFUSALS: list[tuple[str, Callable[[], "Extensions"], str]] = [
    ("clash-field", _clash_email, "User.email (from ClashEmail): User already has email; an extension adds new fields only"),
    ("clash-relation", _clash_relation, "Membership.user (from ClashUser): Membership already has user; an extension adds new fields only"),
    ("clash-column", _clash_column, "Membership.user_id (from ClashUserId): Membership already has user_id; an extension adds new fields only"),
    ("clash-between", _clash_between, "User.is_test (from AlsoTest): User already has is_test; an extension adds new fields only"),
    ("id", _reserved("id"), "'id' is reserved by Bast"),
    ("created_at", _reserved("created_at"), "'created_at' is reserved by Bast"),
    ("organization_id", _reserved("organization_id"), "User.organization_id (from Reserved_organization_id): only a tenant model has organization_id"),
    ("no-default", _no_default, "User.phone (from PhoneFields): an extension field must be nullable or have a default, because Bast creates User rows itself"),
    ("invitation-no-default", _invitation_no_default, "Invitation.code (from CodeFields): an extension field must be nullable or have a default, because Bast creates Invitation rows itself"),
    ("required-belongs-to", _required_belongs_to, "Membership.owner (from OwnerFields): an extension field must be nullable or have a default, because Bast creates Membership rows itself"),
    *[
        (f"meta-{option}", _meta(option), f"MetaFields.Meta.{option}: an extension can set only indexes and checks; User owns {option}")
        for option in ("expose", "global_model", "public_id", "search", "requires")
    ],
    # An abstract model cannot set a table name at all: it is refused where it is declared.
    ("meta-table", _meta("table"), "MetaFields.Meta.table: a table name is per model"),
]


@pytest.mark.parametrize(("case", "build", "message"), REFUSALS, ids=[case for case, _, _ in REFUSALS])
def test_refusals(case: str, build: Callable[[], "Extensions"], message: str) -> None:
    with pytest.raises(ConfigurationError) as raised:
        registry.configure(features=ALL, extensions=build())
    assert message in str(raised.value)


def test_refuses_a_tenant_target() -> None:
    xt_warehouse = _warehouse()

    class MemberFields(Model, abstract=True):
        warehouse: xt_warehouse | None  # pyright: ignore[reportInvalidTypeForm]

    with pytest.raises(ConfigurationError) as raised:
        registry.configure(features=ALL, extensions={Membership: (MemberFields,)})
    message = str(raised.value)
    assert "Membership.warehouse (from MemberFields)" in message
    assert "belongs to one organization" in message
    assert "Link them the other way" in message
    assert "a tenant model with membership: Membership and warehouse: XtWarehouse" in message


def test_two_checks_with_one_name_are_refused() -> None:
    class SameCheck(Model, abstract=True):
        other_step: int = 0

        class Meta:
            checks = [Check("other_step >= 0", name="onboarding_step_positive")]

    with pytest.raises(ConfigurationError, match="onboarding_step_positive"):
        registry.configure(features=ALL, extensions={Organization: (OrgFields, SameCheck)})


def test_a_failed_configure_leaves_nothing_half_built() -> None:
    with pytest.raises(ConfigurationError):
        registry.configure(features=ALL, extensions={User: (AccountFields,), Membership: _clash_relation()[Membership]})

    registry.configure(features=ALL)
    assert "is_test" not in _table("users").c
    assert "is_test" not in User.__bast__.fields
    assert registry.configured_extensions() == {}


def _links(target: type[Model], linked: type[Model]) -> "Extensions":
    """`target` extended with an optional belongs-to `linked: linked`."""
    namespace: dict[str, Any] = {"__annotations__": {"linked": linked | None}}
    return {target: (_abstract("LinkFields", namespace),)}


@pytest.mark.parametrize(
    ("target", "linked"),
    [(Membership, Membership), (Membership, ApiKey), (User, Invitation), (Invitation, Membership)],
    ids=["membership-membership", "membership-apikey", "user-invitation", "invitation-membership"],
)
def test_refuses_a_link_to_a_model_of_one_organization(target: type[Model], linked: type[Model]) -> None:
    with pytest.raises(ConfigurationError) as raised:
        registry.configure(features=ALL, extensions=_links(target, linked))
    message = str(raised.value)
    assert f"{target.__name__}.linked (from LinkFields): {linked.__name__} belongs to one organization" in message
    assert f"{target.__name__} is shared by all of them" in message


def test_refuses_that_link_before_the_app_has_organizations() -> None:
    """Else turning organizations on later would stop the app from starting."""
    with pytest.raises(ConfigurationError, match="ApiKey belongs to one organization"):
        registry.configure(features=frozenset({"database", "auth"}), extensions=_links(User, ApiKey))


def test_refuses_a_link_to_an_app_global_model_of_one_organization() -> None:
    class XtBranch(Model):
        name: str = field(max_length=40)
        organization: Organization | None

        class Meta:
            global_model = True

    with pytest.raises(ConfigurationError, match=r"User\.linked \(from LinkFields\): XtBranch belongs to one organization"):
        registry.configure(features=ALL, extensions=_links(User, XtBranch))


def _cascade(target: type[Model]) -> "Extensions":
    xt_region = _region()
    namespace: dict[str, Any] = {
        "__annotations__": {"region": xt_region | None},
        "region": field(on_delete="cascade"),
    }
    return {target: (_abstract("CascadeFields", namespace),)}


@pytest.mark.parametrize("target", [User, Organization, Membership], ids=lambda target: target.__name__)
def test_refuses_on_delete_cascade(target: type[Model]) -> None:
    with pytest.raises(ConfigurationError) as raised:
        registry.configure(features=ALL, extensions=_cascade(target))
    message = str(raised.value)
    assert f"{target.__name__}.region (from CascadeFields): on_delete='cascade' is refused" in message
    assert f"deleting one XtRegion would delete {target.__name__} rows, which every organization shares" in message
    assert "use on_delete='set_null' or on_delete='restrict'" in message


@pytest.mark.parametrize("on_delete", ["set_null", "restrict"])
def test_set_null_and_restrict_are_allowed(on_delete: str) -> None:
    xt_region = _region()
    namespace: dict[str, Any] = {"__annotations__": {"region": xt_region | None}, "region": field(on_delete=on_delete)}  # pyright: ignore[reportArgumentType]
    registry.configure(features=ALL, extensions={Membership: (_abstract("KeepFields", namespace),)})
    (foreign_key,) = _table("memberships").c["region_id"].foreign_keys
    assert foreign_key.ondelete == on_delete.replace("_", " ").upper()


def test_refuses_a_check_on_a_column_of_the_target() -> None:
    class OnlyActive(Model, abstract=True):
        all_locations: bool = True

        class Meta:
            checks = [Check("status = 'active'", name="only_active")]

    with pytest.raises(ConfigurationError) as raised:
        registry.configure(features=ALL, extensions={Membership: (OnlyActive,)})
    message = str(raised.value)
    assert "OnlyActive.Meta.checks: the check only_active names status" in message
    assert "a column of Membership" in message


def test_a_check_on_its_own_column_and_a_quoted_name_is_accepted() -> None:
    class OwnCheck(Model, abstract=True):
        level: int = 0
        tier: str = field(default="status", max_length=12)

        class Meta:
            checks = [Check("level >= 0 AND tier <> 'status'", name="own_level")]

    registry.configure(features=ALL, extensions={Membership: (OwnCheck,)})
    checks = {constraint.name for constraint in _table("memberships").constraints if isinstance(constraint, sa.CheckConstraint)}
    assert "ck_memberships_own_level" in checks


def test_refuses_a_per_dialect_check_on_a_column_of_the_target() -> None:
    class RoleCheck(Model, abstract=True):
        level: int = 0

        class Meta:
            checks = [Check({"postgresql": "level >= 0", "sqlite": "length(ROLE) > 0"}, name="role_check")]

    with pytest.raises(ConfigurationError, match="the check role_check names role, a column of Membership"):
        registry.configure(features=ALL, extensions={Membership: (RoleCheck,)})


class Constants(Model, abstract=True):
    flag: bool = True
    count: int = 3
    ratio: float = 0.5
    label: str = "x"
    kind: str = field(default=Kind.B, max_length=8)
    rate: Decimal = Decimal("1.50")
    token: uuid.UUID = field(default=uuid.uuid4)


def test_constant_defaults() -> None:
    """What the organizations backfill can write into the rows it inserts, as a constant in its migration."""
    from bast.models.extensions import constant_default

    registry.configure(features=ALL, extensions={Organization: (Constants,)})
    found = {name: constant_default(spec) for name, spec in Organization.__bast__.extension_fields.items()}
    assert found == {
        "flag": (True, True),
        "count": (True, 3),
        "ratio": (True, 0.5),
        "label": (True, "x"),
        "kind": (True, "b"),
        "rate": (False, None),
        "token": (False, None),
    }
    ratio = Organization.__bast__.extension_fields["ratio"]
    # `inf` is no Python literal. No declared field has it (`ConfigurationError`): the guard, tested on its own.
    assert constant_default(replace(ratio, default=float("inf"))) == (False, None)


class PinFields(Model, abstract=True):
    pin: str | None = field(default=None, hidden=True)


def test_redaction_follows_the_configured_extensions() -> None:
    """An action's hidden names are cached per spec; a spec outlives `configure()` (two apps in one process), so
    the cache starts over with the registry: each app redacts its own extensions' hidden fields."""
    from bast import Action, Context
    from bast._redaction import hidden_field_names
    from bast.actions import spec_for

    class SeeUser(Action):
        """Look at a user."""

        policy = "users.see"

        async def handle(self, ctx: Context, user: User) -> None:
            return None

    spec = spec_for(SeeUser)
    registry.configure(features=ALL, extensions={User: (AccountFields,)})
    assert "secret_note" in hidden_field_names(spec)
    registry.configure(features=ALL, extensions={User: (PinFields,)})
    names = hidden_field_names(spec)
    assert "pin" in names
    assert "secret_note" not in names


def test_refuses_a_check_on_the_public_id_column() -> None:
    """With the app's `public_ids`, the target's public id column is Bast's too."""

    class PidCheck(Model, abstract=True):
        level: int = 0

        class Meta:
            checks = [Check("length(public_id) = 22", name="pid")]

    with pytest.raises(ConfigurationError, match="the check pid names public_id, a column of Membership that Bast writes"):
        registry.configure(features=ALL, public_ids="public_id", extensions={Membership: (PidCheck,)})


@pytest.mark.parametrize(
    "sql",
    ["lvl <> '\\'' AND status = 'active'", "lvl <> E'\\'' AND status = 'active'"],
    ids=["backslash", "postgres-e-string"],
)
def test_a_backslash_escaped_quote_does_not_hide_a_column(sql: str) -> None:
    """MySQL, MariaDB and a Postgres `E'...'` string read `\\'` as a quote inside the string: the scanner does
    too, so the string ends where the database ends it and `status` after it is seen."""
    namespace: dict[str, Any] = {
        "__annotations__": {"lvl": str},
        "lvl": field(default="a", max_length=4),
        "Meta": type("Meta", (), {"checks": [Check(sql, name="escaped")]}),
    }
    with pytest.raises(ConfigurationError, match="the check escaped names status, a column of Membership"):
        registry.configure(features=ALL, extensions={Membership: (_abstract("EscapedCheck", namespace),)})


class Evil(str):
    def __repr__(self) -> str:
        return "__import__('os').system('echo owned')"


class EvilFields(Model, abstract=True):
    label: str = field(default=Evil("x"), max_length=8)
    note: str = Evil("y")


def test_a_str_subclass_default_is_no_constant() -> None:
    """Only the built-in types themselves are written as constants: a subclass's `repr` or `str` could be anything."""
    from bast.models.extensions import constant_default, server_default

    registry.configure(features=ALL, extensions={Organization: (EvilFields,)})
    specs = Organization.__bast__.extension_fields
    assert [constant_default(specs[name]) for name in ("label", "note")] == [(False, None), (False, None)]
    assert server_default(specs["label"]) is None
    assert _server_default("organizations", "label") is None


def test_organization_column_reads_the_models_own_declaration() -> None:
    """The column tying a global model's rows to one organization (17tnw2bux86): `organization_id`, the column of
    a belongs-to `Organization` whatever its name, or None."""
    from bast.models.extensions import organization_column

    class XtBranch(Model):
        home: Organization

        class Meta:
            global_model = True

    registry.configure(features=ALL)
    assert organization_column(Invitation) == "organization_id"
    assert organization_column(Membership) == "organization_id"
    assert organization_column(XtBranch) == "home_id"
    assert organization_column(User) is None
    assert organization_column(Organization) is None


class Kept(AppendOnly, abstract=True):
    kept_note: str | None = None


class KeptThroughABase(Kept, abstract=True):
    other_note: str | None = None


@pytest.mark.parametrize("extension", [Kept, KeptThroughABase])
def test_an_append_only_extension_is_refused(extension: type[Model]) -> None:
    """Its fields would be added and its protection dropped without a word (17tnw2bwru7)."""
    with pytest.raises(ConfigurationError, match=f"^{extension.__name__}: an extension cannot be AppendOnly.*User"):
        registry.configure(features=ALL, extensions={User: (extension,)})


TARGETS: list[type[Model]] = [User, Invitation, Organization, Membership]


def _bast_mixins() -> list[type[Model]]:
    """Every abstract model Bast itself declares: found, not listed, so a new one is in these tests at once."""
    for package in (bast, bast.auth, bast.organizations):  # some exports load when first read
        for name in package.__all__:
            getattr(package, name)
    found: dict[str, type[Model]] = {}
    waiting = list(Model.__subclasses__())
    while waiting:
        model = waiting.pop()
        waiting.extend(model.__subclasses__())
        # A module that is loaded: the made-up one of a test below may outlive it.
        if is_abstract(model) and model.__module__.partition(".")[0] == "bast" and model.__module__ in sys.modules:
            found[model.__name__] = model
    return [found[name] for name in sorted(found)]


def _refusal(target: type[Model], extension: type[Model]) -> str:
    with pytest.raises(ConfigurationError) as raised:
        registry.configure(features=ALL, extensions={target: (extension,)})
    return str(raised.value)


def test_the_mixins_are_found() -> None:
    names = {mixin.__name__ for mixin in _bast_mixins()}
    assert names >= {"AppendOnly", "ChangeLogged", "CreatedBy", "SoftDelete", "UserStamps"}


@pytest.mark.parametrize("target", TARGETS)
def test_every_mixin_of_bast_is_refused(target: type[Model]) -> None:
    """The fields would be added and the behaviour dropped without a word (17tnw2bwvdj): on every built-in model, alone,
    through an app's own base, and beside another base."""
    for mixin in _bast_mixins():
        name = mixin.__name__
        direct = types.new_class("Direct", (mixin,), {"abstract": True})
        through = types.new_class("Through", (direct,), {"abstract": True})
        beside = types.new_class("Beside", (Second, mixin), {"abstract": True})
        for extension in (direct, through, beside, mixin):
            message = _refusal(target, extension)
            assert message.startswith(f"{extension.__name__}: an extension cannot be {name}: it adds fields to {target.__name__}")
            assert "inherit Model instead" in message


def test_every_mixin_of_bast_says_what_would_be_missing() -> None:
    """A new mixin is refused without joining any list; this fails until its error says what to do instead."""
    from bast.models.extensions import MIXIN_REFUSALS

    assert sorted(MIXIN_REFUSALS) == [mixin.__name__ for mixin in _bast_mixins()]


def test_a_mixin_nobody_described_is_refused_too() -> None:
    mixin = _abstract("Brandnew", {"__module__": "bast.models.brandnew"})
    extension = types.new_class("Direct", (mixin,), {"abstract": True})
    assert _refusal(User, extension) == (
        "Direct: an extension cannot be Brandnew: it adds fields to User and nothing else, so what Brandnew does would "
        "be missing; inherit Model instead"
    )


@pytest.mark.parametrize("target", TARGETS)
def test_the_field_the_stamps_error_suggests_works(target: type[Model]) -> None:
    class OwnStamp(Model, abstract=True):
        created_by: User | None = field(on_delete="set_null")

    message = _refusal(target, types.new_class("Stamped", (CreatedBy,), {"abstract": True}))
    assert 'created_by: User | None = field(on_delete="set_null")' in message
    registry.configure(features=ALL, extensions={target: (OwnStamp,)})
    assert "created_by_id" in target.__table__.c


@pytest.mark.parametrize(
    "name",
    ["_bast_soft_deleted", "_bast_restored", "_bast_server_defaults", "_bast_indexes", "_bast_unique_together", "__bast_stamps__"],
)
@pytest.mark.parametrize("where", ["own", "base", "plain"])
def test_a_name_of_basts_own_is_refused(name: str, where: str) -> None:
    value: Any = {} if name == "_bast_server_defaults" else ()
    if where == "plain":
        extension = types.new_class("Child", (type("Holder", (), {name: value}), Model), {"abstract": True})
    else:
        extension = _abstract("Holder", {name: value})
        if where == "base":
            extension = types.new_class("Child", (extension,), {"abstract": True})
    said = "Holder" if where == "own" else "Child"
    came = "" if where == "own" else " (from Holder)"
    assert _refusal(User, extension) == (
        f"{said}.{name}{came}: names that start with _bast_ or __bast_ belong to Bast, and an extension's never reach "
        "User; remove it"
    )


@pytest.mark.parametrize(
    ("name", "annotation"), [("nickname", None), ("_nickname", str | None), ("nickname", ClassVar[Any])]
)
@pytest.mark.parametrize("inherited", [False, True])
def test_a_field_that_is_no_column_is_refused(name: str, annotation: Any, inherited: bool) -> None:
    annotations = {} if annotation is None else {name: annotation}
    extension = _abstract("Forgot", {name: field(default=None), "__annotations__": annotations})
    said = f"Forgot.{name}"
    if inherited:
        extension = types.new_class("Child", (extension,), {"abstract": True})
        said = f"Child.{name} (from Forgot)"
    assert _refusal(User, extension) == (
        f"{said}: this field(...) would not become a column of User: give it a type annotation, such as "
        "`nickname: str | None = field(...)`, and a name with no leading underscore"
    )


def test_constants_and_nested_classes_are_allowed() -> None:
    """They are read where they are written, and are not on the built-in model."""

    class Plans(Model, abstract=True):
        MAX_SEATS: ClassVar[int] = 5
        LABEL = "plan"

        class Plan(enum.StrEnum):
            FREE = "free"

        plan: str = field(default=Plan.FREE, max_length=8)

    registry.configure(features=ALL, extensions={Organization: (Plans,)})
    assert (Plans.MAX_SEATS, Plans.LABEL, Plans.Plan.FREE) == (5, "plan", "free")
    assert cast(Plans, Organization(name="Acme", slug="acme")).plan == "free"
    assert not any(hasattr(Organization, name) for name in ("MAX_SEATS", "LABEL", "Plan"))


def test_a_default_function_written_in_the_extension_works() -> None:
    class Codes(Model, abstract=True):
        def _new_code() -> str:  # pyright: ignore[reportSelfClsParameterName, reportGeneralTypeIssues]
            return "c1"

        code: str = field(default=_new_code, max_length=8)

    registry.configure(features=ALL, extensions={User: (Codes,)})
    assert cast(Codes, User(email="ada@example.com")).code == "c1"


class Custom:
    """A descriptor of an app's own."""

    def __get__(self, record: object, owner: type | None = None) -> str:
        return "x"


class CustomSet:
    """A descriptor that only checks what is set."""

    def __set__(self, record: object, value: object) -> None:
        raise ValueError(value)


def _full_name(self: Any) -> str:
    return "Ada"


BEHAVIOUR: list[tuple[str, Any, str]] = [
    ("full_name", _full_name, "method"),
    ("full_name", property(_full_name), "property"),
    ("full_name", functools.cached_property(_full_name), "property"),
    ("full_name", classmethod(_full_name), "method"),
    ("full_name", staticmethod(_full_name), "method"),
    ("full_name", functools.partialmethod(_full_name), "method"),
    ("full_name", Custom(), "descriptor"),
    ("full_name", CustomSet(), "descriptor"),
    ("_private", _full_name, "method"),
    ("save", _full_name, "method"),
    ("delete", _full_name, "method"),
    ("query", classmethod(_full_name), "method"),
    ("__init__", _full_name, "method"),
    ("__str__", _full_name, "method"),
]


@pytest.mark.parametrize(("name", "value", "kind"), BEHAVIOUR, ids=[f"{n}-{type(v).__name__}" for n, v, _ in BEHAVIOUR])
@pytest.mark.parametrize("where", ["own", "base", "plain"])
def test_a_method_or_property_is_refused(name: str, value: Any, kind: str, where: str) -> None:
    """It never ran for the built-in model, and an override never replaced its own (17tnw2bwvdj)."""
    if where == "plain":
        extension = types.new_class("Child", (type("Holder", (), {name: value}), Model), {"abstract": True})
    else:
        extension = _abstract("Holder", {name: value})
        if where == "base":
            extension = types.new_class("Child", (extension,), {"abstract": True})
    said = f"Holder.{name}" if where == "own" else f"Child.{name} (from Holder)"
    assert _refusal(User, extension) == (
        f"{said}: an extension adds fields to User and nothing else, so this {kind} would never run for a User; "
        "write a function that takes the User instead"
    )


@pytest.mark.parametrize("target", TARGETS)
def test_a_method_is_refused_on_every_model(target: type[Model]) -> None:
    message = _refusal(target, _abstract("Named", {"full_name": _full_name}))
    assert message.endswith(f"write a function that takes the {target.__name__} instead")


def test_a_default_function_of_a_base_works() -> None:
    class CodeBase(Model, abstract=True):
        @staticmethod
        def _new_code() -> str:
            return "c1"

        code: str = field(default=_new_code, max_length=8)

    extension = types.new_class("Child", (CodeBase,), {"abstract": True})
    registry.configure(features=ALL, extensions={User: (extension,)})
    assert cast(CodeBase, User(email="ada@example.com")).code == "c1"


def test_a_plain_or_generic_base_with_no_behaviour_is_allowed() -> None:
    """What Python itself puts on a class is not the app's."""

    class Marker:
        """Holds nothing."""

    class Generic1[T](Marker, abc.ABC, Model, abstract=True):
        note: str | None = None

    registry.configure(features=ALL, extensions={User: (Generic1,)})
    assert "note" in User.__table__.c


@pytest.mark.parametrize("name", ["save", "full_name"])
@pytest.mark.parametrize(("value", "kind"), [(_full_name, "method"), (property(_full_name), "property")])
@pytest.mark.parametrize("inherited", [False, True])
def test_a_method_annotated_classvar_is_refused(name: str, value: Any, kind: str, inherited: bool) -> None:
    extension = _abstract("Holder", {name: value, "__annotations__": {name: ClassVar[Any]}})
    if inherited:
        extension = types.new_class("Child", (extension,), {"abstract": True})
    assert f"so this {kind} would never run for a User" in _refusal(User, extension)


@pytest.mark.parametrize(
    ("name", "value"), [("is_active", False), ("name", "anon"), ("save", None), ("soft_delete", 1), ("created_at", None)]
)
@pytest.mark.parametrize("annotated", [False, True])
def test_a_value_named_like_something_of_the_model_is_refused(name: str, value: Any, annotated: bool) -> None:
    """It reads as an override, and `User` would keep its own."""
    annotations = {name: ClassVar[Any]} if annotated else {}
    assert _refusal(User, _abstract("Holder", {name: value, "__annotations__": annotations})) == (
        f"Holder.{name}: User already has {name}, and an extension cannot change it; use another name"
    )


def test_a_default_function_under_a_name_of_the_model_is_refused() -> None:
    def new_code() -> str:
        return "c1"

    namespace: dict[str, Any] = {"__annotations__": {"code": str}, "code": field(default=new_code), "save": new_code}
    assert "Holder.save: User already has save" in _refusal(User, _abstract("Holder", namespace))


def test_a_new_default_with_no_annotation_is_refused() -> None:
    class NoteBase(Model, abstract=True):
        note: str | None = None

    assert _refusal(User, types.new_class("Child", (NoteBase,), {"abstract": True}, lambda body: body.update(note="x"))) == (
        "Child.note: this would not change the default of note; set the default where NoteBase declares the field"
    )


class Codes(Model, abstract=True):
    @staticmethod
    def new_static() -> str:
        return "c1"

    @classmethod
    def new_class(cls) -> str:
        return "c1"


def _new_code(code: str = "c1") -> str:
    return code


@pytest.mark.parametrize("default", [Codes.new_static, Codes.new_class], ids=["static", "class"])
def test_a_default_named_through_its_class_works(default: Callable[[], str]) -> None:
    name = "new_static" if default is Codes.new_static else "new_class"
    base = _abstract("OneCode", {name: vars(Codes)[name]})
    extension = types.new_class(
        "Child",
        (base,),
        {"abstract": True},
        lambda body: body.update(__annotations__={"code": str}, code=field(default=getattr(base, name), max_length=8)),
    )
    registry.configure(features=ALL, extensions={User: (extension,)})
    assert cast(Any, User(email="ada@example.com")).code == "c1"


def test_a_partial_of_a_function_of_the_extension_works_as_a_default() -> None:
    default = functools.partial(functools.partial(_new_code), "c2")
    namespace: dict[str, Any] = {
        "__annotations__": {"code": str}, "code": field(default=default, max_length=8), "_new_code": _new_code
    }
    registry.configure(features=ALL, extensions={User: (_abstract("Holder", namespace),)})
    assert cast(Any, User(email="ada@example.com")).code == "c2"


def test_a_protocol_base_and_a_built_in_function_are_allowed() -> None:
    """Python writes methods on a Protocol by itself, and `str.lower` is a constant."""

    class Marker(Protocol):
        """Holds nothing."""

    class Marked(Marker, Model, abstract=True):
        NORMALIZE = str.lower
        note: str | None = None

    registry.configure(features=ALL, extensions={User: (Marked,)})
    assert "note" in User.__table__.c
