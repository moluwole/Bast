"""The search tables and their full-text DDL per database.

The database-backed tests run on whatever `TEST_DATABASE_URL` names (SQLite by default)."""

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from bast import Bast, Settings
from bast._dialects import MYSQL_FAMILY
from bast.database import Database
from bast.database.dialect import dialect_name
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.search import sql
from bast.search.config import LANGUAGES
from bast.search.sql import check_full_text, ddl, language_settings
from bast.search.tables import create_search_tables, drop_search_tables, entries, state

DIALECTS = ("postgresql", "mysql", "mariadb", "mssql", "sqlite")

MATCH_QUERIES = {
    "postgresql": "SELECT id FROM search_entries WHERE document @@ plainto_tsquery('english', :q)",
    "mysql": "SELECT id FROM search_entries WHERE MATCH (text_all) AGAINST (:q IN BOOLEAN MODE)",
    "mariadb": "SELECT id FROM search_entries WHERE MATCH (text_all) AGAINST (:q IN BOOLEAN MODE)",
    "mssql": "SELECT id FROM search_entries WHERE CONTAINS(text_all, :q)",
    "sqlite": "SELECT rowid FROM search_entries_fts WHERE search_entries_fts MATCH :q",
}
"""The least each database needs to find an entry by a word (Task 4 builds the real queries)."""


async def full_text_installed(conn: AsyncConnection) -> bool:
    return await conn.scalar(text("SELECT FULLTEXTSERVICEPROPERTY('IsFullTextInstalled')")) == 1


@pytest.fixture
async def engine(database: Database) -> AsyncIterator[AsyncEngine]:
    """The test database with the search tables (English), dropped afterwards."""
    engine = database.engine
    async with engine.connect() as conn:
        if dialect_name(conn) == "mssql" and not await full_text_installed(conn):
            pytest.skip("SQL Server's Full-Text Search component is not installed here")
        await create_search_tables(conn, "english")
        await conn.commit()
    try:
        yield engine
    finally:
        async with engine.connect() as conn:
            await drop_search_tables(conn)
            await conn.commit()


async def insert_entry(engine: AsyncEngine, record_id: int = 1, **texts: str) -> int:
    """One entry with `texts`, committed (MySQL's and SQL Server's full-text indexes see only committed rows)."""
    async with engine.begin() as conn:
        result = await conn.execute(entries.insert().values(model="Contract", record_id=record_id, **texts))
        key = result.inserted_primary_key
        assert key is not None
        entry_id = int(key[0])
        if dialect_name(conn) in {*MYSQL_FAMILY, "mssql"}:  # the indexer writes text_all (Task 5)
            joined = "\n".join(texts.get(f"text_{n}") or "" for n in range(1, 5))
            await conn.execute(text("UPDATE search_entries SET text_all = :t WHERE id = :id"), {"t": joined, "id": entry_id})
    return entry_id


async def matches(engine: AsyncEngine, word: str) -> list[int]:
    async with engine.connect() as conn:
        dialect = dialect_name(conn)
        if dialect == "mssql":  # SQL Server fills its full-text index in the background, after commit
            await _wait_for_population(conn)
        rows = await conn.execute(text(MATCH_QUERIES[dialect]), {"q": word})
        return [row[0] for row in rows]


async def _wait_for_population(conn: AsyncConnection) -> None:
    for _ in range(100):
        await asyncio.sleep(0.1)  # change tracking starts after the commit; idle (0) is not yet "done" before it
        if await conn.scalar(text("SELECT FULLTEXTCATALOGPROPERTY('bast_search', 'PopulateStatus')")) == 0:
            return
    raise AssertionError("SQL Server's full-text index was not filled within 10 seconds")


async def test_create_search_tables_round_trip(engine: AsyncEngine) -> None:
    entry_id = await insert_entry(engine, text_1="Late payment", text_2="A fee is charged for late payment")
    await insert_entry(engine, 2, text_1="Unrelated", text_2="Nothing to see")
    assert await matches(engine, "fee") == [entry_id]
    async with engine.begin() as conn:
        await conn.execute(state.insert().values(key="fingerprint:Contract", value="abc"))
        assert await conn.scalar(select(state.c.value).where(state.c.key == "fingerprint:Contract")) == "abc"


