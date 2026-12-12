"""Statements that keep the database busy for a while, per dialect (none on SQLite, which runs in-process)."""

from sqlalchemy.engine import Dialect

_SQLSERVER_LONG_READ = (
    "SELECT COUNT_BIG(*) FROM sys.all_columns a CROSS JOIN sys.all_columns b CROSS JOIN sys.all_columns c "
    "OPTION (MAXDOP 1)"
)
"""A read SQL Server takes minutes over (one core): WAITFOR, its sleep, counts as a write in a read-only context."""


def stall(dialect: Dialect, seconds: float) -> str | None:
    """SQL that takes `seconds` to answer on `dialect`; None on SQLite (no server to wait on). On SQL Server it
    is WAITFOR, which a read-only context refuses: use `stalled_read` there."""
    if dialect.name == "postgresql":
        return f"SELECT pg_sleep({seconds})"
    if dialect.name in ("mysql", "mariadb"):
        return f"SELECT SLEEP({seconds})"
    if dialect.name == "mssql":
        whole, fraction = divmod(round(seconds * 1000), 1000)
        minutes, secs = divmod(whole, 60)
        return f"WAITFOR DELAY '00:{minutes:02d}:{secs:02d}.{fraction:03d}'"
    return None


def stalled_read(dialect: Dialect) -> str | None:
    """A read (allowed in a read-only context) that takes far longer than any test waits; None on SQLite."""
    if dialect.name == "mssql":
        return _SQLSERVER_LONG_READ
    if dialect.name in ("mysql", "mariadb"):
        # Over two rows: a SLEEP() that is the whole query answers 1 when MySQL interrupts it, not an error.
        return "SELECT SLEEP(30) FROM (SELECT 1 UNION ALL SELECT 2) AS t"
    return stall(dialect, 30)
