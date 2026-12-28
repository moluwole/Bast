"""Framework-internal: whether a SQL string writes, decided fail-safe.

`is_write_sql(sql, dialect)` is False only for what is recognisably a read, read the way `dialect`'s
database reads it (where its string literals, quoted identifiers and comments begin and end):

- one statement: nothing but comments after a `;`. In T-SQL a statement needs no `;`, so a T-SQL
  statement word (`EXEC`, `DBCC`, `SET`, `UPDATETEXT`, ...) anywhere counts as a second statement;
- that starts with a read keyword (`SELECT`, `WITH`, `VALUES`, `TABLE`, `SHOW`, `EXPLAIN`, `PRAGMA`),
  or is a savepoint on its own (`SAVEPOINT x`, `RELEASE [SAVEPOINT] x`, `ROLLBACK [WORK] TO
  [SAVEPOINT] x`; T-SQL `SAVE TRANSACTION x`, `ROLLBACK TRANSACTION x`), which is how `begin_nested`
  works, or a SQLite `BEGIN [DEFERRED | IMMEDIATE | EXCLUSIVE] [TRANSACTION]`. Any other transaction
  control (`COMMIT`, `END`, `ABORT`, a bare `ROLLBACK`, `BEGIN`, `START TRANSACTION`, `SET
  TRANSACTION`) is a write: it would end or replace the transaction, and with it PostgreSQL's
  READ ONLY;
- with no word that writes anywhere outside literals and comments: `INSERT`, `UPDATE`, `DELETE`,
  `MERGE`, `TRUNCATE`, `CREATE`, `DROP`, `ALTER`, `GRANT`, `REVOKE`, `INTO`, `EXEC`, `EXECUTE`, or a
  row lock (`FOR UPDATE`, `FOR [KEY] SHARE`, `LOCK IN SHARE MODE`; on SQL Server a table hint that holds a lock to
  the end of the transaction, `WITH (UPDLOCK)`: `_TSQL_LOCK_HINTS`); on PostgreSQL also a function that
  changes the session past the transaction or reaches outside it (`set_config`, session advisory
  locks, `dblink`, ...: `_POSTGRES_WRITE_WORDS`, quoted or not), which its READ ONLY allows. A
  function of the app's own that calls one of them is not seen;
- and, for a SQLite `PRAGMA`, one that only reads (`table_info(t)`, `user_version` without a value).

So `WITH x AS (INSERT ... RETURNING ...) SELECT ...`, `EXPLAIN ANALYZE DELETE ...`, `SELECT ... INTO`
and `SELECT 1; CALL p()` are writes, and so is anything else: an empty statement, `SET`, `CALL`,
`DO`, a literal or comment that never ends, a `/*` inside a block comment (PostgreSQL and SQL Server
nest them; no reading of the text is taken on trust there), a PostgreSQL `U&"..."` identifier. Row locks count as writes because PostgreSQL refuses
them in a read-only transaction: every database then behaves the same.

The rules per database: PostgreSQL has dollar quotes and `E'...'` escapes; MySQL and MariaDB have
backslash escapes and `"..."` strings (unless `sql_mode` turns them off: both readings are made), `#`
comments, `--` comments only before a space, and run the text of `/*! ... */`, `/*M! ... */` and
`/*+ ... */`; SQLite and SQL Server quote identifiers in `[...]`.
For a database Bast does not know, the SQL is read under each of the four sets of rules, and is a
write when any reading finds one.

What no reading of the text can see: a function that writes (`SELECT nextval('s')`,
`SELECT my_procedure()`). PostgreSQL refuses those itself in a read-only transaction (see
`bast.database.session`). Nor is SQL Server's old hint with a quoted name seen (`FROM t ([UPDLOCK])`): it reads as a column. Not supported: PostgreSQL with `standard_conforming_strings = off`, where a backslash
escapes in plain `'...'` literals (off by default since PostgreSQL 9.1). Accepted false refusals: on MySQL, a column named `merge`; anywhere, a
column or function named like a write word that the database lets go unquoted (`execute`), on SQL Server a column
named like a lock hint, written without its table (`serializable`, not `t.serializable`), and on
PostgreSQL `set_config(..., true)`, harmless but not told apart from `set_config(..., false)`.
"""

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Final

