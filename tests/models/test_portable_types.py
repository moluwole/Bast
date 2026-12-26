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
from bast.errors import ConfigurationError, InvalidInput
from bast.models import registry
from bast.models.fields import UTCDateTime, column_type, server_utc_now, string_type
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


async def _with_code_table(database: Database, model: type[Model]) -> None:
    registry.configure(features=ALL)
    table = registry.metadata.tables[model.__bast__.table_name]
    async with database.engine.begin() as conn:
        await conn.run_sync(table.create)


async def _drop_code_table(database: Database, model: type[Model]) -> None:
    table = registry.metadata.tables[model.__bast__.table_name]
    async with database.engine.begin() as conn:
        await conn.run_sync(table.drop)


async def test_string_equality_and_uniqueness_are_case_and_accent_sensitive(database: Database) -> None:
    """Like Postgres: "ABC" and "abc", "resume" and "resume with accents" are different values everywhere."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class PortableCode(Model):
            code: str = field(unique=True, max_length=40)

            class Meta:
                global_model = True

        await _with_code_table(database, PortableCode)
        try:
            values = ["ABC", "abc", "resume", "r\u00e9sum\u00e9", "Resume"]
            async with context(actor=system("t"), org=None) as ctx:
                for value in values:
                    ctx.session.add(PortableCode(code=value))
            async with context(actor=system("t"), org=None):
                for value in values:
                    assert [row.code for row in await PortableCode.where(code=value).get()] == [value]
            with pytest.raises(InvalidInput) as refused:
                async with context(actor=system("t"), org=None) as ctx:
                    ctx.session.add(PortableCode(code="abc"))
            assert refused.value.database is not None and refused.value.database.error == "IntegrityError"
        finally:
            await _drop_code_table(database, PortableCode)


async def test_non_ascii_text_round_trips(database: Database) -> None:
    samples = ["\u0141ukasz", "\u674e", "\U0001f600 ok", "caf\u00e9"]
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class PortableName(Model):
            short: str = field(unique=True, max_length=40)
            long: str

            class Meta:
                global_model = True

        await _with_code_table(database, PortableName)
        try:
            async with context(actor=system("t"), org=None) as ctx:
                for sample in samples:
                    ctx.session.add(PortableName(short=sample, long=sample * 3))
            async with context(actor=system("t"), org=None):
                for sample in samples:
                    [row] = await PortableName.where(short=sample).get()
                    assert (row.short, row.long) == (sample, sample * 3)
        finally:
            await _drop_code_table(database, PortableName)


def test_strings_compile_with_portable_collations() -> None:
    bounded = string_type(max_length=40, indexed=True, model="M", field="f")
    unbounded = string_type(max_length=None, indexed=False, model="M", field="f")
    mssql_collation = "Latin1_General_100_CS_AS_SC"
    assert str(bounded.compile(dialect=mssql.dialect())) == "NVARCHAR(40) COLLATE Latin1_General_100_BIN2"
    assert str(unbounded.compile(dialect=mssql.dialect())) == f"NVARCHAR(max) COLLATE {mssql_collation}"
    for name in (False, True):
        dialect = mysql.dialect(is_mariadb=name)
        assert str(bounded.compile(dialect=dialect)) == "VARCHAR(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
        assert str(unbounded.compile(dialect=dialect)) == "TEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
    assert str(bounded.compile(dialect=postgresql.dialect())) == "VARCHAR(40)"
    assert str(unbounded.compile(dialect=postgresql.dialect())) == "TEXT"
    assert str(bounded.compile(dialect=sqlite.dialect())) == "VARCHAR(40)"


def test_keyed_strings_compare_exactly_on_sql_server_and_migrations_render_it() -> None:
    """A unique, indexed or keyed string is binary on SQL Server (Latin1_General_100_BIN2); free text
    keeps the linguistic collation. Autogenerate writes the collation into the migration."""
    from alembic.autogenerate import render_python_code
    from alembic.migration import MigrationContext
    from alembic.operations import ops

    registry.configure(features=frozenset({"database", "auth"}))
    tables = registry.metadata.tables

    def on_mssql(table: str, column: str) -> str:
        return str(tables[table].c[column].type.compile(dialect=mssql.dialect()))

    assert on_mssql("users", "email") == "NVARCHAR(320) COLLATE Latin1_General_100_BIN2"  # unique
    assert on_mssql("user_roles", "role") == "NVARCHAR(64) COLLATE Latin1_General_100_BIN2"  # unique together
    assert on_mssql("users", "name") == "NVARCHAR(max) COLLATE Latin1_General_100_CS_AS_SC"  # free text
    for dialect in (mysql.dialect(), mysql.dialect(is_mariadb=True)):
        assert "utf8mb4_bin" in str(tables["users"].c["email"].type.compile(dialect=dialect))
    registry.configure(features=ALL)
    tenant = registry.metadata.tables["organizations"]
    assert str(tenant.c["slug"].type.compile(dialect=mssql.dialect())).endswith("Latin1_General_100_BIN2")

    for name in ("postgresql", "sqlite", "mssql"):
        context = MigrationContext.configure(dialect_name=name)
        code = render_python_code(
            ops.UpgradeOps(ops=[ops.CreateTableOp.from_table(registry.metadata.tables["users"])]),
            render_item=render_item,
            migration_context=context,
        )
        email = next(line for line in code.splitlines() if "'email'" in line)
        assert "collation='Latin1_General_100_BIN2'" in email, email
        name_line = next(line for line in code.splitlines() if "'name'" in line)
        assert "collation='Latin1_General_100_CS_AS_SC'" in name_line, name_line


def test_literal_columns_get_the_same_collations() -> None:
    literal = column_type(Literal["a", "bcd"], None)
    assert str(literal.compile(dialect=mssql.dialect())) == "NVARCHAR(3) COLLATE Latin1_General_100_CS_AS_SC"
    assert str(literal.compile(dialect=mysql.dialect())) == "VARCHAR(3) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"


def test_column_type_delegates_to_string_type() -> None:
    for length in (None, 25):
        mine = column_type(str, length)
        theirs = string_type(max_length=length, indexed=False, model="M", field="f")
        for dialect in (mssql.dialect(), mysql.dialect(), postgresql.dialect()):
            assert str(mine.compile(dialect=dialect)) == str(theirs.compile(dialect=dialect))


def test_indexed_str_over_the_key_limit_is_refused() -> None:
    with pytest.raises(ConfigurationError) as excinfo:

        class PortableLongKey(Model):
            code: str = field(unique=True, max_length=769)

            class Meta:
                global_model = True

    message = str(excinfo.value)
    assert "PortableLongKey.code" in message and "768" in message
    assert "PortableLongKey" not in registry.models
    assert isinstance(string_type(max_length=768, indexed=True, model="M", field="f"), String)
    assert isinstance(string_type(max_length=5000, indexed=False, model="M", field="f"), String)


def test_server_timestamp_defaults_are_utc_per_dialect() -> None:
    default = server_utc_now()
    assert str(default.compile(dialect=mysql.dialect())) == "UTC_TIMESTAMP(6)"
    assert str(default.compile(dialect=mysql.dialect(is_mariadb=True))) == "UTC_TIMESTAMP(6)"
    assert str(default.compile(dialect=mssql.dialect())) == "SYSUTCDATETIME()"
    for dialect in (postgresql.dialect(), sqlite.dialect(), oracle.dialect()):
        assert str(default.compile(dialect=dialect)) == str(sa.func.now().compile(dialect=dialect))
    registry.configure(features=ALL)
    created = registry.metadata.tables["users"].c["created_at"]
    assert isinstance(created.server_default.arg, type(default))  # pyright: ignore[reportUnknownMemberType, reportOptionalMemberAccess, reportAttributeAccessIssue]


async def test_audit_error_is_truncated_to_its_column(database: Database) -> None:
    from bast.audit import AuditEntry, record

    await record(
        ctx_actor=system("t"),
        organization_id=None,
        action="x",
        via="test",
        record_id=None,
        inputs={},
        outcome="failed",
        error="pkg." + "E" * 400,
    )
    async with context(actor=system("t"), org=None):
        [entry] = await AuditEntry.where(action="x").get()
        assert entry.error == ("pkg." + "E" * 400)[:200]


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


def _ctx(dialect: str) -> Any:
    return SimpleNamespace(dialect=SimpleNamespace(name=dialect))


def test_compare_type_reports_postgres_timestamp_without_time_zone() -> None:
    reflected = postgresql.TIMESTAMP(timezone=False)
    assert compare_type(_ctx("postgresql"), None, None, reflected, UTCDateTime()) is not False
    assert compare_type(_ctx("postgresql"), None, None, postgresql.TIMESTAMP(timezone=True), UTCDateTime()) is False


def test_compare_type_reports_seconds_only_mysql_datetime() -> None:
    assert compare_type(_ctx("mysql"), None, None, mysql.DATETIME(), UTCDateTime()) is True
    assert compare_type(_ctx("mysql"), None, None, mysql.DATETIME(fsp=3), UTCDateTime()) is True
    assert compare_type(_ctx("mysql"), None, None, mysql.DATETIME(fsp=6), UTCDateTime()) is False


def test_compare_type_accepts_datetime2_as_reflected() -> None:
    assert compare_type(_ctx("mssql"), None, None, mssql.DATETIME2(), UTCDateTime()) is False
    assert compare_type(_ctx("mssql"), None, None, mssql.DATETIME2(7), UTCDateTime()) is False
    assert compare_type(_ctx("mssql"), None, None, mssql.DATETIME2(3), UTCDateTime()) is True
    assert compare_type(_ctx("mssql"), None, None, sa.DateTime(), UTCDateTime()) is True


def test_compare_metadata_with_the_callback_reports_real_changes_only() -> None:
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    engine = sa.create_engine("sqlite://")
    old = sa.MetaData()
    sa.Table(
        "t", old, sa.Column("a", String(50)), sa.Column("b", sa.Integer()), sa.Column("c", String()), sa.Column("d", String(10))
    )
    old.create_all(engine)
    new = sa.MetaData()
    sa.Table(
        "t", new, sa.Column("a", String(100)), sa.Column("b", sa.BigInteger()), sa.Column("c", Text()), sa.Column("d", String(10))
    )
    with engine.connect() as connection:
        context_ = MigrationContext.configure(connection, opts={"compare_type": compare_type})
        diffs = compare_metadata(context_, new)
    changed = {entry[0][3] for entry in diffs if entry and entry[0][0] == "modify_type"}
    assert changed == {"a", "b"}


def _declare_unique(name: str, length: int, *, tenant: bool) -> type[Model]:
    namespace: dict[str, Any] = {"__annotations__": {"code": str}, "code": field(unique=True, max_length=length)}
    if not tenant:
        namespace["Meta"] = type("Meta", (), {"global_model": True})
    return type(name, (Model,), namespace)


@pytest.mark.parametrize(("length", "accepted"), [(766, True), (767, False), (768, False)])
def test_tenant_unique_str_leaves_room_for_the_organization_column(length: int, accepted: bool) -> None:
    """A tenant model's unique field is keyed with organization_id (8 bytes): 8 + 4 x 767 > 3072."""
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        if accepted:
            _declare_unique("TenantKeyed", length, tenant=True)
            return
        with pytest.raises(ConfigurationError) as excinfo:
            _declare_unique("TenantKeyed", length, tenant=True)
        assert "TenantKeyed.code" in str(excinfo.value) and "766" in str(excinfo.value)
        assert "TenantKeyed" not in registry.models


