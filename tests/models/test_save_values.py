"""`save()` checks a record against its model before the database does (17tnw2bvkjp, part 2): the same clear
`InvalidInput`, naming every wrong field, on every database, and no silent conversion.

The check runs as a flush begins, so it also covers a record changed without `save()`. A new record is checked whole,
a loaded one only where it changed. `Query.update()` answers with the same codes."""

import enum
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

import bast
from bast import Model, field
from bast._context import Actor, context, current_context, system
from bast.change_log import ChangeEntry
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, TransactionRolledBack
from bast.models import registry
from bast.models.changes import set_writer
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")
SECRET = "secret-value"


class Size(enum.StrEnum):
    SMALL = "small"


class Level(enum.IntEnum):
    HIGH = 3


class Plain(enum.Enum):
    HIGH = 3


@pytest.fixture(autouse=True)
def models() -> Iterator[dict[str, Any]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class SvGrand(Model):
            name: str

            class Meta:
                global_model = True

        class SvParent(Model):
            name: str
            grand: SvGrand | None

            class Meta:
                global_model = True

        class SvItem(Model):
            title: str = field(max_length=20, default="one")
            body: str = ""
            size: Literal["small", "large"] = "small"
            n: int = 0
            ratio: float = 0.0
            price: Decimal = field(max_digits=6, decimal_places=2, default=Decimal("0"))
            share: Decimal = field(max_digits=3, decimal_places=3, default=Decimal("0"))
            open: bool = False
            at: datetime | None = None
            day: date | None = None
            key: UUID = field(default=uuid4)
            data: dict[str, Any] = field(default={})
            pin: str = field(max_length=4, hidden=True, default="0000")
            note: str | None = None

            class Meta:
                global_model = True

        class SvChild(Model):
            name: str
            parent: SvParent

            class Meta:
                global_model = True

        class SvHooked(bast.SoftDelete):
            name: str
            parent: SvParent

            class Meta:
                global_model = True

            async def _bast_soft_deleted(self, ctx: Any) -> None:
                return None

        class SvLogged(bast.ChangeLogged):
            name: str

            class Meta:
                global_model = True

        yield {"item": SvItem, "parent": SvParent, "child": SvChild, "logged": SvLogged, "grand": SvGrand, "hooked": SvHooked}


WRONG: list[tuple[str, Any, str, str]] = [
    ("title", "x" * 21, "string_too_long", "String should have at most 20 characters"),
    ("title", 5, "string_type", "Input should be a valid string"),
    ("title", b"abc", "string_type", "Input should be a valid string"),
    ("body", "a\0b", "nul_character", "String should hold no NUL character"),
    ("body", "\ud800", "string_unicode", "String should be valid Unicode"),
    ("size", "huge", "literal_error", "Input should be 'small' or 'large'"),
    ("size", 1, "literal_error", "Input should be 'small' or 'large'"),
    ("n", "5", "int_type", "Input should be a valid integer"),
    ("n", 5.0, "int_type", "Input should be a valid integer"),
    ("n", True, "int_type", "Input should be a valid integer"),
    ("n", Plain.HIGH, "int_type", "Input should be a valid integer"),
    ("n", 2**63, "bigint_range", "Must fit in 64 bits, as a signed integer"),
    ("ratio", "1.5", "float_type", "Input should be a valid number"),
    ("ratio", True, "float_type", "Input should be a valid number"),
    ("ratio", Decimal("1.5"), "float_type", "Input should be a valid number"),
    ("ratio", float("nan"), "finite_number", "Input should be a finite number"),
    ("ratio", float("-inf"), "finite_number", "Input should be a finite number"),
    ("ratio", 10**400, "bigint_range", "Must fit in 64 bits, as a signed integer"),
    ("price", 0.5, "decimal_type", "Input should be a Decimal or a whole number"),
    ("price", "1.50", "decimal_type", "Input should be a Decimal or a whole number"),
    ("price", True, "decimal_type", "Input should be a Decimal or a whole number"),
    ("price", Decimal("1.005"), "decimal_max_places", "Decimal input should have no more than 2 decimal places"),
    ("price", Decimal("10000"), "decimal_whole_digits", "Decimal input should have no more than 4 digits before the decimal point"),
    ("price", 10**40, "decimal_whole_digits", "Decimal input should have no more than 4 digits before the decimal point"),
    ("price", Decimal("NaN"), "finite_number", "Input should be a finite number"),
    ("price", Decimal("Infinity"), "finite_number", "Input should be a finite number"),
    ("share", Decimal("1.0"), "decimal_whole_digits", "Decimal input should have no more than 0 digits before the decimal point"),
    ("open", 1, "bool_type", "Input should be a valid boolean"),
    ("open", "yes", "bool_type", "Input should be a valid boolean"),
    ("at", "2026-01-01", "datetime_type", "Input should be a valid datetime"),
    ("at", date(2026, 1, 1), "datetime_type", "Input should be a valid datetime"),
    ("day", datetime(2026, 1, 1), "date_type", "Input should be a valid date"),
    ("day", "2026-01-01", "date_type", "Input should be a valid date"),
    ("key", "0198c0de-0000-7000-8000-000000000000", "uuid_type", "Input should be a UUID"),
    ("data", [1], "dict_type", "Input should be a valid dictionary"),
    ("body", None, "missing", "A value is required"),
    ("pin", "12345", "invalid_value", "Invalid value"),
    ("pin", None, "invalid_value", "Invalid value"),
]
IDS = [f"{name}-{code}-{index}" for index, (name, _, code, _) in enumerate(WRONG)]


async def saved(model: Any, **values: Any) -> int:
    async with context(actor=SYSTEM, org=None):
        record = model(**values)
        await record.save()
        return record.id


async def count(model: Any) -> int:
    async with context(actor=SYSTEM, org=None):
        return await model.query().count()


@pytest.mark.parametrize(("name", "value", "code", "message"), WRONG, ids=IDS)
async def test_a_wrong_value_is_refused_the_same_way_by_every_write(
    models: dict[str, Any], database: Database, name: str, value: Any, code: str, message: str
) -> None:
    item = models["item"]
    expected = {name: [{"code": code, "message": message}]}
    item_id = await saved(item)
    async with context(actor=SYSTEM, org=None):
        if value is not None:  # None on a new record takes the field's default, as it always has
            with pytest.raises(InvalidInput) as created:
                await item(**{name: value}).save()
            assert created.value.details == expected
            assert created.value.message == f"This SvItem has an invalid value: {name}"
        record = await item.find_or_fail(item_id)
        setattr(record, name, value)
        with pytest.raises(InvalidInput) as changed:
            await record.save()
        assert changed.value.details == expected
        with pytest.raises(InvalidInput) as updated:
            await item.query().update(**{name: value})
        assert updated.value.details == expected and updated.value.message == f"Invalid value for {name!r}"
        assert changed.value.database is None and changed.value.__context__ is None
    assert await count(item) == 1


@pytest.mark.parametrize(
    ("name", "value", "read"),
    [
        ("title", "x" * 20, "x" * 20),
        ("title", Size.SMALL, "small"),
        ("size", Size.SMALL, "small"),
        ("n", Level.HIGH, 3),
        ("n", -(2**63), -(2**63)),
        ("ratio", 3, 3.0),
        ("price", 7, Decimal("7.00")),
        ("price", Decimal("10.500"), Decimal("10.50")),
        ("price", Decimal("1E+3"), Decimal("1000.00")),
        ("share", Decimal("0"), Decimal("0")),
        ("at", datetime(2026, 1, 1), datetime(2026, 1, 1, tzinfo=UTC)),
        ("data", {"a": 1}, {"a": 1}),
        ("note", None, None),
    ],
)
async def test_a_value_the_field_holds_is_saved(
    models: dict[str, Any], database: Database, name: str, value: Any, read: Any
) -> None:
    item_id = await saved(models["item"], **{name: value})
    async with context(actor=SYSTEM, org=None):
        assert getattr(await models["item"].find_or_fail(item_id), name) == read


async def test_every_wrong_field_is_named_at_once(models: dict[str, Any], database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput, match="This SvItem has invalid values: title, n, open") as raised:
            await models["item"](title="x" * 21, n="5", open=1).save()
    assert {name: [e["code"] for e in entries] for name, entries in (raised.value.details or {}).items()} == {
        "title": ["string_too_long"], "n": ["int_type"], "open": ["bool_type"],
    }


async def test_a_refused_save_leaves_the_context_usable_and_writes_nothing(
    models: dict[str, Any], database: Database
) -> None:
    item = models["item"]
    first = await saved(item)
    async with context(actor=SYSTEM, org=None):
        await item(title="before").save()
        with pytest.raises(InvalidInput):
            await item(title="x" * 21).save()
        record = await item.find_or_fail(first)
        record.title = "x" * 21
        with pytest.raises(InvalidInput):
            await record.save()
        assert record.title == "one"  # taken back
        await item(title="after").save()
    async with context(actor=SYSTEM, org=None):
        assert sorted(row.title for row in await item.query().get()) == ["after", "before", "one"]


async def test_a_refused_new_record_takes_the_new_parent_it_holds_back_with_it(models: dict[str, Any], database: Database) -> None:
    child, parent = models["child"], models["parent"]
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput):
            await child(name=5, parent=parent(name="valid")).save()
        with pytest.raises(InvalidInput):
            await child(name="valid", parent=parent(name=5)).save()
    assert (await count(parent), await count(child)) == (0, 0)


