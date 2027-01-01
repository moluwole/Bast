"""`panther audit:prune` (17tnw2bvnj4): the only way entries leave either audit log. Days from `--older-than`, else
the table's retention setting (0: kept for ever, so the option is needed); `--change-log` prunes `bast_changes`;
`--dry-run` counts only; a database that refuses the delete is a plain error that names the owner role."""

import asyncio
import os
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from click.testing import CliRunner, Result
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.audit import AuditEntry
from bast.change_log import ChangeEntry
from bast.database import engine as bast_db

APP_SOURCE = """
from bast import Bast, Settings

app = Bast(features=["database", "audit"], settings=Settings())
"""
KERNEL_SOURCE = """
from bast import Bast, Settings

app = Bast(features=["database"], settings=Settings())
"""


def _url(project: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{project}/prune.db"


def invoke(*args: str) -> Result:
    sys.modules.pop("pruneapp", None)  # built again, so it reads the environment the test set
    return CliRunner().invoke(cli.main, ["--app", "pruneapp:app", *args])


def _run(project: Path, statements: list[tuple[str, dict[str, Any]]]) -> list[Any]:
    async def go() -> list[Any]:
        engine = create_async_engine(_url(project))
        try:
            async with engine.begin() as conn:
                return [(await conn.execute(sa.text(sql), params)).fetchall() if sql.lstrip().upper().startswith("SELECT") else None for sql, params in statements]
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _create_tables(project: Path) -> None:
    async def go() -> None:
        from bast.models import registry

        engine = create_async_engine(_url(project))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(registry.metadata.create_all)
        finally:
            await engine.dispose()

    sys.path.insert(0, str(project))
    __import__("pruneapp")
    asyncio.run(go())


def _drop_tables(project: Path) -> None:
    async def go() -> None:
        engine = create_async_engine(_url(project))
        try:
            async with engine.begin() as conn:
                metadata = sa.MetaData()
                await conn.run_sync(metadata.reflect)
                await conn.run_sync(metadata.drop_all)
        finally:
            await engine.dispose()

    asyncio.run(go())


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    (tmp_path / "pruneapp.py").write_text(APP_SOURCE)
    (tmp_path / "kernelapp.py").write_text(KERNEL_SOURCE)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", _url(tmp_path))
    monkeypatch.setenv("APP_KEY", "cli-tests-secret-key-at-least-32-bytes")
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name in ("pruneapp", "kernelapp"):
        sys.modules.pop(name, None)
    server = make_url(_url(tmp_path)).get_backend_name() != "sqlite"
    if server:
        _drop_tables(tmp_path)
    _create_tables(tmp_path)
    yield tmp_path
    for name in ("pruneapp", "kernelapp"):
        sys.modules.pop(name, None)
    bast_db.reset()
    if server:
        _drop_tables(tmp_path)


def _insert(project: Path, table: sa.Table, rows: list[dict[str, Any]]) -> None:
    async def go() -> None:
        engine = create_async_engine(_url(project))
        try:
            async with engine.begin() as conn:
                for row in rows:
                    await conn.execute(table.insert().values(**row))
        finally:
            await engine.dispose()

    asyncio.run(go())


def _seed_audit(project: Path, *ages: int) -> None:
    now = datetime.now(UTC)
    _insert(project, AuditEntry.__table__, [  # pyright: ignore[reportArgumentType]
        {"actor_type": "system", "actor_id": "seed", "action": "seed", "via": "internal", "record_id": None, "inputs": {},
         "outcome": "succeeded", "created_at": now - timedelta(days=age, hours=1), "updated_at": now}
        for age in ages
    ])


def _seed_changes(project: Path, *ages: int) -> None:
    now = datetime.now(UTC)
    _insert(project, ChangeEntry.__table__, [  # pyright: ignore[reportArgumentType]
        {"action": "updated", "target_type": "products", "target_id": 7, "organization_id": None, "actor_type": "user",
         "actor_id": "1", "via": "internal", "changes": {}, "metadata": {}, "created_at": now - timedelta(days=age, hours=1),
         "updated_at": now}
        for age in ages
    ])


def _count(project: Path, table: str, where: str = "1 = 1") -> int:
    [rows] = _run(project, [(f"SELECT COUNT(*) FROM {table} WHERE {where}", {})])
    return int(rows[0][0])


def test_prunes_by_the_retention_setting(project: Path) -> None:
    _seed_audit(project, 400, 366, 10)
    result = invoke("audit:prune")
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Deleted 2 audit log entries older than ")
    assert _count(project, "bast_audit_entries", "action = 'seed'") == 1
    assert _count(project, "bast_audit_entries", "action = 'audit.prune'") == 1


def test_older_than_overrides_the_setting(project: Path) -> None:
    _seed_audit(project, 400, 40, 10)
    result = invoke("audit:prune", "--older-than", "30")
    assert result.exit_code == 0, result.output
    assert "Deleted 2 audit log entries" in result.output
    assert _count(project, "bast_audit_entries", "action = 'seed'") == 1


def test_a_dry_run_deletes_nothing(project: Path) -> None:
    _seed_audit(project, 400, 10)
    result = invoke("audit:prune", "--dry-run")
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Would delete 1 audit log entry older than ")
    assert _count(project, "bast_audit_entries") == 2


def test_kept_for_ever_needs_the_option(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUDIT_RETENTION_DAYS", "0")
    _seed_audit(project, 4000)
    result = invoke("audit:prune")
    assert result.exit_code == 2
    assert "Entries are kept for ever (AUDIT_RETENTION_DAYS=0): pass --older-than DAYS to prune." in result.output
    assert _count(project, "bast_audit_entries") == 1


def test_the_change_log(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHANGE_LOG_RETENTION_DAYS", "100")
    _seed_changes(project, 200, 150, 50)
    _seed_audit(project, 200)
    result = invoke("audit:prune", "--change-log", "--yes")  # --yes: needed on MySQL and MariaDB, accepted elsewhere
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Deleted 2 change log entries older than ")
    assert _count(project, "bast_changes") == 1
    assert _count(project, "bast_audit_entries", "action = 'seed'") == 1  # the other table is untouched


def test_the_change_log_kept_for_ever_names_its_setting(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHANGE_LOG_RETENTION_DAYS", "0")
    result = invoke("audit:prune", "--change-log")
    assert result.exit_code == 2
    assert "(CHANGE_LOG_RETENTION_DAYS=0)" in result.output


def test_older_than_must_be_positive(project: Path) -> None:
    result = invoke("audit:prune", "--older-than", "0")
    assert result.exit_code == 2
    assert "--older-than" in result.output


def test_needs_the_audit_feature(project: Path) -> None:
    result = CliRunner().invoke(cli.main, ["--app", "kernelapp:app", "audit:prune"])
    assert result.exit_code != 0
    assert "This command needs the 'audit' feature" in result.output


def test_a_refused_delete_names_the_owner_role(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import bast.database.retention as retention

    async def refused(*_: Any, **__: Any) -> Any:
        raise ProgrammingError("DELETE FROM bast_audit_entries", {}, Exception("permission denied for table bast_audit_entries"))

    monkeypatch.setattr(retention, "prune", refused)
    result = invoke("audit:prune", "--older-than", "30")
    assert result.exit_code == 1
    # CI's MySQL and MariaDB password is `bast`, and the CLI masks the password wherever it appears: `***_audit_entries`.
    assert "permission denied for table" in result.output
    assert "_audit_entries" in result.output
    assert "the role that owns the tables" in result.output
    assert "Traceback" not in result.output


def test_mysql_without_yes_is_refused(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import bast.database.retention as retention

    monkeypatch.setattr(retention, "_dialect", lambda: "mysql")
    result = invoke("audit:prune", "--change-log", "--older-than", "30")
    assert result.exit_code == 2
    assert "pass --yes" in result.output


def test_mysql_with_yes_prunes(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import bast.database.retention as retention

    if not _url(project).startswith("sqlite"):
        pytest.skip("simulates MySQL's committed DDL on SQLite; the MySQL CI job runs the real thing")
    _seed_changes(project, 200, 10)
    monkeypatch.setattr(retention, "_dialect", lambda: "mysql")
    result = invoke("audit:prune", "--change-log", "--older-than", "30", "--yes")
    assert result.exit_code == 0, result.output
    assert _count(project, "bast_changes") == 1


def test_the_help_says_nothing_prunes_on_its_own() -> None:
    result = CliRunner().invoke(cli.main, ["audit:prune", "--help"])
    assert result.exit_code == 0
    assert "only when this command runs" in result.output