_READ_STARTS: Final = frozenset({"SELECT", "WITH", "VALUES", "TABLE", "SHOW", "EXPLAIN", "PRAGMA"})
"""A statement whose first word is one of these may be a read."""

_SAVEPOINT: Final = re.compile(
    r"SAVEPOINT \S+|RELEASE (SAVEPOINT )?\S+|ROLLBACK ((WORK|TRANSACTION|TRAN) )?TO (SAVEPOINT )?\S+"
    r"|(SAVE|ROLLBACK) (TRANSACTION|TRAN) \S+"
)
"""Savepoint statements (how `begin_nested` works), as their words joined by spaces: reads. The last
line is SQL Server's (elsewhere a syntax error); a named `ROLLBACK TRANSACTION` there may name the
transaction itself, but SQL Server has no READ ONLY transaction to lose and every later statement is
still checked."""

_SQLITE_BEGIN: Final = re.compile(r"BEGIN( (DEFERRED|IMMEDIATE|EXCLUSIVE))?( TRANSACTION)?")
"""SQLite: a `BEGIN` sent by the driver (or an app's `begin` listener): SQLite has no READ ONLY to lose."""

_WRITE_WORDS: Final = frozenset(
    {
        "INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE", "CREATE", "DROP", "ALTER", "GRANT", "REVOKE",
        "INTO", "EXEC", "EXECUTE",
    }
)
"""A word that makes any statement a write, wherever it appears outside literals and comments.
Common function and column names (`replace`, `copy`, `lock`, `share`) are left out: they only write
as a statement's first word, which counts as a write already."""

_POSTGRES_WRITE_WORDS: Final = frozenset(
    {
        "SET_CONFIG", "PG_ADVISORY_LOCK", "PG_ADVISORY_LOCK_SHARED", "PG_TRY_ADVISORY_LOCK",
        "PG_TRY_ADVISORY_LOCK_SHARED", "PG_ADVISORY_UNLOCK", "PG_ADVISORY_UNLOCK_SHARED",
        "PG_ADVISORY_UNLOCK_ALL", "DBLINK", "DBLINK_EXEC", "DBLINK_CONNECT", "DBLINK_CONNECT_U",
        "DBLINK_SEND_QUERY", "DBLINK_OPEN", "PG_TERMINATE_BACKEND", "PG_CANCEL_BACKEND", "PG_RELOAD_CONF",
        "PG_ROTATE_LOGFILE", "LO_IMPORT", "LO_EXPORT",
        # Built-ins that run SQL given as a string, which no reading of the text sees:
        "QUERY_TO_XML", "QUERY_TO_XMLSCHEMA", "QUERY_TO_XML_AND_XMLSCHEMA", "CURSOR_TO_XML", "TS_STAT",
        # Effects outside the transaction that READ ONLY allows:
        "PG_NOTIFY", "PG_LOGICAL_EMIT_MESSAGE", "PG_STAT_RESET", "PG_STAT_RESET_SHARED",
        "PG_STAT_RESET_SINGLE_TABLE_COUNTERS", "PG_STAT_RESET_SINGLE_FUNCTION_COUNTERS", "PG_SWITCH_WAL",
        "PG_CREATE_RESTORE_POINT", "PG_EXPORT_SNAPSHOT",
    }
)
"""PostgreSQL functions a READ ONLY transaction still runs that change more than the transaction: the
session after it (`set_config(..., false)`, session advisory locks, on a pooled connection the next
user's), another database (`dblink`), other sessions or the server. `pg_advisory_xact_lock` is a read:
its lock ends with the transaction. Last, built-ins that run SQL from a string (`query_to_xml`,
`ts_stat`): the string is a literal, never read."""

_TSQL_STATEMENT_WORDS: Final = frozenset(
    {
        "DBCC", "BACKUP", "RESTORE", "KILL", "SHUTDOWN", "RECONFIGURE", "BULK", "DENY", "OPENQUERY",
        "OPENROWSET", "OPENDATASOURCE", "UPDATETEXT", "WRITETEXT", "RECEIVE", "SEND", "ENABLE", "DISABLE",
        "CHECKPOINT", "SETUSER", "REVERT", "COMMIT", "ROLLBACK", "BEGIN", "DECLARE", "SET", "USE",
        "WAITFOR", "PRINT", "RAISERROR", "THROW", "OPEN", "DEALLOCATE", "GOTO", "RETURN", "IF", "WHILE",
    }
)
"""SQL Server: statement words (and pass-through queries), reserved there, that start a statement with
no `;` before it. Not `FETCH`: it is also `OFFSET ... FETCH NEXT n ROWS ONLY`, how SQL Server pages.
Not `END`: it closes `CASE`."""

