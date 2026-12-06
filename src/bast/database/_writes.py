"""Framework-internal: whether a SQL string writes, decided fail-safe.

`is_write_sql(sql, dialect)` is False only for what is recognisably a read, read the way `dialect`'s
database reads it (where its string literals, quoted identifiers and comments begin and end):

- one statement: nothing but comments after a `;`. In T-SQL a statement needs no `;`, so a T-SQL
  statement word (`EXEC`, `DBCC`, `SET`, `UPDATETEXT`, ...) anywhere counts as a second statement;
- that starts with a read keyword (`SELECT`, `WITH`, `VALUES`, `TABLE`, `SHOW`, `EXPLAIN`, `PRAGMA`),
  or is transaction control on its own (`BEGIN`, `COMMIT`, `SAVEPOINT x`, `ROLLBACK TO SAVEPOINT x`,
  ...; never a T-SQL `BEGIN ... END` block);
- with no word that writes anywhere outside literals and comments: `INSERT`, `UPDATE`, `DELETE`,
  `MERGE`, `TRUNCATE`, `CREATE`, `DROP`, `ALTER`, `GRANT`, `REVOKE`, `INTO`, `EXEC`, `EXECUTE`, or a
  row lock (`FOR UPDATE`, `FOR [KEY] SHARE`, `LOCK IN SHARE MODE`);
- and, for a SQLite `PRAGMA`, one that only reads (`table_info(t)`, `user_version` without a value).

So `WITH x AS (INSERT ... RETURNING ...) SELECT ...`, `EXPLAIN ANALYZE DELETE ...`, `SELECT ... INTO`
and `SELECT 1; CALL p()` are writes, and so is anything else: an empty statement, `SET`, `CALL`,
`DO`, a literal or comment that never ends. Row locks count as writes because PostgreSQL refuses
them in a read-only transaction: every database then behaves the same.

The rules per database: PostgreSQL has dollar quotes and `E'...'` escapes; MySQL and MariaDB have
backslash escapes and `"..."` strings (unless `sql_mode` turns them off: both readings are made), `#`
comments, `--` comments only before a space, and run the text of `/*! ... */`, `/*M! ... */` and
`/*+ ... */`; SQLite and SQL Server quote identifiers in `[...]`.
For a database Bast does not know, the SQL is read under each of the four sets of rules, and is a
write when any reading finds one.

What no reading of the text can see: a function that writes (`SELECT nextval('s')`,
`SELECT my_procedure()`). PostgreSQL refuses those itself in a read-only transaction (see
`bast.database.session`). Accepted false refusals: on MySQL, a column named `merge`; anywhere, a
column or function named like a write word that the database lets go unquoted.
"""

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Final

_READ_STARTS: Final = frozenset({"SELECT", "WITH", "VALUES", "TABLE", "SHOW", "EXPLAIN", "PRAGMA"})
"""A statement whose first word is one of these may be a read."""

_CONTROL_STARTS: Final = frozenset({"BEGIN", "START", "COMMIT", "END", "SAVEPOINT", "RELEASE", "ROLLBACK", "SAVE"})
"""Transaction control (savepoints are how `begin_nested` works): a read when made only of `_CONTROL_WORDS`."""

_CONTROL_WORDS: Final = frozenset(
    {
        "TRANSACTION", "TRAN", "WORK", "TO", "SAVEPOINT", "RELEASE", "IMMEDIATE", "DEFERRED", "EXCLUSIVE",
        "ISOLATION", "LEVEL", "READ", "ONLY", "WRITE", "COMMITTED", "UNCOMMITTED", "REPEATABLE",
        "SERIALIZABLE", "DEFERRABLE", "NOT", "AND", "NO", "CHAIN", "WITH", "CONSISTENT", "SNAPSHOT",
    }
)

_NAMED_BY: Final = frozenset({"SAVEPOINT", "TO", "RELEASE", "TRANSACTION", "TRAN"})
"""In `SAVEPOINT x`, `ROLLBACK TO [SAVEPOINT] x`, `RELEASE [SAVEPOINT] x`, `SAVE TRANSACTION x`, the
word after one of these, last in the statement, is the savepoint's name."""

_WRITE_WORDS: Final = frozenset(
    {
        "INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE", "CREATE", "DROP", "ALTER", "GRANT", "REVOKE",
        "INTO", "EXEC", "EXECUTE",
    }
)
"""A word that makes any statement a write, wherever it appears outside literals and comments.
Common function and column names (`replace`, `copy`, `lock`, `share`) are left out: they only write
as a statement's first word, which counts as a write already."""

_TSQL_STATEMENT_WORDS: Final = frozenset(
    {
        "DBCC", "BACKUP", "RESTORE", "KILL", "SHUTDOWN", "RECONFIGURE", "BULK", "DENY", "OPENQUERY",
        "OPENROWSET", "OPENDATASOURCE", "UPDATETEXT", "WRITETEXT", "RECEIVE", "SEND", "ENABLE", "DISABLE",
        "CHECKPOINT", "SETUSER", "REVERT", "COMMIT", "ROLLBACK", "BEGIN", "DECLARE", "SET", "USE",
        "WAITFOR", "PRINT", "RAISERROR", "THROW", "OPEN", "DEALLOCATE", "GOTO", "RETURN", "IF", "WHILE",
    }
)
"""SQL Server: statement words (and pass-through queries), reserved there, that start a statement with
no `;` before it. Not `FETCH`: it is also `OFFSET ... FETCH NEXT n ROWS ONLY`, how SQL Server pages."""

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

_SIGNS: Final = frozenset({"=", "(", ";", "."})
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


_POSTGRES: Final = _Rules(dollar_quotes=True, e_strings=True)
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
_SQLITE: Final = _Rules(brackets=True, backticks=True)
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
            if end < 0:
                return None
            i = end + 2
        elif ch == "'" or (ch == '"' and rules.double_quoted_strings):
            escapes = rules.backslash or (
                rules.e_strings and i > 0 and sql[i - 1] in "eE" and (i < 2 or not _is_word_char(sql[i - 2]))
            )
            i = _skip_quoted(sql, i + 1, ch, escapes)
            if i < 0:
                return None
        elif ch == '"' or (ch == "`" and rules.backticks):
            i = _skip_quoted(sql, i + 1, ch, False)
            if i < 0:
                return None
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
    if first in _CONTROL_STARTS:
        return not _is_control(names)
    if first not in _READ_STARTS:
        return True
    previous = ""
    for at, word in enumerate(words):
        if word in _WRITE_WORDS:
            calls = rules.mysql_functions and word in _MYSQL_FUNCTIONS and words[at + 1 : at + 2] == ["("]
            if not calls:
                return True
        if (word == "SHARE" and previous in _LOCK_BEFORE_SHARE) or (rules.tsql and word in _TSQL_STATEMENT_WORDS):
            return True
        previous = word
    leading = [name for name in names if name not in _EXPLAIN_WORDS][:1] if first == "EXPLAIN" else [first]
    if leading == ["PRAGMA"]:
        return not _reads_pragma(words)
    return False


def _is_control(names: list[str]) -> bool:
    """Whether `names` (starting with a `_CONTROL_STARTS` word) is transaction control and nothing else."""
    for at, name in enumerate(names[1:], start=1):
        if name in _CONTROL_WORDS:
            continue
        named = at == len(names) - 1 and names[at - 1] in _NAMED_BY and names[0] in ("SAVEPOINT", "RELEASE", "ROLLBACK", "SAVE")
        if not named:
            return False
    return True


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
