"""Reading the caller's query as words and phrases, and each database's match and rank SQL.

The database-backed tests run on whatever `TEST_DATABASE_URL` names (SQLite by default)."""

import pytest
from sqlalchemy import NVARCHAR, select
from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.asyncio import AsyncEngine

from bast.database.dialect import dialect_name
from bast.errors import ConfigurationError, InvalidInput
from bast.search.sql import MSSQL_CONDITION_CHARS, SearchMatch, language_settings, match_and_rank
from bast.search.tables import entries
from bast.search.terms import Terms, parse_terms
from bast.testing.database import wait_for_full_text
from tests.support.search_db import insert_entry

COMPILERS: dict[str, Dialect] = {
    "postgresql": postgresql.dialect(),
    "mysql": mysql.dialect(),
    "mariadb": mysql.dialect(is_mariadb=True),
    "mssql": mssql.dialect(),
    "sqlite": sqlite.dialect(),
}


def refused(q: str) -> InvalidInput:
    with pytest.raises(InvalidInput) as raised:
        parse_terms(q)
    assert set(raised.value.details) == {"q"}
    return raised.value


def test_words_and_phrases() -> None:
    assert parse_terms('  Late "LATE fee" payment late ') == Terms(words=("late", "payment"), phrases=(("late", "fee"),))


def test_operators_are_words() -> None:
    assert parse_terms("late AND -fee* NEAR(x)") == Terms(words=("late", "and", "fee", "near", "x"), phrases=())
    assert parse_terms('a OR b | c ~d +e @f "g -h"') == Terms(
        words=("a", "or", "b", "c", "d", "e", "f"), phrases=(("g", "h"),)
    )


def test_punctuation_only_refused() -> None:
    for q in ("!!!", "***", '""', '" "', "-+~<>()@*", "   ", ""):
        refused(q)


def test_a_run_with_no_letter_or_digit_is_no_word() -> None:
    """`_` is a `\\w` character but no engine indexes a word of only underscores; SQL Server would AND it in and
    match nothing. So it is dropped like punctuation: `fee _` is `fee`, `_` alone is unusable, and a word that has a
    letter or digit keeps its underscores."""
    assert parse_terms("fee _") == Terms(words=("fee",), phrases=())
    assert parse_terms('fee "__ late" ___') == Terms(words=("fee", "late"), phrases=())
    assert parse_terms("under_score _9") == Terms(words=("under_score", "_9"), phrases=())
    for q in ("_", "___", '"_ _"', "_ - _"):
        refused(q)


def test_the_refusals_name_their_codes() -> None:
    assert refused("   ").details == {"q": [{"code": "empty_query", "message": "Enter something to search for"}]}
    assert refused("!!!").details == {"q": [{"code": "no_words", "message": "Use at least one letter or digit"}]}


def test_too_long_refused() -> None:
    error = refused("a" * 201)
    assert error.details == {"q": [{"code": "query_too_long", "message": "Use at most 200 characters"}]}
    assert parse_terms(" " * 10 + "a" * 200 + " " * 10) == Terms(words=("a" * 200,), phrases=())


def test_too_many_terms_refused() -> None:
    words = [f"w{n}" for n in range(33)]
    error = refused(" ".join(words))
    assert error.details == {"q": [{"code": "too_many_terms", "message": "Use at most 32 words and quoted phrases"}]}
    assert len(parse_terms(" ".join(words[:32])).words) == 32
    assert len(parse_terms(" ".join(words[:31]) + ' "late fee"').phrases) == 1
    refused(" ".join(words[:31]) + ' "late fee" "fee late"')


def test_unclosed_quote_is_words() -> None:
    assert parse_terms('late "fee charge') == Terms(words=("late", "fee", "charge"), phrases=())
    assert parse_terms('"late fee" "charge') == Terms(words=("charge",), phrases=(("late", "fee"),))


def test_one_word_phrase_is_a_word() -> None:
    assert parse_terms('"fee" late') == Terms(words=("fee", "late"), phrases=())


