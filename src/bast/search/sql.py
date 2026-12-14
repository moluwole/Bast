"""The one place search branches on the database: each database's full-text DDL, its language settings and
its startup check. (The match and rank SQL arrives alongside, in the same place.)

What each database gets, on top of the portable `bast.search.tables`:

- PostgreSQL: a generated `document` tsvector (the four text classes weighted A to D, in the language's
  text-search configuration, each up to `PG_INDEXED_CHARS`) and a GIN index on it.
- MySQL and MariaDB: a `text_all` LONGTEXT column (the four classes joined, written by the indexer), and an
  InnoDB `FULLTEXT` index on it and on each class. The text columns use a case- and accent-insensitive
  collation, unlike Bast's other strings, so search is case-insensitive there as everywhere else.
- SQL Server: a `text_all` NVARCHAR(MAX) column, a full-text catalog `bast_search` and a full-text index on
  `text_all` and each class in the language's word breaker, with change tracking auto. The catalog and
  index cannot be created in a transaction (`DdlPlan.outside_transaction`), and need the server's Full-Text
  Search component (`check_full_text`).
- SQLite: an FTS5 external-content table, `search_entries_fts`, kept in step by triggers, with the `porter`
  stemmer for English and `unicode61` for every other language.
"""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from bast._dialects import MYSQL_FAMILY
from bast.database.dialect import dialect_name
from bast.errors import ConfigurationError
from bast.search.config import LANGUAGES

TABLE: Final = "search_entries"
PRIMARY_KEY: Final = "pk_search_entries"
"""The primary key's name: SQL Server's full-text index is keyed on it."""
TEXT_COLUMNS: Final = ("text_1", "text_2", "text_3", "text_4")
CATALOG: Final = "bast_search"
FTS_TABLE: Final = "search_entries_fts"

TEXT_COLLATIONS: Final[dict[str, str]] = {"mysql": "utf8mb4_0900_ai_ci", "mariadb": "utf8mb4_unicode_520_ci"}
"""The case- and accent-insensitive collation of the search text columns on MySQL and MariaDB."""

_PG_WEIGHTS: Final = ("A", "B", "C", "D")

PG_INDEXED_CHARS: Final = 20_000
"""How much of each text class PostgreSQL indexes: the first 20,000 characters (the column keeps all of it).

A tsvector holds at most 1 MB, and `document` is a generated column, so a longer one would make the whole
write fail. Measured on PostgreSQL 16, the costliest text is distinct one-character words of 4-byte letters
joined in hyphenated pairs (`𠀀-𠀁 𠀂-𠀃 ...`, each pair giving three lexemes): 10.5 bytes of tsvector per
character. Four classes of 20,000 such characters make 840,000 bytes, leaving a fifth of the limit spare;
ordinary text costs 1.5 to 3.5 bytes a character."""

_MSSQL_LCIDS: Final[dict[str, int]] = {
    "english": 1033, "simple": 0, "danish": 1030, "dutch": 1043, "finnish": 0, "french": 1036, "german": 1031,
    "hungarian": 0, "italian": 1040, "norwegian": 1044, "portuguese": 2070, "romanian": 1048, "russian": 1049,
    "spanish": 3082, "swedish": 1053, "turkish": 1055,
}
"""SQL Server's word breaker per language (`sys.fulltext_languages`); 0 is its neutral breaker (no stemming),
for `simple` and for the languages it has no word breaker for."""

FULL_TEXT_MISSING: Final = (
    "SQL Server's Full-Text Search component is not installed: install mssql-server-fts (Linux) or the "
    "Full-Text feature; Azure SQL has it"
)


@dataclass(frozen=True)
class LanguageSettings:
    """What one search language means to each database that stems."""

    pg_config: str
    """PostgreSQL's text-search configuration."""
    mssql_lcid: int
    """SQL Server's word-breaker language (an LCID; 0 is neutral)."""
    sqlite_tokenizer: str
    """SQLite's FTS5 tokenizer."""


@dataclass(frozen=True)
class DdlPlan:
    """The full-text DDL a database needs after `metadata.create_all`, and before `metadata.drop_all`."""

    transactional: list[str] = field(default_factory=list[str])
    """Run in the same transaction as `create_all`."""
    outside_transaction: list[str] = field(default_factory=list[str])
    """Run after that transaction commits, each statement in autocommit (SQL Server's full-text DDL)."""
    drop: list[str] = field(default_factory=list[str])
    """Run before `drop_all`; in autocommit when there are `outside_transaction` statements (SQL Server)."""


def language_settings(language: str, dialect: str) -> LanguageSettings:
    """The settings for `language` (one of `bast.search.config.LANGUAGES`) on `dialect`, or `ConfigurationError`."""
    if language not in LANGUAGES:
        raise ConfigurationError(
            f"search language {language!r} on {dialect} is not one of {', '.join(LANGUAGES)}"
        )
    tokenizer = "porter unicode61" if language == "english" else "unicode61"
    return LanguageSettings(pg_config=language, mssql_lcid=_MSSQL_LCIDS[language], sqlite_tokenizer=tokenizer)