async def test_sqlite_triggers_keep_the_index_in_step(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        if dialect_name(conn) != "sqlite":
            pytest.skip("SQLite's FTS5 table is kept by triggers; the other databases index the table itself")
    entry_id = await insert_entry(engine, text_1="fee")
    async with engine.begin() as conn:
        await conn.execute(entries.update().where(entries.c.id == entry_id).values(text_1="penalty"))
    assert await matches(engine, "fee") == []
    assert await matches(engine, "penalty") == [entry_id]
    async with engine.begin() as conn:
        await conn.execute(entries.delete().where(entries.c.id == entry_id))
    assert await matches(engine, "penalty") == []


async def test_mysql_text_is_case_insensitive(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        if dialect_name(conn) not in MYSQL_FAMILY:
            pytest.skip("only MySQL and MariaDB need a case-insensitive collation for search")
    entry_id = await insert_entry(engine, text_1="Fee")
    async with engine.connect() as conn:
        assert await conn.scalar(select(entries.c.id).where(entries.c.text_1 == "fee")) == entry_id
    assert await matches(engine, "fee") == [entry_id]


def distinct_words(prefix: str) -> str:
    """1 MiB of characters, every word different (as in logs, IDs or code), some outside the BMP."""
    return "".join(f"{prefix}{i:07d} Ü😀 " for i in range(1 << 17))[: 1 << 20]


def costliest_text() -> str:
    """1 MiB of the text that makes PostgreSQL's tsvector largest (`sql.PG_INDEXED_CHARS`): distinct
    one-character words of 4-byte letters, in hyphenated pairs."""
    letters = [chr(0x20000 + i) for i in range(1 << 19)]
    return "".join(f"{letters[i]}-{letters[i + 1]} " for i in range(0, len(letters), 2))[: 1 << 20]


async def test_long_text_is_stored_whole(engine: AsyncEngine) -> None:
    body = distinct_words("w")
    entry_id = await insert_entry(engine, text_2=body)
    async with engine.connect() as conn:
        stored = await conn.scalar(select(entries.c.text_2).where(entries.c.id == entry_id))
    assert stored == body
    assert await matches(engine, "w0000001") == [entry_id]


async def test_long_text_in_every_class_never_fails_the_write(engine: AsyncEngine) -> None:
    texts = {"text_1": costliest_text(), **{f"text_{n}": distinct_words(f"c{n}x") for n in (2, 3, 4)}}
    entry_id = await insert_entry(engine, 1, **texts)
    async with engine.begin() as conn:  # rewriting it re-indexes it (SQLite's trigger, PostgreSQL's column)
        await conn.execute(entries.update().where(entries.c.id == entry_id).values(text_4=costliest_text()))
        stored = (await conn.execute(select(*(entries.c[name] for name in texts)).where(entries.c.id == entry_id))).one()
    assert list(stored) == [texts["text_1"], texts["text_2"], texts["text_3"], costliest_text()]


def on(dialect: str) -> Callable[[object], str]:
    """A stand-in for `dialect_name` that says every connection is on `dialect`."""
    return lambda bind: dialect


class FakeSession:
    def __init__(self, installed: object) -> None:
        self.installed = installed
        self.statements: list[str] = []

    async def scalar(self, statement: Any) -> object:
        self.statements.append(str(statement))
        return self.installed


async def test_mssql_refuses_without_full_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sql, "dialect_name", on("mssql"))
    session = FakeSession(0)
    with pytest.raises(ConfigurationError) as raised:
        await check_full_text(session)  # pyright: ignore[reportArgumentType]
    assert str(raised.value) == (
        "SQL Server's Full-Text Search component is not installed: install mssql-server-fts (Linux) or the "
        "Full-Text feature; Azure SQL has it"
    )
    assert "FULLTEXTSERVICEPROPERTY('IsFullTextInstalled')" in session.statements[0]
    await check_full_text(FakeSession(1))  # pyright: ignore[reportArgumentType]


async def test_full_text_check_is_a_no_op_off_sql_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sql, "dialect_name", on("postgresql"))
    session = FakeSession(0)
    await check_full_text(session)  # pyright: ignore[reportArgumentType]
    assert session.statements == []


async def test_startup_runs_the_full_text_check(fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[object] = []

    async def record(session: object) -> None:
        checked.append(session)

    monkeypatch.setattr(sql, "check_full_text", record)
    monkeypatch.setattr(sql, "dialect_name", on("mssql"))
    Bast(features=["database", "search"], settings=Settings(database_url="sqlite+aiosqlite://"))
    for lifespan in get_hooks().lifespans:
        async with lifespan():
            pass
    assert len(checked) == 1


async def test_memory_backend_has_no_full_text_check(fresh_process: None) -> None:
    Bast(features=["database", "search"], settings=Settings(database_url="sqlite+aiosqlite://", search_backend="memory"))
    assert get_hooks().lifespans == ()


def test_ddl_plan_names_language() -> None:
    expected = {"postgresql": "'english'", "mssql": "1033", "sqlite": "porter"}
    for dialect in DIALECTS:
        plan = ddl(dialect, "english")
        statements = " ".join([*plan.transactional, *plan.outside_transaction])
        assert plan.transactional or plan.outside_transaction, dialect
        if dialect in expected:
            assert expected[dialect] in statements, dialect
    assert "utf8mb4_0900_ai_ci" in " ".join(ddl("mysql", "english").transactional)
    assert "utf8mb4_unicode_520_ci" in " ".join(ddl("mariadb", "english").transactional)
    assert ddl("mssql", "english").transactional  # text_all is added in the transaction
    assert any("CATALOG" in s for s in ddl("mssql", "english").outside_transaction)
    assert all(not ddl(d, "english").outside_transaction for d in DIALECTS if d != "mssql")


def test_ddl_refuses_an_unsupported_database() -> None:
    with pytest.raises(ConfigurationError, match="oracle"):
        ddl("oracle", "english")


def test_language_settings() -> None:
    assert language_settings("english", "postgresql") == sql.LanguageSettings("english", 1033, "porter unicode61")
    assert language_settings("simple", "sqlite") == sql.LanguageSettings("simple", 0, "unicode61")
    assert language_settings("german", "mssql") == sql.LanguageSettings("german", 1031, "unicode61")
    for language in LANGUAGES:
        assert language_settings(language, "postgresql").pg_config == language
    with pytest.raises(ConfigurationError, match="klingon"):
        language_settings("klingon", "postgresql")