@pytest.mark.parametrize("parent_name", ["new", 5], ids=["valid-parent", "wrong-parent"])
@pytest.mark.parametrize("how", ["loaded", "pending"])
async def test_a_refused_save_takes_back_the_new_parent_assigned_before_it(
    models: dict[str, Any], database: Database, how: str, parent_name: Any
) -> None:
    """A record of the session takes a new parent into it as it is assigned, before the save."""
    child, parent, grand = models["child"], models["parent"], models["grand"]
    child_id = await saved(child, name="c", parent=parent(name="p"))
    async with context(actor=SYSTEM, org=None) as ctx:
        if how == "loaded":
            record = await child.find_or_fail(child_id)
        else:
            record = child(name="second")
            ctx.session.add(record)
        record.parent = parent(name=parent_name, grand=grand(name="g"))
        record.name = 5
        with pytest.raises(InvalidInput):
            await record.save()
        assert not ctx.session.new
        await models["item"]().save()
    async with context(actor=SYSTEM, org=None):
        assert [found.name for found in await parent.query().get()] == ["p"]
        assert (await grand.query().count(), await models["item"].query().count()) == (0, 1)


async def test_a_new_parent_another_record_holds_too_stays_with_it(models: dict[str, Any], database: Database) -> None:
    child, parent = models["child"], models["parent"]
    child_id = await saved(child, name="c", parent=parent(name="p"))
    async with context(actor=SYSTEM, org=None) as ctx:
        shared = parent(name="shared")
        ctx.session.add(child(name="other", parent=shared))
        record = await child.find_or_fail(child_id)
        record.parent, record.name = shared, 5
        with pytest.raises(InvalidInput):
            await record.save()
    async with context(actor=SYSTEM, org=None):
        assert sorted([found.name for found in await parent.query().get()]) == ["p", "shared"]
        assert sorted([found.name for found in await child.query().get()]) == ["c", "other"]