_TSQL_BEFORE_CONVERSATION: Final = frozenset({"END", "MOVE", "GET"})
"""SQL Server: `CONVERSATION` after one of these is a Service Broker statement (`END CONVERSATION`,
`MOVE CONVERSATION`, `GET CONVERSATION GROUP`)."""

_TSQL_LOCK_HINTS: Final = frozenset({"UPDLOCK", "XLOCK", "TABLOCKX", "HOLDLOCK", "SERIALIZABLE", "REPEATABLEREAD"})
"""SQL Server: the table hints that make a read hold its locks to the end of the transaction (seen in
`sys.dm_tran_locks`). The others hold none after the read: `ROWLOCK`, `PAGLOCK`, `TABLOCK`, `READPAST`, `NOWAIT`."""

_MYSQL_FUNCTIONS: Final = frozenset({"INSERT", "TRUNCATE"})
"""MySQL functions named like a write word: `insert(...)`, `truncate(...)` right before `(` are calls."""

_LOCK_BEFORE_SHARE: Final = frozenset({"FOR", "KEY", "IN"})
"""`SHARE` after one of these is a row lock (`FOR SHARE`, `FOR KEY SHARE`, `LOCK IN SHARE MODE`)."""

_ARGUMENT_PRAGMAS: Final = frozenset(
    {
        "TABLE_INFO", "TABLE_XINFO", "TABLE_LIST", "INDEX_LIST", "INDEX_INFO", "INDEX_XINFO",
        "FOREIGN_KEY_LIST", "FOREIGN_KEY_CHECK", "INTEGRITY_CHECK", "QUICK_CHECK",
    }
)
"""SQLite pragmas that only read, with or without an argument."""

_GETTER_PRAGMAS: Final = frozenset(
    {
        "USER_VERSION", "SCHEMA_VERSION", "DATA_VERSION", "APPLICATION_ID", "FOREIGN_KEYS", "JOURNAL_MODE",
        "PAGE_SIZE", "PAGE_COUNT", "FREELIST_COUNT", "ENCODING", "COMPILE_OPTIONS", "COLLATION_LIST",
        "FUNCTION_LIST", "MODULE_LIST", "PRAGMA_LIST", "DATABASE_LIST", "CACHE_SIZE", "BUSY_TIMEOUT",
        "SYNCHRONOUS", "AUTO_VACUUM", "LOCKING_MODE", "RECURSIVE_TRIGGERS", "DEFER_FOREIGN_KEYS",
    }
)
"""SQLite pragmas that only read when given no value (`PRAGMA x`; `PRAGMA x = y` and `PRAGMA x(y)` set it)."""

_EXPLAIN_WORDS: Final = frozenset({"EXPLAIN", "QUERY", "PLAN"})
"""`EXPLAIN [QUERY PLAN]` before a statement: a SQLite `PRAGMA` after it is still judged as a pragma."""

_SIGNS: Final = frozenset({"=", "(", ";", ".", ","})
"""The signs `_words` keeps besides words."""

_WORD: Final = re.compile(r"[^\W\d][\w$]*")
_DOLLAR_TAG: Final = re.compile(r"\$(?:[^\W\d][\w]*)?\$")

_CACHED_LENGTH: Final = 4096
"""Statements up to this many characters are remembered (Bast's and an app's own repeat); longer ones
are classified each time, so a burst of large unique statements cannot fill memory."""


@dataclass(frozen=True, slots=True)
class _Rules:
    """How one database reads SQL text: where literals, quoted identifiers and comments begin and end."""

    backslash: bool = False  # `\` escapes in literals
    double_quoted_strings: bool = False  # `"..."` is a string (with `backslash`), not an identifier
    hash_comments: bool = False  # `#` comments to the end of the line
    dash_comment_needs_space: bool = False  # `--` comments only before whitespace
    live_comments: tuple[str, ...] = ()  # comment openers whose text is run as SQL
    dollar_quotes: bool = False
    e_strings: bool = False  # `E'...'` has backslash escapes
    brackets: bool = False  # `[...]` quotes an identifier
    backticks: bool = False  # `` `...` `` quotes an identifier
    tsql: bool = False  # statements need no `;` between them
    mysql_functions: bool = False
    write_words: frozenset[str] = frozenset()  # this database's own words that write (`_POSTGRES_WRITE_WORDS`)
    sqlite_begin: bool = False  # a plain `BEGIN` is a read (`_SQLITE_BEGIN`)


