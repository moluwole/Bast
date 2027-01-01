"""The one place search branches on the database: each database's full-text DDL, its language settings, its
startup check, and its match and rank SQL (`match_and_rank`).

What each database gets, on top of the portable `bast.search.tables`:

- PostgreSQL: a generated `document` tsvector (the four text classes weighted A to D, in the language's
  text-search configuration, each up to `PG_INDEXED_CHARS`) and a GIN index on it.
- MySQL and MariaDB: a `text_all` LONGTEXT column (the four classes joined, written by the indexer), and an
  InnoDB `FULLTEXT` index on it and on each class. The text columns use a case- and accent-insensitive
  collation, unlike Bast's other strings, so search is case-insensitive there as everywhere else.
- SQL Server: a `text_all` NVARCHAR(MAX) column, a full-text catalog `bast_search` and a full-text index on
  `text_all` and each class in the language's word breaker, with change tracking auto and no stoplist (with
  one, a noise word in a query's `AND` makes it return no rows). The catalog and
  index cannot be created in a transaction (`DdlPlan.outside_transaction`), and need the server's Full-Text
  Search component (`check_full_text`).
- SQLite: an FTS5 external-content table, `search_entries_fts`, kept in step by triggers, with the `porter`
  stemmer for English and `unicode61` for every other language.
"""

import logging
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from functools import reduce
from itertools import product
from typing import Final

from sqlalchemy import (
    NVARCHAR,
    ColumnElement,
    Float,
    FromClause,
    Integer,
    Table,
    case,
    cast,
    column,
    func,
    insert,
    inspect,
    literal,
    literal_column,
    select,
    table,
    text,
    type_coerce,
    update,
)
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from bast._dialects import MYSQL_FAMILY
from bast.database.dialect import dialect_name
from bast.errors import ConfigurationError
from bast.search.config import LANGUAGES
from bast.search.terms import Terms

_logger: Final = logging.getLogger("bast.search")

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
            f"IF NOT EXISTS (SELECT 1 FROM sys.fulltext_catalogs WHERE name = '{CATALOG}') CREATE FULLTEXT CATALOG {CATALOG}",
            f"CREATE FULLTEXT INDEX ON {TABLE} ({columns}) KEY INDEX {PRIMARY_KEY} ON {CATALOG} "
            "WITH (CHANGE_TRACKING = AUTO, STOPLIST = OFF)",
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
            f"CREATE TRIGGER {TABLE}_au AFTER UPDATE OF {columns} ON {TABLE} BEGIN {remove} {insert} END",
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