@pytest.mark.parametrize(("name", "stored"), [(5, ["p"]), ("fine", ["new", "p"])], ids=["refused", "saved"])
async def test_a_new_parent_goes_or_stays_with_a_soft_delete_that_runs_a_hook(
    models: dict[str, Any], database: Database, name: Any, stored: list[str]
) -> None:
    hooked, parent = models["hooked"], models["parent"]
    record_id = await saved(hooked, name="c", parent=parent(name="p"))
    async with context(actor=SYSTEM, org=None):
        record = await hooked.find_or_fail(record_id)
        record.parent, record.name = parent(name="new"), name
        if name == 5:
            with pytest.raises(InvalidInput):
                await record.soft_delete()
        else:
            await record.soft_delete()
    async with context(actor=SYSTEM, org=None):
        assert sorted([found.name for found in await parent.query().get()]) == stored
        assert await hooked.query().count() == (1 if name == 5 else 0)


async def test_a_refused_save_keeps_what_was_already_pending(models: dict[str, Any], database: Database) -> None:
    child, parent = models["child"], models["parent"]
    async with context(actor=SYSTEM, org=None) as ctx:
        ctx.session.add(parent(name="mine"))
        with pytest.raises(InvalidInput):
            await child(name=5, parent=parent(name="its own")).save()
    async with context(actor=SYSTEM, org=None):
        assert [found.name for found in await parent.query().get()] == ["mine"]


