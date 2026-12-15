"""Ticket 17tnw2btr1c: `bast_ai_limits` keyed its app-wide row by a NULL `organization_id`, and a unique key lets
many NULL rows in, so concurrent first `set_ai_limit` calls with no organization could each insert one. The key is
now `NO_ORGANIZATION` (0) and NOT NULL. An app whose database has the table from before gets the change from
`panther migration:create`, and `key_app_wide_ai_limits` (run by `drop_tables_whole`, which every project's
`env.py` calls) puts a data step into that revision before the column is made NOT NULL: the app-wide rows are
merged into one keyed 0, the one in force (a row keyed 0 already, else the lowest-id NULL row, which the old code
read and updated). Its downgrade gives that row its NULL key back once the column allows it.

On the test database (SQLite file, or `TEST_DATABASE_URL`): PostgreSQL, MySQL, MariaDB and SQL Server too."""

import asyncio
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic.operations import ops
from click.testing import CliRunner, Result
from sqlalchemy import Connection, Index, MetaData, Table, insert, inspect, pool, select
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db
from bast.models import registry
from bast.models.base import SqlServerPresent
from bast.models.migrate import drop_tables_whole, key_app_wide_ai_limits
from tests.ai.usage_app import SECRET, WITH_DATABASE, config_package, database_url

APP = "ai_limit_key_app"
TABLE = "bast_ai_limits"
KEY = "uq_bast_ai_limits_organization_id"


def _in_database[T](url: str, work: Callable[[Connection], T]) -> T:
    async def go() -> T:
        engine = create_async_engine(url, poolclass=pool.NullPool)
        try:
            async with engine.begin() as conn:
                return await conn.run_sync(work)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _drop_everything(conn: Connection) -> None:
    metadata = MetaData()
    metadata.reflect(conn)
    metadata.drop_all(conn)


