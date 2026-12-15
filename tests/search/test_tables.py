"""The search tables and their full-text DDL per database.

The database-backed tests run on whatever `TEST_DATABASE_URL` names (SQLite by default)."""

from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from bast import Bast, Settings
from bast._dialects import MYSQL_FAMILY
from bast.database.dialect import dialect_name
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.search import sql
from bast.search import state as search_state
from bast.search.config import LANGUAGES
from bast.search.sql import check_full_text, ddl, language_settings
from bast.search.tables import entries, state
from bast.testing.database import wait_for_full_text
from tests.search.conftest import SECRET
from tests.support.search_db import insert_entry

DIALECTS = ("postgresql", "mysql", "mariadb", "mssql", "sqlite")

MATCH_QUERIES = {
    "postgresql": "SELECT id FROM search_entries WHERE document @@ plainto_tsquery('english', :q)",
    "mysql": "SELECT id FROM search_entries WHERE MATCH (text_all) AGAINST (:q IN BOOLEAN MODE)",
    "mariadb": "SELECT id FROM search_entries WHERE MATCH (text_all) AGAINST (:q IN BOOLEAN MODE)",
    "mssql": "SELECT id FROM search_entries WHERE CONTAINS(text_all, :q)",
    "sqlite": "SELECT rowid FROM search_entries_fts WHERE search_entries_fts MATCH :q",
}
"""The least each database needs to find an entry by a word (Task 4 builds the real queries)."""


async def matches(engine: AsyncEngine, word: str) -> list[int]:
    async with engine.connect() as conn:
        dialect = dialect_name(conn)
        await wait_for_full_text(conn)
        rows = await conn.execute(text(MATCH_QUERIES[dialect]), {"q": word})
        return [row[0] for row in rows]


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

    async def nothing(conn: object) -> None:
        pass

    monkeypatch.setattr(sql, "check_full_text", record)
    monkeypatch.setattr(sql, "check_search_tables", nothing)  # no search tables here (tests/search/test_reindex.py)
    monkeypatch.setattr(search_state, "warn_changed", nothing)
    monkeypatch.setattr(sql, "dialect_name", on("mssql"))
    Bast(features=["database", "search"], settings=Settings(database_url="sqlite+aiosqlite://"))
    for lifespan in get_hooks().lifespans:
        async with lifespan():
            pass
    assert len(checked) == 1


async def test_memory_backend_has_no_full_text_check(fresh_process: None) -> None:
    memory = Settings(database_url="sqlite+aiosqlite://", search_backend="memory", app_key=SECRET)
    Bast(features=["database", "search"], settings=memory)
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
    # No stoplist: with one, a noise word in an AND condition makes SQL Server return no rows.
    assert any("STOPLIST = OFF" in s for s in ddl("mssql", "english").outside_transaction)
    assert all(not ddl(d, "english").outside_transaction for d in DIALECTS if d != "mssql")


def test_ddl_guards_the_catalog_and_updates_fts_on_text_only() -> None:
    """A second `CREATE FULLTEXT CATALOG` (a language revision, a catalog left behind) is no error, and SQLite's
    update trigger fires only when a text column changes."""
    create_catalog = ddl("mssql", "english").outside_transaction[0]
    assert create_catalog.startswith("IF NOT EXISTS (SELECT 1 FROM sys.fulltext_catalogs WHERE name = 'bast_search')")
    trigger = next(s for s in ddl("sqlite", "english").transactional if "search_entries_au" in s)
    assert "AFTER UPDATE OF text_1, text_2, text_3, text_4 ON search_entries" in trigger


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


async def test_mssql_word_breakers_are_the_servers_own(engine: AsyncEngine) -> None:
    """Every language's LCID is a word breaker the server has (`sys.fulltext_languages`), and the languages given
    the neutral breaker (0) really have none of their own: Finnish (1035) and Hungarian (1038)."""
    async with engine.connect() as conn:
        if dialect_name(conn) != "mssql":
            pytest.skip("only SQL Server names its word breakers by LCID")
        available = {int(lcid) for lcid in (await conn.scalars(text("SELECT lcid FROM sys.fulltext_languages"))).all()}
    assert 0 in available
    for language in LANGUAGES:
        assert language_settings(language, "mssql").mssql_lcid in available, language
    assert {1035, 1038}.isdisjoint(available)
    neutral = {language for language in LANGUAGES if language_settings(language, "mssql").mssql_lcid == 0}
    assert neutral == {"simple", "finnish", "hungarian"}


async def test_two_writers_of_one_state_key_both_succeed(engine: AsyncEngine) -> None:
    """Minor 13: two reindexes finishing together each save the fingerprint. The second writer, waiting on the
    first's uncommitted row, then sets it too, instead of failing on the key; the last to commit wins."""
    import asyncio

    async with engine.connect() as first, engine.connect() as second:
        await sql.write_state(first, {"fingerprint:Race": "one"})
        racing = asyncio.create_task(sql.write_state(second, {"fingerprint:Race": "two"}))
        await asyncio.sleep(0.3)  # the second writer now waits on the first's row (SQLite: on its write lock)
        await first.commit()
        await asyncio.wait_for(racing, timeout=30)
        await second.commit()
    async with engine.connect() as conn:
        assert await sql.read_state(conn, "fingerprint:Race") == {"fingerprint:Race": "two"}
        await sql.write_state(conn, {"fingerprint:Race": "three"})  # an existing key is replaced
        assert await sql.read_state(conn, "fingerprint:Race") == {"fingerprint:Race": "three"}


async def test_two_writers_of_an_absent_state_key_never_deadlock(engine: AsyncEngine) -> None:
    """Minor 13, the both-absent race: two writers set one key no row holds yet, each holding its transaction open
    after its first statement until the other has run its own (or 2 s have passed: a writer the database makes
    wait never gets there). Whatever statements `write_state` uses, they overlap. On MySQL and MariaDB
    (REPEATABLE READ) an UPDATE that finds no row takes a gap lock, so an update then an insert by each writer
    deadlocks (1213); the upsert they use instead makes the second writer wait for the first's row. Both writers
    must succeed on every database, the last to commit winning."""
    import asyncio

    first_ran = asyncio.Barrier(2)

    class OverlappingWriter:
        """`conn`, waiting for the other writer after its first statement."""

        def __init__(self, conn: Any) -> None:
            self._conn = conn
            self._statements = 0

        def __getattr__(self, name: str) -> Any:
            return getattr(self._conn, name)

        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            result = await self._conn.execute(*args, **kwargs)
            self._statements += 1
            if self._statements == 1:
                try:
                    await asyncio.wait_for(first_ran.wait(), timeout=2)
                except TimeoutError:
                    pass
            return result

    async def write(conn: Any, value: str) -> None:
        await sql.write_state(OverlappingWriter(conn), {"fingerprint:Absent": value})  # pyright: ignore[reportArgumentType]
        await conn.commit()

    async with engine.connect() as first, engine.connect() as second:
        await asyncio.wait_for(asyncio.gather(write(first, "one"), write(second, "two")), timeout=60)
    async with engine.connect() as conn:
        assert (await sql.read_state(conn, "fingerprint:Absent"))["fingerprint:Absent"] in ("one", "two")