@pytest.mark.parametrize(("length", "accepted"), [(768, True), (769, False)])
def test_global_unique_str_may_use_the_whole_key_limit(length: int, accepted: bool) -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        if accepted:
            _declare_unique("GlobalKeyed", length, tenant=False)
            return
        with pytest.raises(ConfigurationError, match="768"):
            _declare_unique("GlobalKeyed", length, tenant=False)


async def test_builtin_unique_keys_behave_identically(database: Database) -> None:
    """`User.email` and `Organization.slug`: an exact duplicate is refused. A different case is a different slug; a
    mixed-case email is refused outright (`ck_users_email_lower`)."""
    async with context(actor=system("t"), org=None) as ctx:
        ctx.session.add(Organization(name="Acme", slug="acme"))
        ctx.session.add(User(email="dup@example.com", password_hash="x", name="A"))
    for build in (
        lambda: User(email="dup@example.com", password_hash="y", name="B"),
        lambda: Organization(name="Other", slug="acme"),
    ):
        with pytest.raises(InvalidInput) as duplicate:
            async with context(actor=system("t"), org=None) as ctx:
                ctx.session.add(build())
        assert duplicate.value.database is not None and duplicate.value.database.error == "IntegrityError"
    with pytest.raises(InvalidInput, match="conflicts") as refused:  # MySQL and MariaDB raise a CHECK violation as an OperationalError
        async with context(actor=system("t"), org=None) as ctx:
            ctx.session.add(User(email="Dup@example.com", password_hash="z", name="C"))
    assert refused.value.database is not None
    assert refused.value.database.error in ("IntegrityError", "OperationalError"), refused.value.database
    async with context(actor=system("t"), org=None) as ctx:
        ctx.session.add(Organization(name="Upper", slug="ACME"))
    async with context(actor=system("t"), org=None):
        assert [u.name for u in await User.where(email="dup@example.com").get()] == ["A"]
        assert [u.name for u in await User.where(email="Dup@example.com").get()] == []
        assert [o.name for o in await Organization.where(slug="ACME").get()] == ["Upper"]
