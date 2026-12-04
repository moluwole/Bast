"""Portable column types: bounded keys, unbounded text, microsecond UTC timestamps, migration rendering.

The database-backed tests run on whatever `TEST_DATABASE_URL` names (SQLite by default)."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal

import pytest
import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql, sqlite

from bast import Model, field
from bast._context import context, system
from bast.database import Database
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.fields import UTCDateTime, string_type
from bast.models.migrate import compare_type, render_item
from bast.organizations import Organization
from bast.organizations import backfill
from bast.auth import User
from tests.conftest import ALL_FEATURES

ALL = frozenset(ALL_FEATURES)


def test_unbounded_str_is_text() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class PortableNote(Model):
            body: str
            title: str = field(max_length=80)

        registry.configure(features=ALL)
        columns = registry.metadata.tables["portable_notes"].c
        assert isinstance(columns["body"].type, Text)
        assert isinstance(columns["title"].type, String)
        assert not isinstance(columns["title"].type, Text)
        assert columns["title"].type.length == 80


def test_literal_length_is_longest_choice() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class PortableTicket(Model):
            state: Literal["open", "in_review", "done"] = "open"

        registry.configure(features=ALL)
        column_type = registry.metadata.tables["portable_tickets"].c["state"].type
        assert isinstance(column_type, String)
        assert column_type.length == len("in_review")


@pytest.mark.parametrize("option", ["unique", "index"])
def test_indexed_str_requires_max_length(option: str) -> None:
    with pytest.raises(ConfigurationError) as excinfo:

        class PortableKeyed(Model):
            code: str = field(**{option: True})  # pyright: ignore[reportArgumentType]

    message = str(excinfo.value)
    assert "PortableKeyed.code" in message
    assert "add max_length" in message
    assert "PortableKeyed" not in registry.models


def test_string_type_helper() -> None:
    assert isinstance(string_type(max_length=None, indexed=False, model="M", field="f"), Text)
    bounded = string_type(max_length=12, indexed=True, model="M", field="f")
    assert isinstance(bounded, String) and bounded.length == 12
    with pytest.raises(ConfigurationError, match="M.f.*add max_length"):
        string_type(max_length=None, indexed=True, model="M", field="f")


def _key_columns(table: sa.Table) -> set[sa.Column[Any]]:
    keyed: set[sa.Column[Any]] = {c for c in table.c if c.unique or c.index}
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint):
            keyed.update(constraint.columns)
    for index in table.indexes:
        if isinstance(index, Index):
            keyed.update(index.columns)
    return keyed


def test_builtin_models_have_bounded_keys() -> None:
    registry.configure(features=ALL)
    checked = 0
    for table in registry.metadata.tables.values():
        for column in _key_columns(table):
            if isinstance(column.type, String | Text):
                checked += 1
                assert not isinstance(column.type, Text) and column.type.length is not None, (
                    f"{table.name}.{column.name} is a key with no length"
                )
    assert checked >= 6
    lengths = {
        (t, c): registry.metadata.tables[t].c[c].type.length  # pyright: ignore[reportUnknownMemberType]
        for t, c in [
            ("users", "email"),
            ("refresh_tokens", "token_hash"),
            ("password_resets", "token_hash"),
            ("invitations", "token_hash"),
            ("api_keys", "prefix"),
            ("organizations", "slug"),
            ("bast_audit_entries", "action"),
            ("bast_audit_entries", "error"),
        ]
    }
    assert lengths == {
        ("users", "email"): 320,
        ("refresh_tokens", "token_hash"): 64,
        ("password_resets", "token_hash"): 64,
        ("invitations", "token_hash"): 64,
        ("api_keys", "prefix"): 16,
        ("organizations", "slug"): 100,
        ("bast_audit_entries", "action"): 200,
        ("bast_audit_entries", "error"): 200,
    }
    outcome = registry.metadata.tables["bast_audit_entries"].c["outcome"].type
    assert isinstance(outcome, String) and outcome.length == len("succeeded")


async def test_timestamps_keep_microseconds(database: Database) -> None:
    stamp = datetime(2026, 3, 4, 5, 6, 7, 123456, tzinfo=UTC)
    async with context(actor=system("t"), org=None) as ctx:
        user = User(email="micro@example.com", password_hash="x", name="Micro", created_at=stamp)
        ctx.session.add(user)
        await ctx.session.flush()
        user_id = user.id
    async with context(actor=system("t"), org=None) as ctx:
        loaded: Any = await ctx.session.get(User, user_id)
        assert loaded.created_at == stamp
        assert loaded.created_at.microsecond == 123456
        assert loaded.created_at.utcoffset().total_seconds() == 0


async def test_unique_lowercased_fields_identical(database: Database) -> None:
    from sqlalchemy.exc import IntegrityError

    async with context(actor=system("t"), org=None) as ctx:
        ctx.session.add(Organization(name="Acme", slug="acme"))
        ctx.session.add(User(email="dup@example.com", password_hash="x", name="A"))
    for build in (
        lambda: User(email="dup@example.com", password_hash="y", name="B"),
        lambda: Organization(name="Other", slug="acme"),
    ):
        with pytest.raises(IntegrityError):
            async with context(actor=system("t"), org=None) as ctx:
                ctx.session.add(build())
    async with context(actor=system("t"), org=None):
        assert [u.email for u in await User.where(email="dup@example.com").get()] == ["dup@example.com"]


def _reflected(name: str) -> Any:
    return {
        "bool": mysql.TINYINT(1),
        "bit": mssql.BIT(),
        "longtext": mysql.LONGTEXT(),
        "nvarchar_max": mssql.NVARCHAR(None),
        "clob": oracle.CLOB(),
        "mysql_dt": mysql.DATETIME(fsp=6),
        "mssql_dt2": mssql.DATETIME2(6),
        "pg_ts": postgresql.TIMESTAMP(timezone=True),
        "sqlite_dt": sqlite.DATETIME(),
        "int": sa.Integer(),
        "bigint": sa.BigInteger(),
        "varchar64": String(64),
        "varchar100": String(100),
    }[name]


@pytest.mark.parametrize(
    ("inspected", "metadata"),
    [
        ("bool", Boolean()),
        ("bit", Boolean()),
        ("longtext", Text()),
        ("nvarchar_max", Text()),
        ("clob", Text()),
        ("mysql_dt", UTCDateTime()),
        ("mssql_dt2", UTCDateTime()),
        ("pg_ts", UTCDateTime()),
        ("sqlite_dt", UTCDateTime()),
    ],
)
def test_compare_type_ignores_equivalents(inspected: str, metadata: Any) -> None:
    assert compare_type(None, None, None, _reflected(inspected), metadata) is False


@pytest.mark.parametrize(
    ("inspected", "metadata"),
    [
        ("int", Boolean()),
        ("longtext", String(64)),
        ("varchar64", String(100)),
        ("varchar64", Text()),
        ("int", UTCDateTime()),
        ("bigint", Text()),
        ("mysql_dt", sa.Integer()),
    ],
)
def test_compare_type_detects_changes(inspected: str, metadata: Any) -> None:
    assert compare_type(None, None, None, _reflected(inspected), metadata) is not False


def test_compare_type_defers_to_alembic_for_everything_else() -> None:
    assert compare_type(None, None, None, sa.Integer(), sa.Integer()) is False or compare_type(
        None, None, None, sa.Integer(), sa.Integer()
    ) is None


def test_migration_renders_datetime_variants() -> None:
    imports: set[str] = set()
    code = render_item("type", UTCDateTime(), SimpleNamespace(imports=imports))
    assert isinstance(code, str)
    assert backfill.render_item is render_item
    rebuilt = eval(code, {"sa": sa, "mysql": mysql, "mssql": mssql, "oracle": oracle})  # noqa: S307
    assert isinstance(rebuilt, DateTime)
    compiled = {
        "postgresql": rebuilt.compile(dialect=postgresql.dialect()),
        "mysql": rebuilt.compile(dialect=mysql.dialect()),
        "mariadb": rebuilt.compile(dialect=mysql.dialect(is_mariadb=True)),
        "mssql": rebuilt.compile(dialect=mssql.dialect()),
    }
    assert str(compiled["postgresql"]) == "TIMESTAMP WITH TIME ZONE"
    assert str(compiled["mysql"]) == "DATETIME(6)"
    assert str(compiled["mssql"]) == "DATETIME2(6)"
    assert str(rebuilt.compile(dialect=oracle.dialect())) == "TIMESTAMP WITH TIME ZONE"
    assert imports == {
        "from sqlalchemy.dialects import mssql",
        "from sqlalchemy.dialects import mysql",
        "from sqlalchemy.dialects import oracle",
    }
    assert render_item("type", sa.Integer(), SimpleNamespace(imports=set())) is False


def test_utc_datetime_column_types_per_dialect() -> None:
    column = UTCDateTime()
    assert str(column.compile(dialect=postgresql.dialect())) == "TIMESTAMP WITH TIME ZONE"
    assert str(column.compile(dialect=mysql.dialect())) == "DATETIME(6)"
    assert str(column.compile(dialect=mysql.dialect(is_mariadb=True))) == "DATETIME(6)"
    assert str(column.compile(dialect=mssql.dialect())) == "DATETIME2(6)"
    assert str(column.compile(dialect=oracle.dialect())) == "TIMESTAMP WITH TIME ZONE"
