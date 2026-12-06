"""Framework-internal: whether a SQL string writes, decided fail-safe.

`is_write_sql(sql)` is False only for what is recognisably a read: the statement starts with a read
keyword (`SELECT`, `WITH`, `VALUES`, `TABLE`, `SHOW`, `EXPLAIN`, an introspection `PRAGMA`) or is
transaction control (`BEGIN`, `SAVEPOINT`, `RELEASE`, `ROLLBACK`, ...), and nowhere in it, outside
string literals, quoted identifiers and comments, is a word that writes: `INSERT`, `UPDATE`,
`DELETE`, `MERGE`, `TRUNCATE`, `CREATE`, `DROP`, `ALTER`, `GRANT`, `REVOKE`, `INTO`, or a row lock
(`FOR UPDATE`, `FOR [KEY] SHARE`, `LOCK IN SHARE MODE`). So `WITH x AS (INSERT ... RETURNING ...)
SELECT ...`, `EXPLAIN ANALYZE DELETE ...`, `SELECT ... INTO` and a second statement after `;` are
writes. Anything else (an empty statement, `SET`, `CALL`, `DO`, an unterminated literal or comment)
is a write too.

Databases disagree on what hides text: MySQL reads a backslash in a literal as an escape, runs
`/*! ... */`, and starts a comment at `--` only before a space. The SQL is read under both sets of
rules, and is a write when either reading finds one: whatever one database would treat as live SQL
is looked at. Row locks count as writes because PostgreSQL refuses them in a read-only transaction:
every database then behaves the same.

What no reading of the text can see: a function that writes (`SELECT nextval('s')`,
`SELECT my_procedure()`). PostgreSQL refuses those itself in a read-only transaction (see
`bast.database.session`).
"""

import re
from functools import lru_cache
from typing import Final

_READ_STARTS: Final = frozenset(
    {
        "SELECT", "WITH", "VALUES", "TABLE", "SHOW", "EXPLAIN", "PRAGMA",
        # Transaction control: never a data write (savepoints are how `begin_nested` works).
        "BEGIN", "START", "COMMIT", "END", "SAVEPOINT", "RELEASE", "ROLLBACK", "SAVE",
    }
)
"""A statement whose first word is one of these may be a read; any other first word is a write."""

_WRITE_WORDS: Final = frozenset(
    {"INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE", "CREATE", "DROP", "ALTER", "GRANT", "REVOKE", "INTO"}
)
"""A word that makes any statement a write, wherever it appears outside literals and comments.
Common function and column names (`replace`, `copy`, `lock`, `share`) are left out: they only write
as a statement's first word, which counts as a write already."""

_LOCK_BEFORE_SHARE: Final = frozenset({"FOR", "KEY", "IN"})
"""`SHARE` after one of these is a row lock (`FOR SHARE`, `FOR KEY SHARE`, `LOCK IN SHARE MODE`)."""

_READ_PRAGMAS: Final = frozenset(
    {
        "TABLE_INFO", "TABLE_XINFO", "TABLE_LIST", "INDEX_LIST", "INDEX_INFO", "INDEX_XINFO",
        "FOREIGN_KEY_LIST", "FOREIGN_KEY_CHECK", "INTEGRITY_CHECK", "QUICK_CHECK", "DATABASE_LIST",
    }
)
"""SQLite pragmas that only read even with an argument; any other `PRAGMA x(...)` may set `x`."""

_SIGNS: Final = frozenset({"=", "("})
"""The signs `_words` keeps besides words: `PRAGMA x = y` and `PRAGMA x(y)` set a pragma."""

_WORD: Final = re.compile(r"[^\W\d][\w$]*")
_DOLLAR_TAG: Final = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_CLOSE_IDENTIFIER: Final = {'"': '"', "`": "`", "[": "]"}


def _words(sql: str, *, mysql: bool) -> list[str] | None:
    """The upper-cased words of `sql` and its `=` and `(` signs, outside literals, quoted identifiers
    and comments; None when a literal or comment never ends. `mysql`: MySQL's rules (backslash escapes,
    `/*!` and `/*+` are live, `--` is a comment only before whitespace)."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and sql.startswith("--", i) and (not mysql or i + 2 == n or sql[i + 2].isspace()):
            end = sql.find("\n", i)
            i = n if end < 0 else end + 1
        elif ch == "/" and sql.startswith("/*", i):
            if mysql and i + 2 < n and sql[i + 2] in "!+":
                i += 3  # executed (or a hint): its text is read as SQL
                continue
            end = sql.find("*/", i + 2)
            if end < 0:
                return None
            i = end + 2
        elif ch == "'":
            escapes = mysql or (i > 0 and sql[i - 1] in "eE" and (i < 2 or not sql[i - 2].isalnum()))
            i = _skip_literal(sql, i + 1, escapes)
            if i < 0:
                return None
        elif ch in _CLOSE_IDENTIFIER:
            close = _CLOSE_IDENTIFIER[ch]
            j = i + 1
            while True:
                j = sql.find(close, j)
                if j < 0:
                    return None
                if close != "]" and sql.startswith(close * 2, j):
                    j += 2  # a doubled quote inside the identifier
                    continue
                break
            i = j + 1
        elif ch == "$" and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] in "_$")):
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
            assert word is not None
            out.append(word.group().upper())
            i = word.end()
        else:
            if ch in "=(":
                out.append(ch)
            i += 1
    return out


def _skip_literal(sql: str, i: int, escapes: bool) -> int:
    """The index just past the string literal whose text starts at `i`; -1 when it never ends."""
    n = len(sql)
    while i < n:
        ch = sql[i]
        if escapes and ch == "\\":
            i += 2
        elif ch == "'":
            if i + 1 < n and sql[i + 1] == "'":
                i += 2
            else:
                return i + 1
        else:
            i += 1
    return -1


def _writes(words: list[str] | None) -> bool:
    names = [] if words is None else [word for word in words if word not in _SIGNS]
    if not names:
        return True  # empty, only comments, or a literal or comment that never ends
    first = names[0]  # a leading `(` does not count: `(SELECT 1) UNION (SELECT 2)`
    if first not in _READ_STARTS:
        return True
    assert words is not None
    previous = ""
    for word in words:
        if word in _WRITE_WORDS or (word == "SHARE" and previous in _LOCK_BEFORE_SHARE):
            return True
        previous = word
    if first == "PRAGMA":
        # `PRAGMA x = y` and `PRAGMA x(y)` set `x`, unless `x` is one that only reads.
        if "=" in words:
            return True
        return "(" in words and (len(names) < 2 or names[1] not in _READ_PRAGMAS)
    return False


@lru_cache(maxsize=2048)
def is_write_sql(sql: str) -> bool:
    """Whether `sql` may write: True unless it is recognisably a read (see the module docstring)."""
    return _writes(_words(sql, mysql=False)) or _writes(_words(sql, mysql=True))