async def test_a_loaded_record_is_read_back_as_stored_after_a_refused_save(models: dict[str, Any], database: Database) -> None:
    """As documented: every change is set again, not the wrong one only."""
    item = models["item"]
    item_id = await saved(item, title="old", body="old")
    async with context(actor=SYSTEM, org=None):
        record = await item.find_or_fail(item_id)
        record.title, record.body = "new", "a\0b"
        with pytest.raises(InvalidInput):
            await record.save()
        assert (record.title, record.body) == ("old", "old")
        record.title, record.body = "new", "ab"
        await record.save()
    async with context(actor=SYSTEM, org=None):
        record = await item.find_or_fail(item_id)
        assert (record.title, record.body) == ("new", "ab")


async def test_a_delete_that_raises_deletes_nothing(models: dict[str, Any], database: Database) -> None:
    item = models["item"]
    first, second = await saved(item), await saved(item)
    async with context(actor=SYSTEM, org=None):
        record, other = await item.find_or_fail(first), await item.find_or_fail(second)
        other.title = "x" * 21
        with pytest.raises(InvalidInput):
            await record.delete()
        other.title = "fixed"
    assert await count(item) == 2
    async with context(actor=SYSTEM, org=None):
        await (await item.find_or_fail(first)).delete()
    assert await count(item) == 1


async def test_none_for_a_dict_with_a_default_takes_the_default(models: dict[str, Any], database: Database) -> None:
    item = models["item"]
    item_id = await saved(item, data=None)
    async with context(actor=SYSTEM, org=None):
        assert (await item.find_or_fail(item_id)).data == {}


async def test_a_parent_id_taken_away_is_missing_while_the_old_parent_is_held(models: dict[str, Any], database: Database) -> None:
    child, parent = models["child"], models["parent"]
    async with context(actor=SYSTEM, org=None):
        record = child(name="c", parent=parent(name="p"))
        await record.save()
        assert record.parent is not None
        record.parent_id = None
        with pytest.raises(InvalidInput) as raised:
            await record.save()
        assert raised.value.details == {"parent_id": [{"code": "missing", "message": "A value is required"}]}


async def test_a_change_never_saved_is_refused_as_the_context_ends(models: dict[str, Any], database: Database) -> None:
    item_id = await saved(models["item"])
    with pytest.raises(InvalidInput) as raised:
        async with context(actor=SYSTEM, org=None):
            (await models["item"].find_or_fail(item_id)).n = "5"
    assert raised.value.details == {"n": [{"code": "int_type", "message": "Input should be a valid integer"}]}