def language_ddl(dialect: str, language: str) -> DdlPlan:
    """The DDL that moves existing search tables on `dialect` to `language` (a `panther search:migration
    --language` revision), keeping every entry: PostgreSQL's `document` column and its index are made again,
    SQL Server's full-text index is made again in the new word breaker (the catalog stays), SQLite's FTS5 table and
    triggers are made again with the new tokenizer and rebuilt from the entries. MySQL and MariaDB do not stem:
    nothing changes there."""
    plan = ddl(dialect, language)
    if dialect == "postgresql":
        return DdlPlan(
            transactional=[
                f"DROP INDEX IF EXISTS ix_{TABLE}_document",
                f"ALTER TABLE {TABLE} DROP COLUMN IF EXISTS document",
                *plan.transactional,
            ]
        )
    if dialect == "mssql":
        drop_index, _ = plan.drop
        _, create_index = plan.outside_transaction
        return DdlPlan(outside_transaction=[drop_index, create_index])
    if dialect == "sqlite":
        return DdlPlan(transactional=[*plan.drop, *plan.transactional, f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES ('rebuild')"])
    return DdlPlan()


CLASS_WEIGHTS: Final = (1.0, 0.4, 0.2, 0.1)
"""How much a match in each weight class counts, `text_1` first: PostgreSQL's default ratio for A to D."""


@dataclass(frozen=True)
class SearchMatch:
    """The SQL that finds and ranks the entries matching a query, for a `SELECT` from `source`.

    Select from `source` (never from `entries` alone: on SQLite and SQL Server it joins `entries` to the
    full-text results), filter by `where` and order by `score`, higher first. Every term in it is a bound
    parameter."""

    source: FromClause
    """`entries`, or `entries` joined to SQLite's FTS5 table or SQL Server's `CONTAINSTABLE` results."""
    where: ColumnElement[bool]
    """True for the entries that have every word and every phrase."""
    score: ColumnElement[float]
    """How well an entry matches: higher is better, matches in a heavier class count more."""


def _weighted_sum(weights: tuple[float, ...], parts: list[ColumnElement[float]]) -> ColumnElement[float]:
    """`weight_1 * part_1 + ...`, the weights as bound values."""
    terms = [literal(weight) * part for weight, part in zip(weights, parts, strict=True)]
    return reduce(lambda left, right: left + right, terms)


def _quoted(terms: Terms) -> list[str]:
    """Each word and phrase in double quotes (they hold only word characters, so never a quote)."""
    return [f'"{term}"' for term in (*terms.words, *(" ".join(phrase) for phrase in terms.phrases))]


def _postgres_match(entries: Table, terms: Terms, settings: LanguageSettings, weights: tuple[float, ...]) -> SearchMatch:
    config = cast(literal(settings.pg_config), postgresql.REGCONFIG)
    parts: list[ColumnElement[str]] = []
    if terms.words:
        parts.append(func.plainto_tsquery(config, literal(" ".join(terms.words)), type_=postgresql.TSQUERY))
    parts.extend(func.phraseto_tsquery(config, literal(" ".join(phrase)), type_=postgresql.TSQUERY) for phrase in terms.phrases)
    query = reduce(lambda left, right: left.op("&&", return_type=postgresql.TSQUERY)(right), parts)
    document = literal_column(f"{TABLE}.document", postgresql.TSVECTOR)
    # ts_rank_cd takes the weights for D, C, B, A: text_4 first.
    rank_weights = literal(list(reversed(weights)), postgresql.ARRAY(postgresql.REAL))
    return SearchMatch(
        source=entries,
        where=document.bool_op("@@")(query),
        score=func.ts_rank_cd(rank_weights, document, query, type_=Float),
    )


MYSQL_MIN_TOKEN_CHARS: Final = 3
"""InnoDB's `innodb_ft_min_token_size` (MySQL's and MariaDB's default): shorter words are never indexed."""

MYSQL_STOPWORDS: Final = frozenset(
    "a about an are as at be by com de en for from how i in is it la of on or that the this to und was what "
    "when where who will with www".split()
)
"""InnoDB's default stopwords (`INFORMATION_SCHEMA.INNODB_FT_DEFAULT_STOPWORD`, the same on MySQL 8 and
MariaDB 11): never indexed."""


def _mysql_boolean(terms: Terms) -> str:
    """The boolean-mode query: every word and phrase required (`+late +fee +"late fee"`), except a word InnoDB
    never indexes (a stopword, or under 3 characters), which `+` would make match nothing: it is left optional,
    so it never filters, as PostgreSQL drops stopwords. A query of only such words matches nothing."""
    words = (
        word if word.lower() in MYSQL_STOPWORDS or len(word) < MYSQL_MIN_TOKEN_CHARS else f"+{word}"
        for word in terms.words
    )
    return " ".join((*words, *(f"+{phrase}" for phrase in _quoted(Terms((), terms.phrases)))))


def _mysql_match(entries: Table, terms: Terms, weights: tuple[float, ...]) -> SearchMatch:
    against = literal(_mysql_boolean(terms))

    def relevance(name: str) -> ColumnElement[float]:
        found = mysql.match(literal_column(f"{TABLE}.{name}"), against=against).in_boolean_mode()
        return type_coerce(found, Float)

    relevances = [relevance(name) for name in TEXT_COLUMNS]
    # InnoDB scores each FULLTEXT index with its own inverse document frequency (over every model's entries), so a
    # word rarer in bodies than in titles weighs more in `text_2` than in `text_1`, whatever the class weights. The
    # classes that match decide first: the sum of their weights; the weighted relevance only orders entries that
    # match in the same classes, scaled below the smallest step between two such sums.
    matched = _weighted_sum(weights, [case((found > 0, 1.0), else_=0.0) for found in relevances])
    weighted = _weighted_sum(weights, relevances)
    score = matched + literal(_tie_scale(weights)) * (weighted / (weighted + 1.0))
    return SearchMatch(source=entries, where=relevance("text_all") > 0, score=score)


def _tie_scale(weights: tuple[float, ...]) -> float:
    """Nine tenths of the smallest difference between two sums of `weights` (one per set of matching classes)."""
    sums = sorted({sum(weight for weight, on in zip(weights, mask, strict=True) if on) for mask in product((0, 1), repeat=len(weights))})
    return 0.9 * min(b - a for a, b in zip(sums, sums[1:]) if b - a > 1e-12)


MSSQL_CONDITION_CHARS: Final = 1000
"""How long a CONTAINSTABLE search condition may be bound as. CONTAINSTABLE refuses a MAX type (error 4110), and
SQLAlchemy's pyodbc dialect binds a string as MAX when it is unbounded or 2,000 characters or longer; under that,
as `nvarchar` of the value's length. A condition is at most about 430 characters: `q` is at most 200, with at most
32 terms, each quoted and joined by ` AND `."""


def _mssql_match(entries: Table, terms: Terms, weights: tuple[float, ...]) -> SearchMatch:
    quoted = _quoted(terms)

    def containstable(name: str, condition: str, alias: str) -> FromClause:
        # Bounded, or pyodbc binds it as MAX, which CONTAINSTABLE refuses (MSSQL_CONDITION_CHARS).
        found = func.CONTAINSTABLE(literal_column(TABLE), literal_column(name), literal(condition, NVARCHAR(MSSQL_CONDITION_CHARS)))
        return found.table_valued(column("KEY", Integer), column("RANK", Integer)).alias(alias)

    every = containstable("text_all", " AND ".join(quoted), "search_all")
    source = entries.join(every, every.c.KEY == entries.c.id)
    ranks: list[ColumnElement[float]] = []
    for n, name in enumerate(TEXT_COLUMNS, start=1):
        ranked = containstable(name, " OR ".join(quoted), f"search_{n}")
        source = source.outerjoin(ranked, ranked.c.KEY == entries.c.id)
        ranks.append(func.coalesce(ranked.c.RANK, 0, type_=Float))
    return SearchMatch(source=source, where=every.c.KEY.is_not(None), score=_weighted_sum(weights, ranks))


def _sqlite_match(entries: Table, terms: Terms, weights: tuple[float, ...]) -> SearchMatch:
    fts = table(FTS_TABLE, column("rowid", Integer))
    # bm25 is lower for a better match.
    bm25 = func.bm25(literal_column(FTS_TABLE), *(literal(weight, Float) for weight in weights), type_=Float)
    return SearchMatch(
        source=entries.join(fts, fts.c.rowid == entries.c.id),
        where=literal_column(FTS_TABLE).bool_op("MATCH")(literal(" ".join(_quoted(terms)))),
        score=-bm25,
    )


def match_and_rank(
    dialect: str, terms: Terms, language: LanguageSettings, weights: tuple[float, float, float, float] = CLASS_WEIGHTS
) -> SearchMatch:
    """How `dialect` finds the entries with every word and phrase of `terms` (from `parse_terms`), and ranks
    them by `weights` (one per class, `text_1` first). The terms reach the database only as bound values:

    - PostgreSQL: `document @@ plainto_tsquery(words) && phraseto_tsquery(phrase) && ...`, ranked by
      `ts_rank_cd` with the class weights.
    - MySQL and MariaDB: `MATCH(text_all) AGAINST('+w1 +w2 +"p1 p2"' IN BOOLEAN MODE)`, ranked by the summed
      weights of the classes that match, then by the weighted sum of each class's `MATCH ... AGAINST` relevance. A stopword or a word under 3 characters, which InnoDB
      never indexes, is left optional (no `+`), so it never stops a match.
    - SQL Server: `entries` joined to `CONTAINSTABLE(search_entries, text_all, '"w1" AND "p1 p2"')`, ranked by
      the weighted sum of each class's `CONTAINSTABLE` rank for any of the terms (0 for a class without one).
    - SQLite: `search_entries_fts MATCH '"w1" "p1 p2"'`, ranked by FTS5's `bm25` with the class weights.
    """
    from bast.search.tables import entries  # tables imports this module for its names and DDL

    if not terms.words and not terms.phrases:
        raise ValueError("a search needs at least one word or phrase")
    terms = terms.typed()  # each engine folds the words as it folds the stored text
    if dialect == "postgresql":
        return _postgres_match(entries, terms, language, weights)
    if dialect in MYSQL_FAMILY:
        return _mysql_match(entries, terms, weights)
    if dialect == "mssql":
        return _mssql_match(entries, terms, weights)
    if dialect == "sqlite":
        return _sqlite_match(entries, terms, weights)
    raise ConfigurationError(
        f"the search feature's database backend does not support {dialect}: use PostgreSQL, MySQL, MariaDB, "
        "SQL Server or SQLite, or the memory backend"
    )


def text_prefix(dialect: str, text_column: ColumnElement[str], chars: int) -> ColumnElement[str]:
    """The first `chars` characters of `text_column`: `substr` on SQLite (which has no `left`), `left` on the others
    (SQL Server's `left` takes NVARCHAR(MAX), MySQL's and MariaDB's LONGTEXT, PostgreSQL's TEXT)."""
    if dialect == "sqlite":
        return func.substr(text_column, 1, chars, type_=text_column.type)
    return func.left(text_column, chars, type_=text_column.type)


async def check_full_text(session: AsyncSession | AsyncConnection) -> None:
    """On SQL Server, refuse (`ConfigurationError`) without the Full-Text Search component; elsewhere nothing."""
    if dialect_name(session) != "mssql":
        return
    if await session.scalar(text("SELECT FULLTEXTSERVICEPROPERTY('IsFullTextInstalled')")) != 1:
        raise ConfigurationError(FULL_TEXT_MISSING)


TABLES_MISSING: Final = "The search tables are missing: run 'panther search:migration' then 'panther migration:run'"


async def check_search_tables(conn: AsyncConnection) -> None:
    """Refuse (`ConfigurationError`) when the database has no `search_state` table: the search migration has not
    run."""
    from bast.search.tables import state  # tables imports this module for its names and DDL

    if not await conn.run_sync(lambda sync: inspect(sync).has_table(state.name)):
        raise ConfigurationError(TABLES_MISSING)


def startup_checks(engine: Callable[[], AsyncEngine]) -> Callable[[], AbstractAsyncContextManager[None]]:
    """The `hooks.lifespans` entry that checks the database can search when the app starts: SQL Server's
    Full-Text Search component, and the search tables (`check_search_tables`); then it warns about each model whose
    search declaration changed since its entries were built (`bast.search.state.warn_changed`). A database that
    cannot be reached is not refused (a warning is logged), as `Database.check_server` does. `engine` is read when the
    app starts."""

    @asynccontextmanager
    async def lifespan() -> AsyncGenerator[None]:
        from bast.search.state import warn_changed

        try:
            async with engine().connect() as conn:
                await check_full_text(conn)
                await check_search_tables(conn)
                await warn_changed(conn)
        except (DBAPIError, OSError) as error:
            # Unreachable: as for the database's own checks, start anyway (a search then fails until it is up).
            _logger.warning(
                "Could not connect to the database at start-up to check it can search (%s)", type(error).__name__
            )
        yield

    return lifespan


type Session = AsyncSession | AsyncConnection
"""What the search feature's statements run on: a context's session, or a connection."""


async def read_state(session: Session, prefix: str) -> dict[str, str]:
    """The `search_state` values whose key starts with `prefix`, by key."""
    from bast.search.tables import state

    rows = await session.execute(select(state.c.key, state.c.value).where(state.c.key.startswith(prefix, autoescape=True)))
    return {str(key): str(value) for key, value in rows}


async def write_state(session: Session, values: Mapping[str, str]) -> None:
    """Set the `search_state` `values` by key (each key's old value replaced). Safe when two writers set one key
    at once (two reindexes finishing together), on every database: each key is updated, and inserted only when no
    row was there; an insert that loses the race to another writer's row (the key's unique violation, in a
    savepoint) updates that row instead. MySQL and MariaDB take one `INSERT ... ON DUPLICATE KEY UPDATE` per key
    instead: under REPEATABLE READ an UPDATE that finds no row takes a gap lock, and two writers' inserts into the
    same gap deadlock (1213). The last writer to commit wins."""
    from bast.search.tables import state

    if dialect_name(session) in MYSQL_FAMILY:
        for key, value in values.items():
            upsert = mysql.insert(state).values(key=key, value=value)
            await session.execute(upsert.on_duplicate_key_update(value=upsert.inserted.value))
        return
    for key, value in values.items():
        if await _update_state(session, key, value):
            continue
        try:
            async with session.begin_nested():
                await session.execute(insert(state).values(key=key, value=value))
        except IntegrityError:  # another writer inserted the key since: set its row
            await _update_state(session, key, value)


async def _update_state(session: Session, key: str, value: str) -> bool:
    """Set `key`'s value; whether a row was there (or `rowcount` cannot tell: then the insert settles it)."""
    from bast.search.tables import state

    result = await session.execute(update(state).where(state.c.key == key).values(value=value))
    return isinstance(result, CursorResult) and result.rowcount > 0