def _old_limits(metadata: MetaData) -> Table:
    """`bast_ai_limits` as PR #162 made it (today's columns, but a nullable key), so a unique index (SQL Server's
    filtered to the rows with a key) that lets any number of NULL rows in."""
    current = registry.metadata.tables[TABLE]
    columns = [column._copy() for column in current.columns]  # pyright: ignore[reportPrivateUsage]
    for column in columns:
        if column.name == "organization_id":
            column.nullable, column.unique = True, False
    table = Table(TABLE, metadata, *columns, sqlite_autoincrement=True)
    Index(
        f"uq_{TABLE}_organization_id",
        table.c.organization_id,
        unique=True,
        mssql_where=SqlServerPresent(("organization_id",)),
    )
    return table


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    """A project with `ai` and `database`, whose database has every table of today's models but `bast_ai_limits`
    as it was before the fix."""
    package = config_package(tmp_path, monkeypatch, WITH_DATABASE, free=False)
    (tmp_path / f"{APP}.py").write_text(
        "from bast import Bast, Settings\n"
        f"app = Bast(features={list(WITH_DATABASE)!r}, settings=Settings(ai_model='default'), "
        f"config_package={package!r})\n"
    )
    url = database_url(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", SECRET.get_secret_value())
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    _in_database(url, _drop_everything)
    try:
        yield tmp_path
    finally:
        sys.modules.pop(APP, None)
        bast_db.reset()
        _in_database(url, _drop_everything)


def _invoke(*args: str) -> Result:
    sys.modules.pop(APP, None)
    result = CliRunner().invoke(cli.main, ["--app", f"{APP}:app", *args])
    bast_db.reset()
    assert result.exit_code == 0, result.output
    return result


def _seed_old_schema(url: str, rows: list[tuple[int | None, int | None]]) -> None:
    """Today's tables but `bast_ai_limits`, which is created as it was, with `rows` (organization, limit) in it."""
    _invoke("migration:create", "-m", "probe")  # loads the app, so the registry holds its tables
    for revision in (Path.cwd() / "migrations" / "versions").glob("*.py"):
        revision.unlink()

    def create(conn: Connection) -> None:
        registry.metadata.create_all(conn, tables=[t for t in registry.metadata.sorted_tables if t.name != TABLE])
        old = _old_limits(MetaData())
        old.create(conn)
        for organization_id, limit in rows:  # one at a time: the ids are in this order
            conn.execute(insert(old).values(organization_id=organization_id, limit_micros=limit))

    _in_database(url, create)


def _limits(conn: Connection) -> list[tuple[int | None, int | None]]:
    table = Table(TABLE, MetaData(), autoload_with=conn)
    rows = conn.execute(select(table.c.organization_id, table.c.limit_micros).order_by(table.c.id))
    return [(row[0], row[1]) for row in rows]


def _key_is_not_null(conn: Connection) -> bool:
    [column] = [c for c in inspect(conn).get_columns(TABLE) if c["name"] == "organization_id"]
    return not column["nullable"]


def test_the_revision_merges_the_app_wide_rows_into_the_one_in_force_keyed_zero(project: Path) -> None:
    url = database_url(project)
    _seed_old_schema(url, [(None, 1_000_000), (7, 5_000_000), (None, 2_000_000), (None, 3_000_000)])
    assert _in_database(url, _limits) == [(None, 1_000_000), (7, 5_000_000), (None, 2_000_000), (None, 3_000_000)]

    _invoke("migration:create", "-m", "ai limit key")
    [revision] = sorted((project / "migrations" / "versions").glob("*.py"))
    source = revision.read_text()
    assert "bast_ai_limits" in source and "op.execute(" in source, source
    assert "from bast" not in source and "import bast" not in source  # a revision imports nothing from Bast
    _invoke("migration:run")

    # The lowest-id app-wide row is the one the old code read (`first()` orders by id) and updated: it is kept.
    assert _in_database(url, _limits) == [(0, 1_000_000), (7, 5_000_000)]
    assert _in_database(url, _key_is_not_null)
    assert "No changes detected" in _invoke("migration:create", "-m", "nothing").output

    _invoke("migration:rollback")
    assert _in_database(url, _limits) == [(None, 1_000_000), (7, 5_000_000)]
    assert not _in_database(url, _key_is_not_null)
    _invoke("migration:run")  # and forward again, from the downgrade's schema
    assert _in_database(url, _limits) == [(0, 1_000_000), (7, 5_000_000)]
    assert _in_database(url, _key_is_not_null)


def test_a_limit_the_old_code_updated_survives_the_merge(project: Path) -> None:
    """Shadow M1: after a race, every later `set_ai_limit` updated the lowest-id row, so it holds the limit set last."""
    url = database_url(project)
    _seed_old_schema(url, [(None, 1_000_000), (None, 0)])

    def lower_the_limit(conn: Connection) -> None:
        table = Table(TABLE, MetaData(), autoload_with=conn)
        oldest = conn.execute(select(table.c.id).order_by(table.c.id).limit(1)).scalar_one()
        conn.execute(table.update().where(table.c.id == oldest).values(limit_micros=50))

    _in_database(url, lower_the_limit)
    _invoke("migration:create", "-m", "ai limit key")
    _invoke("migration:run")
    assert _in_database(url, _limits) == [(0, 50)]  # not the stray row's 0, which would lift the cap


def test_a_row_keyed_zero_already_is_kept_over_the_null_rows(project: Path) -> None:
    """Vera M2: this Bast, deployed before the revision ran, writes the app-wide limit keyed 0: that is the one in
    force, and the NULL rows (no longer read) go, rather than collide with it on the key."""
    url = database_url(project)
    _seed_old_schema(url, [(None, 1_000_000), (0, 9_000_000), (None, 2_000_000), (7, 5_000_000)])
    _invoke("migration:create", "-m", "ai limit key")
    _invoke("migration:run")
    assert _in_database(url, _limits) == [(0, 9_000_000), (7, 5_000_000)]


def test_a_database_with_no_app_wide_row_migrates_too(project: Path) -> None:
    url = database_url(project)
    _seed_old_schema(url, [(7, 5_000_000)])
    _invoke("migration:create", "-m", "ai limit key")
    _invoke("migration:run")
    assert _in_database(url, _limits) == [(7, 5_000_000)]
    assert _in_database(url, _key_is_not_null)


def _alter_key(nullable: bool, table: str = TABLE, column: str = "organization_id") -> ops.ModifyTableOps:
    return ops.ModifyTableOps(table, [ops.AlterColumnOp(table, column, modify_nullable=nullable, existing_nullable=not nullable)])


def _script(upgrade: list[Any], downgrade: list[Any]) -> ops.MigrationScript:
    return ops.MigrationScript("rev", ops.UpgradeOps(ops=upgrade), ops.DowngradeOps(ops=downgrade))


def test_the_data_step_goes_before_the_key_becomes_not_null_and_after_it_allows_null_again() -> None:
    script = _script([_alter_key(False)], [_alter_key(True)])
    key_app_wide_ai_limits(script)
    [keyed_wins, oldest_wins, rekey, altered] = script.upgrade_ops_list[0].ops
    for delete in (keyed_wins, oldest_wins):
        assert isinstance(delete, ops.ExecuteSQLOp) and str(delete.sqltext).startswith("DELETE FROM bast_ai_limits")
    assert isinstance(rekey, ops.ExecuteSQLOp) and str(rekey.sqltext).startswith("UPDATE bast_ai_limits")
    assert isinstance(altered, ops.ModifyTableOps)
    [restored, unkey] = script.downgrade_ops_list[0].ops
    assert isinstance(restored, ops.ModifyTableOps) and isinstance(unkey, ops.ExecuteSQLOp)


def _kinds(op: ops.MigrateOperation) -> list[str]:
    assert isinstance(op, ops.ModifyTableOps)
    return [type(inner).__name__ for inner in op.ops]


def test_the_key_is_dropped_before_the_column_changes_and_created_after() -> None:
    """Written whether autogenerate wrote it or not (on SQL Server it does not): SQL Server refuses to alter a
    column an index or constraint is on (error 5074). Autogenerate's own key operations are not kept twice."""
    upgrade = _alter_key(False)
    upgrade.ops = [*upgrade.ops, ops.DropIndexOp(KEY, TABLE), ops.CreateUniqueConstraintOp(KEY, TABLE, ["organization_id"])]
    script = _script([upgrade], [_alter_key(True)])  # the downgrade as SQL Server's autogenerate writes it
    key_app_wide_ai_limits(script)
    assert _kinds(script.upgrade_ops_list[0].ops[-1]) == ["DropIndexOp", "AlterColumnOp", "CreateUniqueConstraintOp"]
    restored = script.downgrade_ops_list[0].ops[0]
    assert _kinds(restored) == ["DropConstraintOp", "AlterColumnOp", "CreateIndexOp"]
    assert isinstance(restored, ops.ModifyTableOps)
    index = restored.ops[-1]
    assert isinstance(index, ops.CreateIndexOp) and index.unique
    assert str(index.kw["mssql_where"]) == "[organization_id] IS NOT NULL"


def test_drop_tables_whole_writes_the_data_step_so_existing_env_files_get_it() -> None:
    """Cody M1: a project's `env.py` is written once and never overwritten, and every one calls `drop_tables_whole`."""
    script = _script([_alter_key(False)], [_alter_key(True)])
    drop_tables_whole(script)
    assert [type(op).__name__ for op in script.upgrade_ops_list[0].ops] == [
        "ExecuteSQLOp", "ExecuteSQLOp", "ExecuteSQLOp", "ModifyTableOps"
    ]
    assert [type(op).__name__ for op in script.downgrade_ops_list[0].ops] == ["ModifyTableOps", "ExecuteSQLOp"]


def test_the_template_env_file_is_unchanged_by_this_fix() -> None:
    """The step must not run twice (once from `drop_tables_whole`, once from the template)."""
    from importlib.resources import files

    assert "key_app_wide_ai_limits" not in (files("bast.migrations") / "env.py.tmpl").read_text()


@pytest.mark.parametrize(
    "unrelated",
    [
        _alter_key(False, table="orders"),
        _alter_key(False, column="limit_micros"),
        _alter_key(True),  # an upgrade that makes the key nullable is not this change
        ops.CreateTableOp(TABLE, []),  # a new table has no rows to merge
    ],
)
def test_other_revisions_are_left_alone(unrelated: Any) -> None:
    script = _script([unrelated], [])
    key_app_wide_ai_limits(script)
    assert script.upgrade_ops_list[0].ops == [unrelated]