def test_unicode_words() -> None:
    assert parse_terms("Café Zürich") == Terms(words=("café", "zürich"), phrases=())


def test_combining_marks_stay_in_their_word() -> None:
    """Python's `\\w` leaves out combining marks; they belong to the word (and are never engine operators)."""
    assert parse_terms("İstanbul") == Terms(words=("i\u0307stanbul",), phrases=())
    assert parse_terms("cafe\u0301 Cafe\u0301") == Terms(words=("caf\u00e9",), phrases=())  # NFD -> NFC
    assert parse_terms("हिन्दी भाषा") == Terms(words=("हिन्दी", "भाषा"), phrases=())
    assert parse_terms('"हिन्दी भाषा"') == Terms(words=(), phrases=(("हिन्दी", "भाषा"),))
    refused("\u0301 \u0307")  # marks alone are not a word


def test_mysql_counts_characters_after_nfc() -> None:
    terms = parse_terms("ca\u0301 fee")  # "cá": 2 characters after NFC, never indexed by InnoDB
    match = match_and_rank("mysql", terms, language_settings("english", "mysql"))
    statement = select(entries.c.id).select_from(match.source).where(match.where)
    assert "c\u00e1 +fee" in statement.compile(dialect=COMPILERS["mysql"]).params.values()


def test_rendered_sql_has_no_caller_text() -> None:
    terms = parse_terms('zebra NEAR "quokka wombat" हिन्दी')
    for dialect, compiler in COMPILERS.items():
        match = match_and_rank(dialect, terms, language_settings("english", dialect))
        statement = select(entries.c.id, match.score.label("score")).select_from(match.source).where(match.where)
        compiled = statement.compile(dialect=compiler, compile_kwargs={"literal_binds": False})
        sql = str(compiled)
        for word in ("zebra", "near", "quokka", "wombat", "हिन्दी"):
            assert word not in sql.lower(), (dialect, sql)
        values = " ".join(str(value) for value in compiled.params.values())
        for word in ("zebra", "quokka wombat", "हिन्दी"):
            assert word in values, (dialect, compiled.params)


def test_each_database_gets_its_own_query_syntax() -> None:
    terms = parse_terms('zebra "quokka wombat"')

    def params(dialect: str) -> list[object]:
        match = match_and_rank(dialect, terms, language_settings("english", dialect))
        statement = select(entries.c.id, match.score).select_from(match.source).where(match.where)
        return list(statement.compile(dialect=COMPILERS[dialect]).params.values())

    assert '+zebra +"quokka wombat"' in params("mysql")
    assert '+zebra +"quokka wombat"' in params("mariadb")
    assert '"zebra" "quokka wombat"' in params("sqlite")
    assert '"zebra" AND "quokka wombat"' in params("mssql")
    assert '"zebra" OR "quokka wombat"' in params("mssql")
    assert {"zebra", "quokka wombat"} <= set(map(str, params("postgresql")))


def test_mssql_binds_each_search_condition_as_a_bounded_nvarchar() -> None:
    """CONTAINSTABLE refuses a MAX type for its search condition (error 4110), and SQLAlchemy's pyodbc dialect binds
    an unbounded string, or one of 2,000 characters or more, as MAX: each condition is an NVARCHAR under 2,000 (and
    N, so any script stays intact), long enough for the longest query."""
    terms = parse_terms('zebra "quokka wombat"')
    match = match_and_rank("mssql", terms, language_settings("english", "mssql"))
    statement = select(entries.c.id, match.score).select_from(match.source).where(match.where)
    compiled = statement.compile(dialect=COMPILERS["mssql"])
    conditions = [bind for bind in compiled.binds.values() if isinstance(bind.value, str)]
    assert {bind.value for bind in conditions} == {'"zebra" AND "quokka wombat"', '"zebra" OR "quokka wombat"'}
    for bind in conditions:
        assert isinstance(bind.type, NVARCHAR) and bind.type.length is not None, (bind.value, bind.type)
        assert bind.type.length < 2000, bind.type
    most = parse_terms(" ".join(f"w{n:04}" for n in range(32)))  # 32 terms, 191 characters
    assert len(" AND ".join(f'"{word}"' for word in most.words)) <= MSSQL_CONDITION_CHARS


