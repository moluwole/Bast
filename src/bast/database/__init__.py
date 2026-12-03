"""The `database` feature: the async engine, and the session and record hooks every context uses.

Importing it registers the session listeners (write detection, read-only refusal) on
`BastSession`.
"""

from bast.database.engine import BastSession, Database, configure, get_database, reset
from bast.database.records import DatabaseRecords
from bast.database.session import SESSION_CONTEXT_KEY, DatabaseSessions

__all__ = [
    "SESSION_CONTEXT_KEY",
    "BastSession",
    "Database",
    "DatabaseRecords",
    "DatabaseSessions",
    "configure",
    "get_database",
    "reset",
]