_POSTGRES: Final = _Rules(dollar_quotes=True, e_strings=True, write_words=_POSTGRES_WRITE_WORDS)
_MYSQL: Final = _Rules(
    backslash=True,
    double_quoted_strings=True,
    hash_comments=True,
    dash_comment_needs_space=True,
    live_comments=("/*!", "/*M!", "/*+"),
    backticks=True,
    mysql_functions=True,
)
_MYSQL_STANDARD: Final = _Rules(
    hash_comments=True,
    dash_comment_needs_space=True,
    live_comments=("/*!", "/*M!", "/*+"),
    backticks=True,
    mysql_functions=True,
)
"""MySQL under `NO_BACKSLASH_ESCAPES` and `ANSI_QUOTES` (`sql_mode`): read too, as a server set so would."""
_SQLITE: Final = _Rules(brackets=True, backticks=True, sqlite_begin=True)
_MSSQL: Final = _Rules(brackets=True, tsql=True)

_RULES: Final[dict[str, tuple[_Rules, ...]]] = {
    "postgresql": (_POSTGRES,),
    "mysql": (_MYSQL, _MYSQL_STANDARD),
    "mariadb": (_MYSQL, _MYSQL_STANDARD),
    "sqlite": (_SQLITE,),
    "mssql": (_MSSQL,),
}
_ANY_DATABASE: Final = (_POSTGRES, _MYSQL, _MYSQL_STANDARD, _SQLITE, _MSSQL)


