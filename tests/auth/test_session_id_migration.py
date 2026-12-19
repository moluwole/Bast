"""The refresh token's `session_id` and its `(user_id, session_id)` index (17tnw2bv5tg) on a database from before
them, in `migration:create` and `migration:run`: the database is migrated, then the column and index are dropped by
hand (the schema from before); the next `migration:create` adds the column, nullable, and the index; a third finds
nothing. On the test database (SQLite file, or `TEST_DATABASE_URL`)."""

import os
from pathlib import Path
from typing import Final

from sqlalchemy import Connection, inspect, text

from tests.auth.test_refresh_token_migration import (  # the fixture `project` too
    _on_database,  # pyright: ignore[reportPrivateUsage]
    _revisions,  # pyright: ignore[reportPrivateUsage]
    ok,
    project,  # noqa: F401  # pyright: ignore[reportUnusedImport]
)

INDEX: Final = "ix_refresh_tokens_user_id_session_id"


def _as_before(conn: Connection) -> None:
    drop = f"DROP INDEX {INDEX}" if conn.dialect.name in ("sqlite", "postgresql") else f"DROP INDEX {INDEX} ON refresh_tokens"
    conn.execute(text(drop))
    conn.execute(text("ALTER TABLE refresh_tokens DROP COLUMN session_id"))


def _schema(conn: Connection) -> tuple[dict[str, bool], dict[str, list[str]]]:
    found = inspect(conn)
    columns = {column["name"]: column["nullable"] for column in found.get_columns("refresh_tokens")}
    indexes = {str(index["name"]): [str(name) for name in index["column_names"]] for index in found.get_indexes("refresh_tokens")}
    return columns, indexes


def test_the_session_column_and_its_index_migrate_and_a_second_autogenerate_is_empty(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    _on_database(url, _as_before)
    columns, indexes = _on_database(url, _schema)
    assert "session_id" not in columns and INDEX not in indexes

    ok("migration:create", "-m", "session ids")
    second = _revisions(project)[-1].read_text()
    assert "'session_id'" in second and INDEX in second, second
    ok("migration:run")
    columns, indexes = _on_database(url, _schema)
    assert columns["session_id"] is True  # nullable: rows from before have none
    assert indexes[INDEX] == ["user_id", "session_id"]

    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, _revisions(project)[-1].read_text()