def _postgres(settings: LanguageSettings) -> DdlPlan:
    weighted = " || ".join(
        f"setweight(to_tsvector('{settings.pg_config}'::regconfig, left(coalesce({column}, ''), {PG_INDEXED_CHARS})), '{weight}')"
        for column, weight in zip(TEXT_COLUMNS, _PG_WEIGHTS, strict=True)
    )
    return DdlPlan(
        transactional=[
            f"ALTER TABLE {TABLE} ADD COLUMN document tsvector GENERATED ALWAYS AS ({weighted}) STORED",
            f"CREATE INDEX ix_{TABLE}_document ON {TABLE} USING GIN (document)",
        ]
    )


def _mysql(dialect: str) -> DdlPlan:
    return DdlPlan(
        transactional=[
            f"ALTER TABLE {TABLE} ADD COLUMN text_all LONGTEXT CHARACTER SET utf8mb4 COLLATE {TEXT_COLLATIONS[dialect]} NULL",
            # InnoDB builds one FULLTEXT index per statement.
            *(f"CREATE FULLTEXT INDEX ix_{TABLE}_{column}_ft ON {TABLE} ({column})" for column in ("text_all", *TEXT_COLUMNS)),
        ]
    )


def _mssql(settings: LanguageSettings) -> DdlPlan:
    columns = ", ".join(f"{column} LANGUAGE {settings.mssql_lcid}" for column in ("text_all", *TEXT_COLUMNS))
    return DdlPlan(
        transactional=[f"ALTER TABLE {TABLE} ADD text_all NVARCHAR(MAX) NULL"],
        outside_transaction=[
            f"CREATE FULLTEXT CATALOG {CATALOG}",
            f"CREATE FULLTEXT INDEX ON {TABLE} ({columns}) KEY INDEX {PRIMARY_KEY} ON {CATALOG} WITH CHANGE_TRACKING AUTO",
        ],
        drop=[
            f"IF EXISTS (SELECT 1 FROM sys.fulltext_indexes WHERE object_id = OBJECT_ID('{TABLE}')) DROP FULLTEXT INDEX ON {TABLE}",
            f"IF EXISTS (SELECT 1 FROM sys.fulltext_catalogs WHERE name = '{CATALOG}') DROP FULLTEXT CATALOG {CATALOG}",
        ],
    )


def _sqlite(settings: LanguageSettings) -> DdlPlan:
    columns = ", ".join(TEXT_COLUMNS)
    new = ", ".join(f"new.{column}" for column in TEXT_COLUMNS)
    old = ", ".join(f"old.{column}" for column in TEXT_COLUMNS)
    insert = f"INSERT INTO {FTS_TABLE}(rowid, {columns}) VALUES (new.id, {new});"
    remove = f"INSERT INTO {FTS_TABLE}({FTS_TABLE}, rowid, {columns}) VALUES ('delete', old.id, {old});"
    return DdlPlan(
        transactional=[
            f"CREATE VIRTUAL TABLE {FTS_TABLE} USING fts5({columns}, content='{TABLE}', content_rowid='id', "
            f"tokenize='{settings.sqlite_tokenizer}')",
            f"CREATE TRIGGER {TABLE}_ai AFTER INSERT ON {TABLE} BEGIN {insert} END",
            f"CREATE TRIGGER {TABLE}_ad AFTER DELETE ON {TABLE} BEGIN {remove} END",
            f"CREATE TRIGGER {TABLE}_au AFTER UPDATE ON {TABLE} BEGIN {remove} {insert} END",
        ],
        drop=[
            *(f"DROP TRIGGER IF EXISTS {TABLE}_{suffix}" for suffix in ("ai", "ad", "au")),
            f"DROP TABLE IF EXISTS {FTS_TABLE}",
        ],
    )


def ddl(dialect: str, language: str) -> DdlPlan:
    """The full-text DDL for `dialect` (`postgresql`, `mysql`, `mariadb`, `mssql` or `sqlite`) in `language`."""
    settings = language_settings(language, dialect)
    if dialect == "postgresql":
        return _postgres(settings)
    if dialect in MYSQL_FAMILY:
        return _mysql(dialect)
    if dialect == "mssql":
        return _mssql(settings)
    if dialect == "sqlite":
        return _sqlite(settings)
    raise ConfigurationError(
        f"the search feature's database backend does not support {dialect}: use PostgreSQL, MySQL, MariaDB, "
        "SQL Server or SQLite, or the memory backend"
    )


async def check_full_text(session: AsyncSession | AsyncConnection) -> None:
    """On SQL Server, refuse (`ConfigurationError`) without the Full-Text Search component; elsewhere nothing."""
    if dialect_name(session) != "mssql":
        return
    if await session.scalar(text("SELECT FULLTEXTSERVICEPROPERTY('IsFullTextInstalled')")) != 1:
        raise ConfigurationError(FULL_TEXT_MISSING)


def startup_checks(engine: Callable[[], AsyncEngine]) -> Callable[[], AbstractAsyncContextManager[None]]:
    """The `hooks.lifespans` entry that checks the database can search when the app starts (connecting only
    on a database that needs a check). `engine` is read when the app starts."""

    @asynccontextmanager
    async def lifespan() -> AsyncGenerator[None]:
        bind = engine()
        if dialect_name(bind) == "mssql":
            async with bind.connect() as conn:
                await check_full_text(conn)
        yield

    return lifespan