def _words(sql: str, rules: _Rules) -> list[str] | None:
    """The upper-cased words of `sql` and its `_SIGNS`, outside literals, quoted identifiers and
    comments as `rules` reads them; None when a literal, identifier or comment never ends."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and sql.startswith("--", i) and (
            not rules.dash_comment_needs_space or i + 2 == n or sql[i + 2] <= " "  # MySQL: ASCII space or control
        ):
            end = sql.find("\n", i)
            i = n if end < 0 else end + 1
        elif ch == "#" and rules.hash_comments:
            end = sql.find("\n", i)
            i = n if end < 0 else end + 1
        elif ch == "/" and sql.startswith("/*", i):
            live = next((opener for opener in rules.live_comments if sql.startswith(opener, i)), None)
            if live is not None:
                i += len(live)  # its text is run: read on as SQL (its `*/` is skipped as a sign)
                continue
            end = sql.find("*/", i + 2)
            if end < 0 or sql.find("/*", i + 2, end + 1) >= 0:
                return None  # never ends, or nests (PostgreSQL, SQL Server; `/*/` too): not read on trust
            i = end + 2
        elif ch == "'" or (ch == '"' and rules.double_quoted_strings):
            escapes = rules.backslash or (
                rules.e_strings and i > 0 and sql[i - 1] in "eE" and (i < 2 or not _is_word_char(sql[i - 2]))
            )
            i = _skip_quoted(sql, i + 1, ch, escapes)
            if i < 0:
                return None
        elif ch == '"' or (ch == "`" and rules.backticks):
            start = i + 1
            i = _skip_quoted(sql, start, ch, False)
            if i < 0:
                return None
            if ch == '"' and rules.write_words:
                if sql[max(0, start - 3) : start - 1].upper() == "U&":
                    return None  # PostgreSQL's `U&"..."` escapes: any name may hide behind them
                name = sql[start : i - 1]
                if name == name.lower() and name.upper() in rules.write_words:
                    out.append(name.upper())  # `"set_config"(...)` is the same function
        elif ch == "[" and rules.brackets:
            j = i + 1
            while True:
                j = sql.find("]", j)
                if j < 0:
                    return None
                if sql.startswith("]]", j):
                    j += 2  # `]]` is a `]` inside the identifier
                    continue
                break
            i = j + 1
        elif ch == "$" and rules.dollar_quotes and (i == 0 or not _is_word_char(sql[i - 1])):
            tag = _DOLLAR_TAG.match(sql, i)
            if tag is None:
                i += 1
                continue
            end = sql.find(tag.group(), tag.end())
            if end < 0:
                return None
            i = end + len(tag.group())
        elif ch.isalpha() or ch == "_":
            word = _WORD.match(sql, i)
            if word is None:  # a letter `\w` does not take (none known): fail safe, as unreadable
                return None
            out.append(word.group().upper())
            i = word.end()
        else:
            if ch in _SIGNS:
                out.append(ch)
            i += 1
    return out


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch in "_$"


def _skip_quoted(sql: str, i: int, quote: str, escapes: bool) -> int:
    """The index just past the literal or quoted identifier whose text starts at `i` (a doubled `quote`
    stands for itself; with `escapes`, so does `\\` and the character after it); -1 when it never ends."""
    n = len(sql)
    while i < n:
        ch = sql[i]
        if escapes and ch == "\\":
            i += 2
        elif ch == quote:
            if i + 1 < n and sql[i + 1] == quote:
                i += 2
            else:
                return i + 1
        else:
            i += 1
    return -1


def _writes(words: list[str] | None, rules: _Rules) -> bool:
    if words is None:
        return True  # a literal, identifier or comment that never ends
    if ";" in words:
        end = words.index(";")
        if any(word not in _SIGNS for word in words[end:]):
            return True  # a second statement
        words = words[:end]
    names = [word for word in words if word not in _SIGNS]
    if not names:
        return True  # empty, or only comments
    first = names[0]  # a leading `(` does not count: `(SELECT 1) UNION (SELECT 2)`
    if first not in _READ_STARTS:
        return not (len(names) == len(words) and _is_savepoint(" ".join(names), rules))
    previous = ""
    for at, word in enumerate(words):
        if word in _WRITE_WORDS or word in rules.write_words:
            calls = rules.mysql_functions and word in _MYSQL_FUNCTIONS and words[at + 1 : at + 2] == ["("]
            if not calls:
                return True
        if word == "SHARE" and previous in _LOCK_BEFORE_SHARE:
            return True
        if rules.tsql and (
            word in _TSQL_STATEMENT_WORDS
            or (word == "CONVERSATION" and previous in _TSQL_BEFORE_CONVERSATION)
            or (word in _TSQL_LOCK_HINTS and previous != ".")  # after a `.` it is a column
        ):
            return True
        previous = word
    leading = [name for name in names if name not in _EXPLAIN_WORDS][:1] if first == "EXPLAIN" else [first]
    if leading == ["PRAGMA"]:
        return not _reads_pragma(words)
    return False


def _is_savepoint(statement: str, rules: _Rules) -> bool:
    """Whether `statement` (its words joined by spaces) is a savepoint statement, or a SQLite `BEGIN`."""
    return bool(
        _SAVEPOINT.fullmatch(statement)
        or (rules.sqlite_begin and _SQLITE_BEGIN.fullmatch(statement))
    )


def _reads_pragma(words: list[str]) -> bool:
    """Whether a statement with `PRAGMA` first (or after `EXPLAIN`) only reads: `[schema.]name`, then
    nothing, or an argument for a pragma that only reads."""
    rest = words[words.index("PRAGMA") + 1 :]
    if len(rest) >= 3 and rest[1] == ".":
        rest = rest[2:]  # `main.table_info(t)`: the schema
    if not rest or rest[0] in _SIGNS:
        return False
    name, after = rest[0], rest[1:]
    if name in _ARGUMENT_PRAGMAS:
        return "=" not in after
    return name in _GETTER_PRAGMAS and not after


def _classify(sql: str, dialect: str) -> bool:
    return any(_writes(_words(sql, rules), rules) for rules in _RULES.get(dialect, _ANY_DATABASE))


_classify_cached: Final = lru_cache(maxsize=2048)(_classify)


def is_write_sql(sql: str, dialect: str) -> bool:
    """Whether `sql` may write when `dialect`'s database runs it: True unless it is recognisably a read
    (see the module docstring)."""
    if len(sql) > _CACHED_LENGTH:
        return _classify(sql, dialect)
    return _classify_cached(sql, dialect)