async def test_a_required_value_never_given_is_missing(models: dict[str, Any], database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        record = models["parent"](name="x")
        record.name = None
        with pytest.raises(InvalidInput) as raised:
            await record.save()
    assert raised.value.details == {"name": [{"code": "missing", "message": "A value is required"}]}


async def test_a_held_parent_gives_its_id(models: dict[str, Any], database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        parent = models["parent"](name="p")
        child = models["child"](name="c", parent=parent)
        await child.save()
        assert child.parent_id == parent.id


async def test_a_required_parent_taken_away_is_missing(models: dict[str, Any], database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        child = models["child"](name="c", parent=models["parent"](name="p"))
        await child.save()
        child.parent = None
        with pytest.raises(InvalidInput) as raised:
            await child.save()
    assert raised.value.details == {"parent_id": [{"code": "missing", "message": "A value is required"}]}


async def test_a_parent_id_of_the_wrong_type_is_refused(models: dict[str, Any], database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput) as raised:
            await models["child"](name="c", parent_id="7").save()
    assert raised.value.details == {"parent_id": [{"code": "int_type", "message": "Input should be a valid integer"}]}


async def test_a_row_already_holding_a_wrong_value_still_saves_its_other_fields(
    models: dict[str, Any], database: Database
) -> None:
    item = models["item"]
    item_id = await saved(item)
    async with database.engine.begin() as connection:  # as stored before the check, or by raw SQL
        await connection.execute(sa.update(item.__table__).values(size="other"))
    async with context(actor=SYSTEM, org=None):
        record = await item.find_or_fail(item_id)
        record.n = 4
        await record.save()
        record.size = "other"  # the same value again is no change
        record.n = 5
        await record.save()
        record.size = "wrong"
        with pytest.raises(InvalidInput):
            await record.save()
    async with context(actor=SYSTEM, org=None):
        assert (await item.find_or_fail(item_id)).n == 5


async def test_a_sql_expression_is_left_to_the_database(models: dict[str, Any], database: Database) -> None:
    item = models["item"]
    item_id = await saved(item, n=1)
    async with context(actor=SYSTEM, org=None):
        record = await item.find_or_fail(item_id)
        record.n = item.__table__.c.n + 1
        await record.save()
        await item(n=sa.literal(9)).save()
    async with context(actor=SYSTEM, org=None):
        assert sorted(row.n for row in await item.query().get()) == [2, 9]


@pytest.mark.parametrize(
    ("name", "value", "code"),
    [("id", "7", "int_type"), ("created_at", "today", "datetime_type"), ("updated_at", date(2026, 1, 1), "datetime_type")],
)
async def test_the_columns_bast_adds_are_checked_too(
    models: dict[str, Any], database: Database, name: str, value: Any, code: str
) -> None:
    async with context(actor=SYSTEM, org=None):
        record = models["item"]()
        setattr(record, name, value)
        with pytest.raises(InvalidInput) as raised:
            await record.save()
    assert [entry["code"] for entry in (raised.value.details or {})[name]] == [code]


async def test_an_organization_id_that_only_equals_the_organization_is_refused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        organization = Organization(name="Acme", slug="acme")
        await organization.save()
    async with context(actor=SYSTEM, org=organization.id):
        customer = Customer(name="Ada", email="ada@example.com")
        customer.organization_id = float(organization.id)  # pyright: ignore[reportAttributeAccessIssue]
        with pytest.raises(InvalidInput) as raised:
            await customer.save()
        assert list(raised.value.details or {}) == ["organization_id"]
        await Customer(name="Ada", email="ada@example.com").save()


async def test_a_tenant_record_is_checked(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        organization = Organization(name="Acme", slug="acme")
        await organization.save()
    async with context(actor=SYSTEM, org=organization.id):
        with pytest.raises(InvalidInput) as raised:
            await Order(total=Decimal("1.005")).save()
    assert "total" in (raised.value.details or {})


async def test_a_change_log_row_is_checked_too(models: dict[str, Any], database: Database) -> None:
    from bast.change_log import _rows  # pyright: ignore[reportPrivateUsage]

    def wrong(ctx: Any, changes: Any) -> list[dict[str, Any]]:
        return [{**row, "actor_id": 42} for row in _rows(ctx, changes)]

    set_writer(ChangeEntry, wrong)
    try:
        with pytest.raises(InvalidInput) as raised:
            async with context(actor=Actor(type="user", id="42"), org=None):
                await models["logged"](name="x").save()
    finally:
        set_writer(ChangeEntry, _rows)
    assert raised.value.details == {"actor_id": [{"code": "string_type", "message": "Input should be a valid string"}]}
    assert (await count(models["logged"]), await count(ChangeEntry)) == (0, 0)


async def test_a_change_log_row_refused_for_a_loaded_record_says_so(models: dict[str, Any], database: Database) -> None:
    from bast.change_log import _rows  # pyright: ignore[reportPrivateUsage]

    logged = models["logged"]
    record_id = await saved(logged, name="old")
    set_writer(ChangeEntry, lambda ctx, changes: [{**row, "actor_id": 42} for row in _rows(ctx, changes)])
    try:
        with pytest.raises(InvalidInput) as raised:
            async with context(actor=Actor(type="user", id="42"), org=None):
                record = await logged.find_or_fail(record_id)
                record.name = "new"
                await record.save()
    finally:
        set_writer(ChangeEntry, _rows)
    assert list(raised.value.details or {}) == ["actor_id"]
    async with context(actor=SYSTEM, org=None):
        assert (await logged.find_or_fail(record_id)).name == "old"


async def test_nothing_is_written_when_the_app_catches_a_refused_change_log_row(models: dict[str, Any], database: Database) -> None:
    """The record is already in the transaction when its change log row is refused, so the context fails as a whole."""
    from bast.change_log import _rows  # pyright: ignore[reportPrivateUsage]

    set_writer(ChangeEntry, lambda ctx, changes: [{**row, "actor_id": 42} for row in _rows(ctx, changes)])
    try:
        async with context(actor=Actor(type="user", id="42"), org=None):
            with pytest.raises(InvalidInput):
                await models["logged"](name="x").save()
            with pytest.raises(TransactionRolledBack):
                await models["item"](title="later").save()
    except TransactionRolledBack:
        pass
    finally:
        set_writer(ChangeEntry, _rows)
    assert (await count(models["logged"]), await count(models["item"]), await count(ChangeEntry)) == (0, 0, 0)


async def test_a_refused_flush_leaves_no_change_log_notes_for_the_next(models: dict[str, Any], database: Database) -> None:
    logged = models["logged"]
    async with context(actor=Actor(type="user", id="42"), org=None):
        current_context().session.add(logged(name="rolled back"))
        bad = logged(name="x")
        bad.name = None
        with pytest.raises(InvalidInput):
            await bad.save()
        current_context().session.expunge_all()
        await logged(name="good").save()
    async with context(actor=SYSTEM, org=None):
        assert [entry.changes["after"]["name"] for entry in await ChangeEntry.query().get()] == ["good"]


@pytest.mark.parametrize(
    ("annotation", "default"),
    [(Decimal, 0.5), (float, float("inf")), (int, "5"), (bool, 1), (str, 5), (UUID, "0198c0de-0000-7000-8000-000000000000"), (date, datetime(2026, 1, 1))],
)
def test_a_default_its_own_field_cannot_hold_is_refused_at_declaration(annotation: Any, default: Any) -> None:
    with pytest.raises(ConfigurationError, match=r"SvWrong\.value: default .* is not a value"):
        type("SvWrong", (Model,), {"__annotations__": {"value": annotation}, "value": default, "__module__": __name__})


def test_every_feature_s_models_declare_defaults_their_fields_hold() -> None:
    from bast.models.values import value_rules

    registry.configure(features=frozenset(ALL_FEATURES))
    for model in registry.models.values():
        if not model.__bast__.mapped:
            continue
        rules = value_rules(model)
        for spec in model.__bast__.fields.values():
            if spec.has_default and spec.default is not None:
                assert rules[spec.name].check(spec.make_default()) is None, f"{model.__name__}.{spec.name}"
