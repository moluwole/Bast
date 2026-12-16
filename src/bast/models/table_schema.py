"""Table-level schema a model declares in its `Meta`: indexes, CHECK constraints, triggers, and the names of
objects a migration made by hand.

    class Product(Model):
        name: str = field(max_length=200)
        rate: int
        is_deleted: bool = False

        class Meta:
            indexes = [Index(Lower("name"), unique=True, where={"postgresql": "is_deleted = false",
                                                                  "sqlite": "is_deleted = 0"})]
            checks = [Check("rate >= 0 AND rate <= 100", name="rate_range")]
            triggers = [Trigger("products_append_only", create={...}, drop={...})]
            external = ["ix_products_name_trgm"]

`Index` is composite, unique, partial (`where`) and functional (`Lower`) as declared. On a tenant model
`organization_id` is its first column, added by Bast. `Check` is a named CHECK constraint
(`ck_<table>_<name>`). `Trigger` is raw DDL Bast creates once and never drops. `external` names indexes,
constraints and triggers on the table that a migration made by hand: autogenerate leaves them alone.

SQL text (`where`, a check, a trigger's statements) is written as each database reads it. Give one string for
every database, or a dict by database: `postgresql`, `sqlite`, `mysql`, `mariadb`, `mssql`. A database the
dict leaves out is refused, with the object's name, when a table or revision is created there. Where a form is
not portable, see the table in `docs/features/database.md` ("Indexes, checks and triggers").

These classes are plain declarations: the table is built from them by `registry.configure()`
(`bast.models.base.build_table`), and autogenerate compares them by name (`bast.models.migrate`).
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, cast

from bast.errors import ConfigurationError

DATABASES: Final = ("postgresql", "sqlite", "mysql", "mariadb", "mssql")
"""The databases Bast runs on, by the name a per-database dict uses for them."""

MAX_NAME: Final = 63
"""The longest index or constraint name PostgreSQL keeps (MySQL allows 64, SQL Server 128)."""

_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

type SQLText = str | Mapping[str, str]
"""One SQL string for every database, or a dict of them by database."""

type Statements = str | Sequence[str] | Mapping[str, str | Sequence[str]]
"""One statement or a list of them for every database, or a dict of either by database."""


@dataclass(frozen=True, slots=True)
class Lower:
    """`lower(<field>)` as an index column: a case-insensitive key over a `str` field.

    PostgreSQL and SQLite index the expression; MySQL as a functional key part. MariaDB and SQL Server have no
    expression indexes: an index with one is refused there. SQLite's `lower()` folds ASCII letters only."""

    field: str

    def __repr__(self) -> str:
        return f"Lower({self.field!r})"


@dataclass(frozen=True, slots=True, init=False)
class Index:
    """An index over `columns` (field names, or `Lower(...)` of one), optionally `unique` and partial to the rows
    `where` matches.

    Named `ix_<table>_<columns>` (`uq_` when unique; `lower_<field>` for a `Lower`), or `name`; at most 63
    characters. Autogenerate compares indexes by name: to change only `where`, give the index a new name."""

    columns: tuple[str | Lower, ...]
    unique: bool
    where: SQLText | None
    name: str | None

    def __init__(
        self, *columns: str | Lower, unique: bool = False, where: SQLText | None = None, name: str | None = None
    ) -> None:
        object.__setattr__(self, "columns", columns)
        object.__setattr__(self, "unique", unique)
        object.__setattr__(self, "where", where)
        object.__setattr__(self, "name", name)


@dataclass(frozen=True, slots=True)
class Check:
    """A CHECK constraint `ck_<table>_<name>` over `sql`, a condition every row must meet.

    Autogenerate compares checks by name: to change `sql`, give the check a new name."""

    sql: SQLText
    name: str


@dataclass(frozen=True, slots=True)
class Trigger:
    """A trigger named `name`, made by the `create` statements and removed by the `drop` ones (a downgrade).

    Autogenerate creates it when the database has no trigger of that name on the table, and never drops or
    rewrites it: to change it, write the revision by hand, or give it a new name. `create_all` creates it too.
    A database `create` has no SQL for is refused."""

    name: str
    create: Statements
    drop: Statements


@dataclass(frozen=True, slots=True)
class TableSchema:
    """A model's `Meta.indexes`, `checks`, `triggers` and `external`, checked against its fields."""

    indexes: tuple[Index, ...] = ()
    checks: tuple[Check, ...] = ()
    triggers: tuple[Trigger, ...] = ()
    external: tuple[str, ...] = ()