def test_unsupported_database_refused() -> None:
    with pytest.raises(ConfigurationError, match="oracle"):
        match_and_rank("oracle", parse_terms("fee"), language_settings("english", "sqlite"))


async def search(engine: AsyncEngine, q: str) -> list[int]:
    """The ids of the entries matching `q`, best first."""
    async with engine.connect() as conn:
        dialect = dialect_name(conn)
        await wait_for_full_text(conn)
        match: SearchMatch = match_and_rank(dialect, parse_terms(q), language_settings("english", dialect))
        statement = (
            select(entries.c.id)
            .select_from(match.source)
            .where(match.where)
            .order_by(match.score.desc(), entries.c.id)
        )
        return list((await conn.scalars(statement)).all())


async def test_title_match_outranks_body_match(engine: AsyncEngine) -> None:
    """The same text in a heavier class ranks higher, whichever order the entries were written in."""
    in_class: dict[int, int] = {}
    for n in (3, 1, 4, 2):
        texts = {f"text_{k}": "late fee charged" if k == n else "something else entirely" for k in range(1, 5)}
        in_class[n] = await insert_entry(engine, n, **texts)
    await insert_entry(engine, 5, text_1="Unrelated", text_2="Nothing to see here")
    assert await search(engine, "late fee") == [in_class[1], in_class[2], in_class[3], in_class[4]]


async def test_all_terms_must_match(engine: AsyncEngine) -> None:
    both = await insert_entry(engine, 1, text_1="Invoice", text_2="late payment of the fee")
    await insert_entry(engine, 2, text_1="Invoice", text_2="late payment")
    fee = await insert_entry(engine, 3, text_1="Invoice", text_2="the fee")
    assert await search(engine, "late fee") == [both]
    assert sorted(await search(engine, "fee invoice")) == [both, fee]


async def test_phrase_matches_only_adjacent_words(engine: AsyncEngine) -> None:
    adjacent = await insert_entry(engine, 1, text_2="a late fee was charged")
    await insert_entry(engine, 2, text_2="the fee was late")
    await insert_entry(engine, 3, text_2="late payment, fee waived")
    assert await search(engine, '"late fee"') == [adjacent]
    assert await search(engine, 'charged "late fee"') == [adjacent]
    assert await search(engine, '"fee late"') == []


async def test_stopwords_and_short_words_never_error(engine: AsyncEngine) -> None:
    """Review Focus 1: a query of only stopwords or words shorter than MySQL's minimum token size (3) finds
    nothing, and never makes the database refuse the query."""
    await insert_entry(engine, 1, text_1="Late fee", text_2="charged on overdue invoices")
    for q in ("the", "a", "ab", "of the", '"of the"', '"to be or not"', "x y z", "1"):
        assert await search(engine, q) == [], q


def test_mysql_leaves_words_it_never_indexes_optional() -> None:
    """Review Focus 1: MySQL's full-text index has no stopwords and no words under 3 characters, so `+the`
    would make every query with it match nothing; those words are left optional (they never filter)."""
    terms = parse_terms('the late fee of ab "of the fee"')
    match = match_and_rank("mysql", terms, language_settings("english", "mysql"))
    statement = select(entries.c.id).select_from(match.source).where(match.where)
    assert 'the +late +fee of ab +"of the fee"' in statement.compile(dialect=COMPILERS["mysql"]).params.values()


async def test_stopwords_do_not_stop_a_match(engine: AsyncEngine) -> None:
    entry_id = await insert_entry(engine, 1, text_1="Invoices", text_2="the late fee is charged")
    assert await search(engine, "the late fee") == [entry_id]
    assert await search(engine, "late fee is the") == [entry_id]
