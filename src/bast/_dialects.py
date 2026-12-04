"""Dialect facts shared by the models, the engine and the SQL helpers. Imports nothing, so any module may use it."""

from typing import Final

MYSQL_FAMILY: Final[frozenset[str]] = frozenset({"mysql", "mariadb"})
"""MySQL and MariaDB: one wire protocol, one set of quirks."""

NAIVE_UTC: Final[frozenset[str]] = frozenset({*MYSQL_FAMILY, "mssql"})
"""Dialects whose timestamp columns hold naive UTC (`DATETIME(6)`, `DATETIME2(6)`)."""

NON_TRANSACTIONAL_DDL: Final[frozenset[str]] = frozenset({*MYSQL_FAMILY, "oracle"})
"""Dialects that commit after every DDL statement: a migration that fails part-way cannot be rolled back."""
