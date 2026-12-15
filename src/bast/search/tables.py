"""The tables the search feature owns: `search_entries` (one row per entry: a record's text, by weight class)
and `search_state` (what the search feature remembers, such as each model's declaration fingerprint).

They are plain SQLAlchemy tables on their own `MetaData`, not models, so autogenerate never sees them;
`panther search:migration` writes them, with each database's full-text DDL (`bast.search.sql.ddl`), into the
app's migrations. `create_search_tables` and `drop_search_tables` do the same directly (the tests use them)."""

from typing import Final

from sqlalchemy import Column, Index, Integer, MetaData, PrimaryKeyConstraint, Table, Text, UniqueConstraint, text
from sqlalchemy.dialects import mssql, mysql
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.types import TypeEngine

from bast.database.dialect import dialect_name
from bast.models.fields import ID_TYPE, string_type
from bast.search.sql import PRIMARY_KEY, TABLE, TEXT_COLLATIONS, TEXT_COLUMNS, ddl


def _search_text() -> TypeEngine[str]:
    """Text of any length (a 1 MB body is stored whole): TEXT on PostgreSQL and SQLite, LONGTEXT in a case- and
    accent-insensitive collation on MySQL and MariaDB, NVARCHAR(MAX) on SQL Server."""
    base: TypeEngine[str] = Text()
    for dialect, collation in TEXT_COLLATIONS.items():
        base = base.with_variant(mysql.LONGTEXT(charset="utf8mb4", collation=collation), dialect)
    return base.with_variant(mssql.NVARCHAR(None), "mssql")


def _key(length: int, name: str) -> TypeEngine[str]:
    return string_type(max_length=length, indexed=True, model=TABLE, field=name)


metadata: Final = MetaData()

entries: Final = Table(
    TABLE,
    metadata,
    Column("id", ID_TYPE, autoincrement=True),
    Column("model", _key(100, "model"), nullable=False),
    Column("record_id", ID_TYPE, nullable=False),
    Column("organization_id", ID_TYPE, nullable=True),
    Column("source", _key(100, "source"), nullable=False, default="", server_default=""),
    Column("passage", Integer(), nullable=False, default=0, server_default="0"),
    *(Column(name, _search_text(), nullable=True) for name in TEXT_COLUMNS),
    Column("file_version", string_type(max_length=400, indexed=False, model=TABLE, field="file_version"), nullable=True),
    PrimaryKeyConstraint("id", name=PRIMARY_KEY),
    UniqueConstraint("model", "record_id", "source", "passage", name="uq_search_entries_key"),
    Index("ix_search_entries_org_model", "organization_id", "model"),
)
"""One row per entry: `source` is `""` and `passage` 0 for a record's own fields; `text_1` weighs most."""

state: Final = Table(
    "search_state",
    metadata,
    Column("key", _key(200, "key"), primary_key=True),
    Column("value", string_type(max_length=400, indexed=False, model="search_state", field="value"), nullable=False),
)
"""What the search feature remembers between runs, by key."""


async def _autocommit(connection: AsyncConnection, statements: list[str]) -> None:
    """Run `statements` outside any transaction: commit `connection`'s, then use a fresh autocommit connection."""
    await connection.commit()
    async with connection.engine.connect() as fresh:
        autocommit = await fresh.execution_options(isolation_level="AUTOCOMMIT")
        for statement in statements:
            await autocommit.execute(text(statement))


async def create_search_tables(connection: AsyncConnection, language: str) -> None:
    """Create the search tables and their full-text DDL for `language` on `connection`'s database.

    On SQL Server the full-text catalog and index cannot be created in a transaction: `connection`'s
    transaction is committed first, and they are created on a fresh autocommit connection. Pass a connection
    from `engine.connect()` (not `engine.begin()`, whose transaction this would end), and commit it after."""
    plan = ddl(dialect_name(connection), language)
    await connection.run_sync(metadata.create_all)
    for statement in plan.transactional:
        await connection.execute(text(statement))
    if plan.outside_transaction:
        await _autocommit(connection, plan.outside_transaction)


async def drop_search_tables(connection: AsyncConnection) -> None:
    """Drop the search tables and their full-text DDL (on SQL Server, as `create_search_tables` creates it)."""
    plan = ddl(dialect_name(connection), "english")  # what is dropped does not depend on the language
    if plan.outside_transaction:
        await _autocommit(connection, plan.drop)
    else:
        for statement in plan.drop:
            await connection.execute(text(statement))
    await connection.run_sync(metadata.drop_all)