def parse_table_schema(
    model: str, raw: Mapping[str, object], fields: Mapping[str, type | None], *, global_model: bool
) -> TableSchema:
    """`Meta.indexes`, `checks`, `triggers` and `external` of `model`, checked: `fields` maps each field's
    column name to its Python type (None for a relation's id column)."""
    indexes = tuple(_items(f"{model}.Meta.indexes", raw.get("indexes"), Index))
    for index in indexes:
        _check_index(f"{model}.Meta.indexes", index, fields, global_model=global_model)
    checks = tuple(_items(f"{model}.Meta.checks", raw.get("checks"), Check))
    for check in checks:
        where = f"{model}.Meta.checks"
        if not isinstance(cast(object, check.name), str) or not check.name:
            raise ConfigurationError(f"{where}: a check needs a name")
        _check_name(where, check.name)
        sql_text(f"{where}: {check.name}", check.sql, "sql")
    seen = [check.name for check in checks]
    _no_duplicates(f"{model}.Meta.checks", "checks", seen)
    triggers = tuple(_items(f"{model}.Meta.triggers", raw.get("triggers"), Trigger))
    for trigger in triggers:
        where = f"{model}.Meta.triggers"
        if not isinstance(cast(object, trigger.name), str) or not trigger.name:
            raise ConfigurationError(f"{where}: a trigger needs a name")
        _check_name(where, trigger.name)
        create = statements(f"{where}: {trigger.name}", trigger.create, "create")
        drop = statements(f"{where}: {trigger.name}", trigger.drop, "drop")
        missing = [database for database in create if database not in drop]
        if missing:
            raise ConfigurationError(f"{where}: {trigger.name}: drop has no SQL for {', '.join(missing)}")
    _no_duplicates(f"{model}.Meta.triggers", "triggers", [trigger.name for trigger in triggers])
    external_raw = raw.get("external", ())
    if isinstance(external_raw, str) or not isinstance(external_raw, Sequence):
        raise ConfigurationError(f"{model}.Meta.external must be a list of names")
    external = tuple(cast(Sequence[object], external_raw))
    if not all(isinstance(name, str) and name for name in external):
        raise ConfigurationError(f"{model}.Meta.external must be a list of names")
    return TableSchema(indexes, checks, triggers, cast(tuple[str, ...], external))


def _items[T](where: str, raw: object, kind: type[T]) -> list[T]:
    if raw is None:
        return []
    if isinstance(raw, str) or not isinstance(raw, Sequence):
        raise ConfigurationError(f"{where} must be a list of bast.{kind.__name__}")
    items = list(cast(Sequence[object], raw))
    if not all(isinstance(item, kind) for item in items):
        raise ConfigurationError(f"{where} must be a list of bast.{kind.__name__}")
    return cast(list[T], items)


def _check_index(where: str, index: Index, fields: Mapping[str, type | None], *, global_model: bool) -> None:
    if not index.columns:
        raise ConfigurationError(f"{where}: an index needs at least one column")
    for column in index.columns:
        name = column.field if isinstance(column, Lower) else column
        if not isinstance(cast(object, name), str):
            raise ConfigurationError(f"{where}: a column is a field name or Lower(field name), not {column!r}")
        if name == "organization_id" and not global_model:
            raise ConfigurationError(f"{where}: organization_id is added first on a tenant model: leave it out")
        if name not in fields and name not in ("id", "created_at", "updated_at"):
            raise ConfigurationError(f"{where}: unknown field {name!r}")
        if isinstance(column, Lower) and fields.get(name) is not str:
            raise ConfigurationError(f"{where}: {column!r} needs a str field")
    if index.where is not None:
        sql_text(where, index.where, "where")
    if index.name is not None:
        _check_name(where, index.name)


def _check_name(where: str, name: str) -> None:
    if not _NAME.fullmatch(name):
        raise ConfigurationError(f"{where}: {name!r}: a name is letters, digits and underscores")
    if len(name) > MAX_NAME:
        raise ConfigurationError(f"{where}: the name {name} is longer than {MAX_NAME} characters")


def check_name_length(where: str, name: str) -> None:
    """A generated name over 63 characters is a ConfigurationError (PostgreSQL would cut it)."""
    if len(name) > MAX_NAME:
        raise ConfigurationError(f"{where}: the name {name} is longer than {MAX_NAME} characters: give it a name")


def _no_duplicates(where: str, what: str, names: list[str]) -> None:
    for name in names:
        if names.count(name) > 1:
            raise ConfigurationError(f"{where}: two {what} named {name}")


def sql_text(where: str, value: object, what: str) -> dict[str, str]:
    """`value` (SQL for every database, or a dict of it by database) as a dict by database."""
    if isinstance(value, str):
        if not value.strip():
            raise ConfigurationError(f"{where}: {what} must be SQL text")
        return dict.fromkeys(DATABASES, value)
    if not isinstance(value, Mapping) or not value:
        raise ConfigurationError(f"{where}: {what} must be SQL text, or a dict of it by database: {', '.join(DATABASES)}")
    out: dict[str, str] = {}
    for database, sql in cast(Mapping[object, object], value).items():
        if database not in DATABASES:
            raise ConfigurationError(f"{where}: {what}: unknown database {database!r} (known: {', '.join(DATABASES)})")
        if not isinstance(sql, str) or not sql.strip():
            raise ConfigurationError(f"{where}: {what} must be SQL text")
        out[cast(str, database)] = sql
    return out


def statements(where: str, value: object, what: str) -> dict[str, tuple[str, ...]]:
    """`value` (a statement or a list of them, for every database or in a dict by database) as a dict by
    database of statement tuples."""

    def listed(raw: object) -> tuple[str, ...]:
        items: list[object] = [raw] if isinstance(raw, str) else list(cast(Sequence[object], raw)) if isinstance(raw, Sequence) else []
        if not items or not all(isinstance(item, str) and item.strip() for item in items):
            raise ConfigurationError(f"{where}: {what} needs SQL: a statement or a list of them")
        return cast(tuple[str, ...], tuple(items))

    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        if not mapping:
            raise ConfigurationError(f"{where}: {what} needs SQL: a statement or a list of them")
        out: dict[str, tuple[str, ...]] = {}
        for database, raw in mapping.items():
            if database not in DATABASES:
                raise ConfigurationError(f"{where}: {what}: unknown database {database!r} (known: {', '.join(DATABASES)})")
            out[cast(str, database)] = listed(raw)
        return out
    return dict.fromkeys(DATABASES, listed(value))
