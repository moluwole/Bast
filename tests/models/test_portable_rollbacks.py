"""The downgrade of a dropped table or column is written with Bast's own types (17tnw2bv8eh).

`panther migration:create` used to rebuild a dropped table or column, in the downgrade, from the types the database
it ran on reflects (`sa.DATETIME()`, `sa.INTEGER()`, a 36-character string for a public id, an unnamed primary key),
so a revision generated on SQLite could not be rolled back on PostgreSQL (`type "datetime" does not exist`), and the
other way round. Now the downgrade carries the types Bast's models render, so the revision migrates, rolls back and
migrates again on every database, and nothing is left over.

Each scenario is generated on one database and round-tripped on it; with a test database that is not SQLite
(`TEST_DATABASE_URL`), also generated on SQLite and round-tripped there, and, for an app's own table and column,
generated there and round-tripped on SQLite.
"""

import asyncio
import os
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import (
    BigInteger,
    Column,
    Connection,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    String,
    Table,
    Text,
    pool,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db
from bast.models import registry

PROJECT_MODULES = ("xapp", "xmodels", "config", "config.app")

MODELS = """
import datetime
import decimal
from typing import Any, Literal

from bast import Model, field
from bast.auth.models import User


class AccountFields(Model, abstract=True):
    must_change_password: bool = False


class Gadget(Model):
    owner: User
    name: str = field(max_length=40, unique=True)
    notes: str = ""
    count: int = 0
    active: bool = True
    price: decimal.Decimal = decimal.Decimal("0")
    ratio: float = 0.0
    seen_at: datetime.datetime | None = None
    born: datetime.date | None = None
    kind: Literal["a", "bb"] = "a"
    data: dict[str, Any] | None = None
"""

WITHOUT_GADGETS = """
from bast import Model


class AccountFields(Model, abstract=True):
    pass
"""

EXTENDED_APP = """
from bast import Bast, Settings
from bast.auth.models import User

from xmodels import AccountFields

app = Bast(modules=["xmodels"], settings=Settings(), model_extensions={User: AccountFields})
"""

PLAIN_APP = """
from bast import Bast, Settings

app = Bast(modules=["xmodels"], settings=Settings())
"""

FEATURES = "features = ['database', 'auth']\npublic_ids = 'uid'\n"
WITH_ORGANIZATIONS = "features = ['database', 'auth', 'organizations']\npublic_ids = 'uid'\n"

# What a database reflects, never what Bast's models render: a column whose own type is an upper-case SQL name or a
# dialect's (Bast writes `sa.BigInteger()`, `sa.String(...)`, `sa.JSON()`, dialect types only as variants), or
# a database default in one database's spelling.
REFLECTED_ONLY = re.compile(
    r"sa\.Column\('\w+', (sa\.(?!JSON\()[A-Z_]+\(|postgresql\.|sqlite\.|mssql\.|mysql\.)|"
    r"CURRENT_TIMESTAMP\)'|text\('now\(\)'\)|text\(\"'0'\"\)|text\('false'\)"
)


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path}/rollbacks.db"


def _test_url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or _sqlite_url(tmp_path)


def _on_database[T](url: str, work: Callable[[Connection], T]) -> T:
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
    if conn.dialect.name == "postgresql":  # a dropped column's enum type stays: the tests' own ones go too
        for name in ("legacy_kind", "legacy_tag", "users_extra"):
            conn.exec_driver_sql(f"DROP TYPE IF EXISTS {name}")
        conn.exec_driver_sql("DROP SEQUENCE IF EXISTS shared_no, own_seq")


def _tables(url: str) -> set[str]:
    return _on_database(url, lambda conn: set(sa_inspect(conn).get_table_names()))


def _columns(url: str, table: str) -> set[str]:
    return _on_database(url, lambda conn: {column["name"] for column in sa_inspect(conn).get_columns(table)})


def _purge() -> None:
    for name in PROJECT_MODULES:
        sys.modules.pop(name, None)


def _fresh_app_modules() -> None:
    """Forget the app, its models and its config, so the next command builds them afresh from the files (a model
    is declared once: the app's own are unregistered first)."""
    for name, model in list(registry.models.items()):
        if model.__module__ == "xmodels":
            registry.unregister(name)
    _purge()


def _urls(tmp_path: Path) -> list[str]:
    urls = [_sqlite_url(tmp_path)]
    if _test_url(tmp_path) != urls[0]:
        urls.append(_test_url(tmp_path))
    return urls


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_KEY", "portable-rollback-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "xapp:app")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    _purge()
    for url in _urls(tmp_path):
        _on_database(url, _drop_everything)
    try:
        yield tmp_path
    finally:
        _purge()
        bast_db.reset()
        for url in _urls(tmp_path):
            _on_database(url, _drop_everything)


def _use(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    bast_db.reset()
    monkeypatch.setenv("DATABASE_URL", url)


def invoke(*args: str) -> Result:
    _fresh_app_modules()
    return CliRunner().invoke(cli.main, list(args))


def ok(*args: str) -> Result:
    result = invoke(*args)
    assert result.exit_code == 0, (result.output, result.exception)
    return result


def _revisions(project: Path) -> list[Path]:
    return sorted((project / "migrations" / "versions").glob("*.py"), key=lambda path: path.stat().st_mtime_ns)


def _write(project: Path, *, config: str, models: str, app: str) -> None:
    (project / "config" / "app.py").write_text(config)
    (project / "xmodels.py").write_text(models)
    (project / "xapp.py").write_text(app)


def _downgrade(revision: Path) -> str:
    return revision.read_text().split("def downgrade", 1)[1]


def _generate_app_drops(project: Path) -> str:
    """On the current database: the first revision (a gadgets table, a users column from an extension), migrated;
    then the revision that drops both. Returns that revision's downgrade."""
    _write(project, config=FEATURES, models=MODELS, app=EXTENDED_APP)
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    _write(project, config=FEATURES, models=WITHOUT_GADGETS, app=PLAIN_APP)
    ok("migration:create", "-m", "drops", "--allow-drop-tables")
    return _downgrade(_revisions(project)[-1])


def _round_trip_app_drops(project: Path, url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """On `url`, from nothing: migrate, roll the drops back, migrate again; nothing changed, nothing left after a reset."""
    _use(url, monkeypatch)
    ok("migration:run")
    assert "gadgets" not in _tables(url)
    ok("migration:rollback")
    assert "gadgets" in _tables(url)
    assert "must_change_password" in _columns(url, "users")
    ok("migration:run")
    assert "gadgets" not in _tables(url)
    assert "must_change_password" not in _columns(url, "users")
    again = ok("migration:create", "-m", "nothing changed", "--allow-drop-tables")
    assert "No changes detected" in again.output, _revisions(project)[-1].read_text()
    ok("migration:reset", "--yes")
    assert _tables(url) <= {"alembic_version"}


def test_the_downgrade_of_an_app_s_dropped_table_and_column_carries_bast_types(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(_test_url(tmp_path), monkeypatch)
    downgrade = _generate_app_drops(project)
    assert not REFLECTED_ONLY.search(downgrade), (REFLECTED_ONLY.search(downgrade), downgrade)
    assert "name=op.f('pk_gadgets')" in downgrade, downgrade
    assert "sqlite_autoincrement=True" in downgrade, downgrade
    assert "sa.BigInteger().with_variant(sa.Integer(), 'sqlite')" in downgrade, downgrade
    assert 'sa.DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")' in downgrade, downgrade
    assert "server_default='0'" in downgrade, downgrade  # must_change_password, as Bast writes a boolean default
    _round_trip_app_drops(project, _test_url(tmp_path), monkeypatch)


@pytest.mark.parametrize("generated_on", ["sqlite", "test database"])
def test_a_revision_dropping_an_app_s_table_and_column_rolls_back_on_another_database(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, generated_on: str
) -> None:
    if _test_url(tmp_path) == _sqlite_url(tmp_path):
        pytest.skip("needs a TEST_DATABASE_URL that is not SQLite")
    source, target = _sqlite_url(tmp_path), _test_url(tmp_path)
    if generated_on != "sqlite":
        source, target = target, source
    _use(source, monkeypatch)
    _generate_app_drops(project)
    _round_trip_app_drops(project, target, monkeypatch)


def _generate_organizations(project: Path) -> str:
    """The ticket's case, on the current database: a first revision without organizations, migrated; then the one
    that turns organizations on for empty tables and drops `user_roles`. Returns that revision's downgrade."""
    _write(project, config=FEATURES, models=WITHOUT_GADGETS, app=PLAIN_APP)
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    _write(project, config=WITH_ORGANIZATIONS, models=WITHOUT_GADGETS, app=PLAIN_APP)
    ok("migration:create", "-m", "organizations", "--allow-drop-tables")
    return _downgrade(_revisions(project)[-1])


def _round_trip_organizations(project: Path, url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _use(url, monkeypatch)
    ok("migration:run")
    assert "user_roles" not in _tables(url)
    ok("migration:rollback")
    assert "user_roles" in _tables(url)
    ok("migration:run")
    assert "user_roles" not in _tables(url)
    again = ok("migration:create", "-m", "nothing changed", "--allow-drop-tables")
    assert "No changes detected" in again.output, _revisions(project)[-1].read_text()
    ok("migration:reset", "--yes")
    assert _tables(url) <= {"alembic_version"}


def test_turning_organizations_on_rebuilds_user_roles_from_bast_s_own_definition(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(_test_url(tmp_path), monkeypatch)
    downgrade = _generate_organizations(project)
    user_roles = downgrade.split("create_table('user_roles'", 1)[1].split("\n    )", 1)[0]
    assert not REFLECTED_ONLY.search(user_roles), user_roles
    assert "name=op.f('pk_user_roles')" in user_roles, user_roles
    assert "sqlite_autoincrement=True" in user_roles, user_roles
    assert "postgresql.UUID(as_uuid=True)" in user_roles, user_roles  # its public id, as Bast's model renders it
    _round_trip_organizations(project, _test_url(tmp_path), monkeypatch)


def test_turning_organizations_on_generated_on_sqlite_rolls_back_on_another_database(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ticket's case. Generated elsewhere, this revision does not yet run on SQLite: it adds foreign keys, and only
    a revision generated on SQLite is written in batch mode (17tnw2bv8jw)."""
    if _test_url(tmp_path) == _sqlite_url(tmp_path):
        pytest.skip("needs a TEST_DATABASE_URL that is not SQLite")
    source, target = _sqlite_url(tmp_path), _test_url(tmp_path)
    _use(source, monkeypatch)
    _generate_organizations(project)
    _round_trip_organizations(project, target, monkeypatch)


def _legacy_table(dialect: str) -> Table:
    """A table an app took over (a legacy or ported schema): a binary column, a SMALLINT and a plain INTEGER, which
    have portable SQLAlchemy types, and a column with none on `dialect`: a native enum (PostgreSQL, MySQL, MariaDB),
    SQL Server's UNIQUEIDENTIFIER, or a database default Bast does not write (SQLite)."""
    from sqlalchemy import DateTime, Enum, SmallInteger, text
    from sqlalchemy.dialects import mssql, postgresql

    def enum() -> Column[Any]:
        return Column("kind", Enum("a", "b", name="legacy_kind"))

    # Each also has a default with a colon in it, which `sa.text` would read as a parameter (`:id`).
    mysql_columns = [
        enum(),
        Column("stamp", DateTime(), server_default=text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"), nullable=False),
        Column("note", String(9), server_default=text("(concat('x', '\\:id'))")),
    ]
    extra: dict[str, list[Column[Any]]] = {
        "postgresql": [
            enum(),
            Column("tags", postgresql.ARRAY(Enum("a", "b", name="legacy_tag"))),
            Column("note", String(9), server_default=text("('x ' || '\\:id')")),
        ],
        "mysql": mysql_columns,
        # MariaDB reads that expression default back as none: the column would come back as a Bast string.
        "mariadb": mysql_columns[:2],
        "mssql": [Column("kind", mssql.UNIQUEIDENTIFIER()), Column("note", String(9), server_default=text("('x' + '\\:id')"))],
    }
    sqlite_columns = [Column("kind", String(9), server_default=text("('a' || '\\:id')"))]
    return Table(
        "legacy",
        MetaData(),
        Column("id", Integer, primary_key=True),
        Column("photo", LargeBinary),
        Column("small", SmallInteger),
        Column("n", Integer),
        *extra.get(dialect, sqlite_columns),
    )


def _dialect_of(url: str) -> str:
    return _on_database(url, lambda conn: "mariadb" if getattr(conn.dialect, "is_mariadb", False) else conn.dialect.name)


def _create_legacy(url: str) -> None:
    dialect = _dialect_of(url)
    _on_database(url, lambda conn: _legacy_table(dialect).metadata.create_all(conn))
    if dialect == "sqlite":  # SQLite's own spelling of the string 'abc' (SQLAlchemy would write it in parentheses)
        _on_database(url, lambda conn: conn.exec_driver_sql("ALTER TABLE legacy ADD COLUMN word VARCHAR(9) DEFAULT abc"))


def _legacy_types(url: str) -> dict[str, tuple[str, str | None]]:
    """The legacy table's columns but its id, as its database writes them: each type and database default."""

    def default(conn: Connection, sql: str | None) -> str | None:
        # SQLite's `DEFAULT abc` is the string 'abc': the rollback writes it so.
        if conn.dialect.name == "sqlite" and sql is not None and re.fullmatch(r"\w+", sql):
            return f"'{sql}'"
        return sql

    def read(conn: Connection) -> dict[str, tuple[str, str | None]]:
        return {
            column["name"]: (str(column["type"].compile(dialect=conn.dialect)), default(conn, column.get("default")))
            for column in sa_inspect(conn).get_columns("legacy")
        }

    types = _on_database(url, read)
    # An integer primary key comes back as Bast's id, a BIGINT (INTEGER on SQLite): Bast's rule for any key (17tnw2bv8eh).
    types.pop("id", None)
    return types


def _generate_legacy_drop(project: Path, url: str) -> Result:
    """On `url`: the first revision, migrated; a legacy table no model declares; the revision that drops it."""
    _write(project, config=FEATURES, models=WITHOUT_GADGETS, app=PLAIN_APP)
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    _create_legacy(url)
    return ok("migration:create", "-m", "drop legacy", "--allow-drop-tables")


def test_dropping_a_column_with_no_portable_type_writes_the_revision_and_rolls_back_on_its_database(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = _test_url(tmp_path)
    _use(url, monkeypatch)
    created = _generate_legacy_drop(project, url)
    name = {"postgresql": "PostgreSQL", "mysql": "MySQL", "mariadb": "MariaDB", "mssql": "SQL Server"}.get(
        _dialect_of(url), "SQLite"
    )
    assert f"WARNING: the rollback of dropping legacy.kind puts it back as {name} stores it" in created.output, created.output
    for portable in ("legacy.photo", "legacy.small", "legacy.n"):
        assert f"dropping {portable} " not in created.output, created.output
    downgrade = _downgrade(_revisions(project)[-1])
    note = next(line.strip() for line in downgrade.splitlines() if line.strip().startswith("# Bast: legacy."))
    assert "legacy.kind" in note and f"back as {name} stores it" in note, downgrade
    assert "sa.LargeBinary()" in downgrade and "sa.SmallInteger()" in downgrade, downgrade

    before = _legacy_types(url)
    ok("migration:run")
    assert "legacy" not in _tables(url)
    ok("migration:rollback")
    assert _legacy_types(url) == before
    ok("migration:run")
    assert "legacy" not in _tables(url)
    again = ok("migration:create", "-m", "nothing changed", "--allow-drop-tables")
    assert "No changes detected" in again.output, _revisions(project)[-1].read_text()
    ok("migration:reset", "--yes")
    assert _tables(url) <= {"alembic_version", "legacy"}  # no revision created `legacy`: the reset puts it back
    assert _legacy_types(url) == before


def test_a_rollback_that_falls_back_stops_on_another_database_before_any_change(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if _test_url(tmp_path) == _sqlite_url(tmp_path):
        pytest.skip("needs a TEST_DATABASE_URL that is not SQLite")
    source, target = _sqlite_url(tmp_path), _test_url(tmp_path)
    _use(source, monkeypatch)
    _generate_legacy_drop(project, source)
    _use(target, monkeypatch)
    _create_legacy(target)  # the table the revision drops, as the app has it there
    ok("migration:run")
    assert "legacy" not in _tables(target)
    stopped = invoke("migration:rollback")
    assert stopped.exit_code == 1, (stopped.output, stopped.exception)
    name = {"postgresql": "PostgreSQL", "mysql": "MySQL", "mariadb": "MariaDB", "mssql": "SQL Server"}[_dialect_of(target)]
    assert "generated on SQLite" in stopped.output and f"This database is {name}." in stopped.output, stopped.output
    assert "Traceback" not in stopped.output, stopped.output
    assert "legacy" not in _tables(target)  # nothing changed


_EXTRA_COLUMN = {
    "sqlite": ["ALTER TABLE users ADD COLUMN extra VARCHAR(9) DEFAULT ('a' || 'b')"],
    "postgresql": ["CREATE TYPE users_extra AS ENUM ('a', 'b')", "ALTER TABLE users ADD COLUMN extra users_extra"],
    "mysql": ["ALTER TABLE users ADD COLUMN extra ENUM('a', 'b')"],
    "mariadb": ["ALTER TABLE users ADD COLUMN extra ENUM('a', 'b')"],
    "mssql": ["ALTER TABLE users ADD extra UNIQUEIDENTIFIER NULL"],
}
"""A column an app added to a table Bast declares, with no form that works on every database there."""


def test_dropping_one_column_with_no_portable_form_writes_the_revision_and_rolls_back_on_its_database(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The column comes back with `add_column` (in batch mode on SQLite), its note above it, the check first."""
    url = _test_url(tmp_path)
    dialect = _dialect_of(url)
    _use(url, monkeypatch)
    _write(project, config=FEATURES, models=WITHOUT_GADGETS, app=PLAIN_APP)
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    for statement in _EXTRA_COLUMN[dialect]:
        _on_database(url, lambda conn, statement=statement: conn.exec_driver_sql(statement))
    try:
        created = ok("migration:create", "-m", "drop extra")
        assert "WARNING: the rollback of dropping users.extra puts it back as" in created.output, created.output
        downgrade = _downgrade(_revisions(project)[-1])
        lines = [line.strip() for line in downgrade.splitlines()]
        added = next(index for index, line in enumerate(lines) if "add_column(sa.Column('extra'" in line or "add_column('users', sa.Column('extra'" in line)
        assert lines[added - 1].startswith("# Bast: users.extra comes back as"), downgrade
        assert downgrade.index("bast_database not in") < downgrade.index("add_column"), downgrade

        def extra_type(conn: Connection) -> tuple[str, str | None]:
            column = next(column for column in sa_inspect(conn).get_columns("users") if column["name"] == "extra")
            return str(column["type"].compile(dialect=conn.dialect)), column.get("default")

        before = _on_database(url, extra_type)
        ok("migration:run")
        assert "extra" not in _columns(url, "users")
        ok("migration:rollback")
        assert _on_database(url, extra_type) == before
        ok("migration:run")
        again = ok("migration:create", "-m", "nothing changed")
        assert "No changes detected" in again.output, _revisions(project)[-1].read_text()
    finally:
        _on_database(url, _drop_everything)


def test_a_column_sqlite_reads_back_with_no_type_is_refused_and_no_revision_is_written(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = _sqlite_url(tmp_path)
    _use(url, monkeypatch)
    _write(project, config=FEATURES, models=WITHOUT_GADGETS, app=PLAIN_APP)
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    _on_database(url, lambda conn: conn.exec_driver_sql("CREATE TABLE legacy (id INTEGER PRIMARY KEY, photo)"))
    count = len(_revisions(project))
    refused = invoke("migration:create", "-m", "drop legacy", "--allow-drop-tables")
    assert refused.exit_code == 1, (refused.output, refused.exception)
    assert "legacy.photo" in refused.output and "no type" in refused.output, refused.output
    assert len(_revisions(project)) == count


def _user_roles_drop(role_type: Any) -> Any:
    """A revision that drops `user_roles`, as autogenerate writes it from a database that reflects `role` as
    `role_type` (its downgrade, the reverse, recreates the reflected table)."""
    from alembic.operations import ops

    reflected = Table(
        "user_roles",
        MetaData(),
        Column("id", Integer, primary_key=True),
        Column("user_id", Integer, nullable=False),
        Column("role", role_type, nullable=False),
        Column("uid", String(36), nullable=False),
    )
    upgrade = ops.UpgradeOps(ops=[ops.DropTableOp.from_table(reflected)])
    return ops.MigrationScript("rev", upgrade, upgrade.reverse())


def test_a_bast_module_s_table_is_rebuilt_from_bast_s_definition_not_from_reflection() -> None:
    from bast.auth.models import UserRole
    from bast.models.migrate import portable_rollbacks

    before = dict(vars(UserRole.__bast__))
    script = _user_roles_drop(Text())  # unbounded text: the general rules would keep it so
    portable_rollbacks([script], features=frozenset({"database", "auth", "organizations"}), public_ids="uid", dialect="sqlite")
    [create] = script.downgrade_ops.ops
    columns: dict[str, Any] = {
        column.name: cast("Column[Any]", column).type for column in create.columns if isinstance(column, Column)
    }
    assert isinstance(columns["role"], String) and columns["role"].length == 64  # Bast's `max_length=64`
    assert type(columns["uid"]).__name__ == "PortableUUID"
    assert {name: value for name, value in vars(UserRole.__bast__).items()} == before  # the model is left as it was


def test_rebuilding_from_bast_s_definition_leaves_the_model_s_caches_alone() -> None:
    from bast.auth.models import UserRole
    from bast.models.migrate import portable_rollbacks

    info = UserRole.__bast__
    sentinel = object()
    info.schemas["probe"] = sentinel  # pyright: ignore[reportArgumentType]
    info.adapters["probe"] = sentinel  # pyright: ignore[reportArgumentType]
    fields, tenant, public_id = dict(info.fields), info.tenant, info.public_id
    try:
        portable_rollbacks(
            [_user_roles_drop(Text())],
            features=frozenset({"database", "auth", "organizations"}),
            public_ids="uid",
            dialect="sqlite",
        )
        assert UserRole.__bast__ is info
        assert info.schemas.get("probe") is sentinel and info.adapters.get("probe") is sentinel
        assert (dict(info.fields), info.tenant, info.public_id) == (fields, tenant, public_id)
    finally:
        info.schemas.pop("probe", None)
        info.adapters.pop("probe", None)


def _downgrade_of_dropping(dialect: str, *columns: Any, public_ids: str | None = "uid") -> str:
    """The downgrade code `migration:create` writes for dropping a table `things` that `dialect` reflects with
    `columns` (after `id`), as Alembic renders it with Bast's `render_item`."""
    from alembic.autogenerate import render_python_code
    from alembic.operations import ops

    from bast.models.migrate import portable_rollbacks, render_item

    reflected = Table("things", MetaData(), Column("id", Integer, primary_key=True), *columns)
    upgrade = ops.UpgradeOps(ops=[ops.DropTableOp.from_table(reflected)])
    script = ops.MigrationScript("rev", upgrade, upgrade.reverse())
    portable_rollbacks([script], features=frozenset({"database"}), public_ids=public_ids, dialect=dialect)
    assert script.downgrade_ops is not None
    return render_python_code(script.downgrade_ops, render_item=render_item)


BOOLEAN_CODE = "sa.Boolean()"
TEXT_CODE = "sa.Text().with_variant(mysql.TEXT(charset='utf8mb4', collation='utf8mb4_bin'), 'mariadb')"
UUID_CODE = "sa.String(36).with_variant(postgresql.UUID(as_uuid=True), 'postgresql')"
DATETIME_CODE = 'sa.DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")'
UTC_NOW_CODE = "server_default=sa.text({'postgresql': 'now()'"


def _reflected_cases() -> list[Any]:
    from sqlalchemy import BigInteger, DateTime, Float, Numeric, text
    from sqlalchemy.dialects import mssql, mysql, postgresql

    def col(type_: Any, default: str | None = None, *, name: str = "c", unique: bool = False) -> Column[Any]:
        return Column(name, type_, server_default=None if default is None else text(default), unique=unique)

    return [
        pytest.param("mysql", col(mysql.TINYINT(display_width=1), "'0'"), (BOOLEAN_CODE, "server_default='0'"), id="mysql-tinyint1"),
        pytest.param("mssql", col(mssql.BIT(), "((1))"), (BOOLEAN_CODE, "server_default='1'"), id="mssql-bit"),
        pytest.param("postgresql", col(postgresql.BOOLEAN(), "false"), (BOOLEAN_CODE, "server_default='0'"), id="pg-false"),
        pytest.param("postgresql", col(postgresql.UUID()), (UUID_CODE,), id="pg-uuid"),
        pytest.param("postgresql", col(postgresql.JSONB()), ("sa.JSON().with_variant(postgresql.JSONB(",), id="pg-jsonb"),
        pytest.param("mssql", col(mssql.DATETIME2(precision=6), "(sysutcdatetime())"), (DATETIME_CODE, UTC_NOW_CODE), id="mssql-datetime2"),
        pytest.param("mysql", col(mysql.DATETIME(fsp=6), "utc_timestamp(6)"), (DATETIME_CODE, UTC_NOW_CODE), id="mysql-datetime"),
        pytest.param("postgresql", col(postgresql.TIMESTAMP(timezone=True), "now()"), (DATETIME_CODE, UTC_NOW_CODE), id="pg-now"),
        pytest.param("mssql", col(mssql.NVARCHAR(None)), ("sa.Text()",), id="mssql-nvarchar-max"),
        pytest.param("postgresql", col(postgresql.TEXT()), (TEXT_CODE,), id="pg-text"),
        pytest.param(
            "postgresql",
            col(postgresql.VARCHAR(20), "'active'::character varying"),
            ("sa.String(length=20)", "Latin1_General_100_CS_AS_SC", "server_default='active'"),
            id="pg-cast-default",
        ),
        pytest.param(
            "mssql", col(mssql.NVARCHAR(40), unique=True), ("sa.String(length=40)", "Latin1_General_100_BIN2"), id="keyed-exact"
        ),
        pytest.param("sqlite", col(String(36), name="uid"), (UUID_CODE,), id="sqlite-public-id"),
        pytest.param("sqlite", col(String(36), name="token"), ("sa.String(length=36)",), id="sqlite-other-36"),
        pytest.param("postgresql", col(BigInteger(), "0"), ("sa.BigInteger()", "server_default='0'"), id="pg-bigint"),
        pytest.param("sqlite", col(Integer()), ("sa.BigInteger().with_variant(sa.Integer(), 'sqlite')",), id="sqlite-integer"),
        pytest.param(
            "postgresql", col(Numeric(18, 2), "0.00"), ("sa.Numeric(precision=18, scale=2)", "server_default='0.00'"), id="pg-numeric"
        ),
        pytest.param("mssql", col(Float(), "((0.5))"), ("sa.Float()", "server_default='0.5'"), id="mssql-float"),
        pytest.param("mysql", col(DateTime()), (DATETIME_CODE,), id="mysql-plain-datetime"),
        pytest.param("sqlite", col(String(5), "'it''s'"), ("server_default=\"it's\"",), id="doubled-quote"),
        pytest.param("postgresql", col(postgresql.VARCHAR(5), "NULL::character varying"), ("nullable=True)",), id="default-null"),
    ]


@pytest.mark.parametrize(("dialect", "column", "expected"), _reflected_cases())
def test_each_database_s_reflected_type_and_default_comes_back_as_bast_s(dialect: str, column: Any, expected: tuple[str, ...]) -> None:
    code = _downgrade_of_dropping(dialect, column)
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line or "sa.Column('uid'" in line or "sa.Column('token'" in line)
    for part in expected:
        assert part in line, line
    if column.server_default is not None and "NULL" in str(column.server_default.arg):
        assert "server_default" not in line, line
    assert "name=op.f('pk_things')" in code and "sqlite_autoincrement=True" in code, code


def _portable_generic_cases() -> list[Any]:
    from sqlalchemy import SmallInteger
    from sqlalchemy.dialects import mssql, mysql, postgresql

    return [
        # A Bast `int` is a BIGINT; a narrower integer is only an id on SQLite, where every id is an INTEGER. Off
        # SQLite, a plain INTEGER or SMALLINT has SQLAlchemy's own portable type, which writes it back the same.
        pytest.param("postgresql", Column("c", Integer()), "sa.Integer()", id="pg-integer"),
        pytest.param("mysql", Column("c", mysql.INTEGER()), "sa.Integer()", id="mysql-integer"),
        # MariaDB reads an integer back with its display width, which changes nothing it stores.
        pytest.param("mariadb", Column("c", mysql.INTEGER(display_width=11)), "sa.Integer()", id="mariadb-integer"),
        pytest.param("mariadb", Column("c", mysql.SMALLINT(display_width=6)), "sa.SmallInteger()", id="mariadb-smallint"),
        pytest.param("mariadb", Column("c", mysql.BLOB()), "sa.LargeBinary()", id="mariadb-blob"),
        pytest.param("mssql", Column("c", SmallInteger()), "sa.SmallInteger()", id="mssql-smallint"),
        pytest.param("postgresql", Column("c", postgresql.SMALLINT()), "sa.SmallInteger()", id="pg-smallint"),
        pytest.param("sqlite", Column("c", SmallInteger()), "sa.SmallInteger()", id="sqlite-smallint"),
        pytest.param("postgresql", Column("c", postgresql.BYTEA()), "sa.LargeBinary()", id="pg-bytea"),
        pytest.param("sqlite", Column("c", LargeBinary()), "sa.LargeBinary()", id="sqlite-blob"),
        pytest.param("mysql", Column("c", mysql.BLOB()), "sa.LargeBinary()", id="mysql-blob"),
        pytest.param("mssql", Column("c", mssql.VARBINARY("max")), "sa.LargeBinary()", id="mssql-varbinary-max"),
    ]


@pytest.mark.parametrize(("dialect", "column", "expected"), _portable_generic_cases())
def test_a_type_with_a_portable_sqlalchemy_form_comes_back_in_it_with_no_guard(
    dialect: str, column: Any, expected: str
) -> None:
    code, fallbacks = _rollback_of_dropping(dialect, column)
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line)
    assert expected in line, line
    assert fallbacks == []
    assert "Bast:" not in code, code


def _fallback_cases() -> list[Any]:
    from sqlalchemy import BigInteger, Enum, Identity, text
    from sqlalchemy.dialects import mssql, mysql, postgresql

    return [
        pytest.param("postgresql", Column("c", Enum("a", "b", name="kind")), "postgresql.ENUM('a', 'b', name='kind'", "type", id="pg-enum"),
        pytest.param("mysql", Column("c", mysql.ENUM("a", "b")), "mysql.ENUM('a', 'b')", "type", id="mysql-enum"),
        pytest.param("mssql", Column("c", mssql.UNIQUEIDENTIFIER()), "mssql.UNIQUEIDENTIFIER()", "type", id="mssql-uniqueidentifier"),
        # Not the very type on MySQL: a MEDIUMBLOB would come back as a (smaller) BLOB.
        pytest.param("mysql", Column("c", mysql.MEDIUMBLOB()), "mysql.MEDIUMBLOB()", "type", id="mysql-mediumblob"),
        pytest.param("postgresql", Column("c", postgresql.INTERVAL()), "postgresql.INTERVAL()", "type", id="pg-interval"),
        # A bounded binary: `sa.LargeBinary(n)` has a length only on MySQL and MariaDB.
        pytest.param("mssql", Column("c", mssql.VARBINARY(16)), "mssql.VARBINARY(length=16)", "type", id="mssql-varbinary-n"),
        pytest.param("mysql", Column("c", mysql.VARBINARY(16)), "VARBINARY(length=16)", "type", id="mysql-varbinary-n"),
        pytest.param("mariadb", Column("c", mysql.ENUM("a", "b")), "mysql.ENUM('a', 'b')", "type", id="mariadb-enum"),
        pytest.param(
            "postgresql", Column("c", BigInteger(), server_default=text("nextval('seq')")), "nextval('seq')", "default", id="expression-default"
        ),
        # SQLite reads an expression default back without the parentheses it must be written with.
        pytest.param("sqlite", Column("c", String(9), server_default=text("'a' || 'b'")), "('a' || 'b')", "default", id="concatenation"),
        pytest.param("sqlite", Column("c", String(9), server_default=text("'''lead'")), "lead'", "default", id="leading-quote"),
        # MySQL and MariaDB refuse a literal DEFAULT on TEXT and JSON (error 1101): Bast never writes one there.
        pytest.param("postgresql", Column("c", postgresql.TEXT(), server_default=text("'x'::text")), "::text", "default", id="text-default"),
        pytest.param("postgresql", Column("c", postgresql.JSONB(), server_default=text("'{}'::jsonb")), "::jsonb", "default", id="json-default"),
        pytest.param("mssql", Column("c", BigInteger(), Identity(start=1, increment=1)), "sa.Identity(", "identity", id="identity-not-key"),
        # A binary default: MySQL and MariaDB refuse a literal one on a BLOB, and SQLite would store PostgreSQL's
        # `'\\x00'::bytea` as four characters of text.
        pytest.param("sqlite", Column("c", LargeBinary(), server_default=text("'x'")), "sa.text(\"'x'\")", "default", id="sqlite-binary-default"),
        pytest.param("mariadb", Column("c", mysql.BLOB(), server_default=text("'x'")), "sa.text(\"'x'\")", "default", id="mariadb-binary-default"),
        pytest.param(
            "postgresql", Column("c", postgresql.BYTEA(), server_default=text("'\\x00'::bytea")), "::bytea", "default", id="pg-binary-default"
        ),
        # CockroachDB is a database of its own for the check: it does not have all of PostgreSQL's types.
        pytest.param("cockroachdb", Column("c", Enum("a", "b", name="kind")), "postgresql.ENUM('a', 'b', name='kind'", "type", id="cockroachdb-enum"),
    ]


# MySQL and MariaDB share their own types (and one server answers to either dialect name): one database for the check.
_FAMILY = {
    "postgresql": ("postgresql",),
    "mysql": ("mysql", "mariadb"),
    "mariadb": ("mysql", "mariadb"),
    "mssql": ("mssql",),
    "sqlite": ("sqlite",),
    "cockroachdb": ("cockroachdb",),
}


@pytest.mark.parametrize(("dialect", "column", "kept", "reason"), _fallback_cases())
def test_a_column_with_no_portable_form_comes_back_as_its_database_stores_it(
    dialect: str, column: Any, kept: str, reason: str
) -> None:
    """No revision is refused for it: the column keeps what its database reflects, the revision says, above it, that
    this line rolls back only there, and its downgrade starts with a check that stops on any other database."""
    code, fallbacks = _rollback_of_dropping(dialect, column)
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line)
    assert kept in line, line
    assert [(fallback.table, fallback.column, fallback.reasons) for fallback in fallbacks] == [("things", "c", (reason,))]
    assert f"if bast_database not in {_FAMILY[dialect]!r}:" in code, code
    assert code.index("bast_database not in") < code.index("op.create_table('things'"), code  # before any change
    assert "# Bast: things.c comes back as" in code, code
    assert code.index("# Bast: things.c comes back as") < code.index("op.create_table('things'"), code


def test_a_column_with_no_portable_type_keeps_its_reflected_default_too() -> None:
    from sqlalchemy import text
    from sqlalchemy.dialects import mssql

    code, fallbacks = _rollback_of_dropping("mssql", Column("c", mssql.UNIQUEIDENTIFIER(), server_default=text("(newid())")))
    assert [(fallback.column, fallback.reasons) for fallback in fallbacks] == [("c", ("type",))]  # listed once
    assert "newid()" in code, code


def test_a_postgresql_enum_in_a_dropped_table_is_not_created_again() -> None:
    """PostgreSQL keeps an enum type after the table using it is dropped: the rollback must not create it again."""
    from sqlalchemy import Enum

    code, _ = _rollback_of_dropping("postgresql", Column("c", Enum("a", "b", name="kind")))
    assert "create_type=False" in code, code


def test_a_column_its_database_reads_back_with_no_type_is_refused_by_name() -> None:
    """SQLite reads back a column declared with no type with no type at all: no database can be given it."""
    from sqlalchemy.types import NullType

    from bast.models.migrate import UnportableRollback

    with pytest.raises(UnportableRollback, match=r"things\.c.*no type"):
        _rollback_of_dropping("sqlite", Column("c", NullType()))


def _rollback_of_dropping(
    dialect: str, *columns: Any, owned: frozenset[tuple[str, str]] = frozenset()
) -> tuple[str, list[Any]]:
    """As `_downgrade_of_dropping`, with the fallbacks `portable_rollbacks` returns; `owned`, the columns that own a
    sequence."""
    from alembic.autogenerate import render_python_code
    from alembic.operations import ops

    from bast.models.migrate import portable_rollbacks, render_item

    reflected = Table("things", MetaData(), Column("id", Integer, primary_key=True), *columns)
    upgrade = ops.UpgradeOps(ops=[ops.DropTableOp.from_table(reflected)])
    script = ops.MigrationScript("rev", upgrade, upgrade.reverse())
    fallbacks = portable_rollbacks(
        [script], features=frozenset({"database"}), public_ids="uid", dialect=dialect, owned_sequences=owned
    )
    assert script.downgrade_ops is not None
    return render_python_code(script.downgrade_ops, render_item=render_item), fallbacks


def test_a_dropped_foreign_key_column_comes_back_as_a_bast_id() -> None:
    from sqlalchemy import ForeignKey

    users = Table("users", MetaData(), Column("id", Integer, primary_key=True))
    code = _downgrade_of_dropping("postgresql", Column("owner_id", Integer, ForeignKey(users.c.id)))
    line = next(line for line in code.splitlines() if "sa.Column('owner_id'" in line)
    assert "sa.BigInteger().with_variant(sa.Integer(), 'sqlite')" in line, line


def _downgrade_of_dropping_table(dialect: str, *columns: Any) -> str:
    """As `_downgrade_of_dropping`, for a table `things` that `dialect` reflects with exactly `columns`."""
    from alembic.autogenerate import render_python_code
    from alembic.operations import ops

    from bast.models.migrate import portable_rollbacks, render_item

    upgrade = ops.UpgradeOps(ops=[ops.DropTableOp.from_table(Table("things", MetaData(), *columns))])
    script = ops.MigrationScript("rev", upgrade, upgrade.reverse())
    portable_rollbacks([script], features=frozenset({"database"}), public_ids="uid", dialect=dialect)
    assert script.downgrade_ops is not None
    return render_python_code(script.downgrade_ops, render_item=render_item)


@pytest.mark.parametrize("dialect", ["mssql", "postgresql"])
def test_an_identity_key_comes_back_as_a_bast_id_that_counts_on_every_database(dialect: str) -> None:
    """SQL Server (and a PostgreSQL identity column) reflects an id's counting as an `Identity`, which SQLAlchemy keeps
    as the column's database default. The rollback gives the id Bast's own counting instead, as Bast's tables have."""
    from sqlalchemy import BigInteger, Identity

    code = _downgrade_of_dropping_table(dialect, Column("id", BigInteger, Identity(start=1, increment=1), primary_key=True))
    line = next(line for line in code.splitlines() if "sa.Column('id'" in line)
    assert "sa.BigInteger().with_variant(sa.Integer(), 'sqlite')" in line, line
    assert "Identity" not in line and "server_default" not in line, line
    assert "sqlite_autoincrement=True" in code, code


def _rollback_of_dropping_column(dialect: str, column: Any) -> tuple[str, list[Any]]:
    """The downgrade code for dropping only `column` from a table `things` that stays, as autogenerate groups it."""
    from alembic.autogenerate import render_python_code
    from alembic.operations import ops

    from bast.models.migrate import portable_rollbacks, render_item

    Table("things", MetaData(), Column("id", Integer, primary_key=True), column)
    drop = ops.DropColumnOp.from_column_and_tablename(None, "things", column)
    upgrade = ops.UpgradeOps(ops=[ops.ModifyTableOps("things", [drop])])
    script = ops.MigrationScript("rev", upgrade, upgrade.reverse())
    fallbacks = portable_rollbacks([script], features=frozenset({"database"}), public_ids="uid", dialect=dialect)
    assert script.downgrade_ops is not None
    return render_python_code(script.downgrade_ops, render_item=render_item), fallbacks


def test_dropping_one_column_with_no_portable_form_puts_the_note_above_its_add_column() -> None:
    from sqlalchemy import Enum

    code, fallbacks = _rollback_of_dropping_column("postgresql", Column("c", Enum("a", "b", name="kind")))
    assert [(fallback.table, fallback.column, fallback.reasons) for fallback in fallbacks] == [("things", "c", ("type",))]
    lines = [line.strip() for line in code.splitlines()]
    added = next(index for index, line in enumerate(lines) if line.startswith("op.add_column('things'"))
    assert lines[added - 1].startswith("# Bast: things.c comes back as PostgreSQL stores it"), code
    assert code.index("if bast_database not in ('postgresql',):") < code.index("op.add_column('things'"), code
    assert "create_type=False" in lines[added], code


def test_each_database_s_downgrade_with_a_fallback_gets_its_own_check() -> None:
    """A multi-database project has a downgrade per database: each that puts back such a column starts with the check."""
    from alembic.autogenerate import render_python_code
    from alembic.operations import ops
    from sqlalchemy import Enum

    from bast.models.migrate import portable_rollbacks, render_item

    def dropping(table: str, column: Column[Any]) -> Any:
        return ops.UpgradeOps(ops=[ops.DropTableOp.from_table(Table(table, MetaData(), Column("id", Integer, primary_key=True), column))])

    upgrades = [
        dropping("plain", Column("c", String(9))),
        dropping("first", Column("c", Enum("a", "b", name="k1"))),
        dropping("second", Column("c", Enum("a", "b", name="k2"))),
    ]
    downgrades: Any = [upgrade.reverse() for upgrade in upgrades]  # a list of containers: one per database
    script = ops.MigrationScript("rev", cast(Any, upgrades), downgrades)
    portable_rollbacks([script], features=frozenset({"database"}), public_ids="uid", dialect="postgresql")
    codes = [render_python_code(downgrade, render_item=render_item) for downgrade in script.downgrade_ops_list]
    assert ["bast_database not in" in code for code in codes] == [False, True, True], codes
    assert "second.c" not in codes[1] and "first.c" not in codes[2], codes


def test_the_warning_shows_a_name_s_control_characters_escaped() -> None:
    """A table or column name comes from the database: printed raw, an escape code would recolour or rewrite the terminal."""
    from bast.models.migrate import RollbackFallback, fallback_warning

    line = fallback_warning(RollbackFallback("t\x1b[31m", "c\nfake", ("type",), "'X()'"), "postgresql")
    assert "\x1b" not in line and "\n" not in line, line
    assert "t\\x1b[31m.c\\nfake" in line, line
    assert line.startswith("WARNING: the rollback of dropping ") and line.endswith("rolls back only on PostgreSQL"), line


def test_a_kept_default_s_colon_is_not_read_as_a_parameter() -> None:
    """`sa.text` reads `:id` as a bind parameter, which would put back NULL in its place: the colon is escaped."""
    from sqlalchemy import text

    code, _ = _rollback_of_dropping("postgresql", Column("c", String(9), server_default=text("('x ' || ':id')")))
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line)
    assert "\\\\:id" in line, line
    code, _ = _rollback_of_dropping("postgresql", Column("c", String(9), server_default=text("'x'::text || ':id'::text")))
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line)
    assert "::text" in line and "\\\\:id" in line, line  # a cast's `::` stays


def test_a_column_whose_default_falls_back_keeps_its_reflected_type() -> None:
    """MySQL's `DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP` fits its own DATETIME, not Bast's DATETIME(6)."""
    from sqlalchemy import text
    from sqlalchemy.dialects import mysql

    column = Column("c", mysql.DATETIME(), server_default=text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"))
    code, fallbacks = _rollback_of_dropping("mysql", column)
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line)
    assert [fallback.reasons for fallback in fallbacks] == [("default",)]
    assert "mysql.DATETIME()" in line and "timezone=True" not in line, line


def test_an_identity_column_that_is_not_the_key_keeps_its_reflected_type() -> None:
    from sqlalchemy import Identity
    from sqlalchemy.dialects import mssql

    numeric: Any = mssql.NUMERIC(10, 0)  # pyright: ignore[reportUnknownVariableType]
    code, _ = _rollback_of_dropping("mssql", Column("c", numeric, Identity(start=1, increment=1)))
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line)
    assert "sa.NUMERIC(precision=10, scale=0)" in line and "sa.Identity(" in line, line


def test_a_postgresql_array_of_an_enum_in_a_dropped_table_is_not_created_again() -> None:
    from sqlalchemy.dialects import postgresql

    array: Any = postgresql.ARRAY(postgresql.ENUM("a", "b", name="kind"))  # pyright: ignore[reportUnknownVariableType]
    code, fallbacks = _rollback_of_dropping("postgresql", Column("c", array))
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line)
    assert [fallback.reasons for fallback in fallbacks] == [("type",)]
    assert "create_type=False" in line, line


@pytest.mark.parametrize(
    ("reflected", "written"),
    [
        ("abc", "server_default='abc'"),
        ("(abc)", "server_default='abc'"),
        ("(été)", "server_default='été'"),
        ('("ab""c")', "server_default='ab\"c'"),
        ("(CURRENT_TIMESTAMP)", "server_default=sa.text('(CURRENT_TIMESTAMP)')"),
        ("('a' || 'b')", "server_default=sa.text(\"('a' || 'b')\")"),
        # A number is no word: on a column with no affinity (a BLOB) it stays a number.
        ("1", "server_default=sa.text('1')"),
        ("(5)", "server_default=sa.text('(5)')"),
        ("(0x10)", "server_default=sa.text('(0x10)')"),
        # Parentheses at both ends, not around the whole: wrapped again.
        ("('a') || ('b')", "server_default=sa.text(\"(('a') || ('b'))\")"),
        ("(1) + (2)", "server_default=sa.text('((1) + (2))')"),
        ("(')') || ('(')", "server_default=sa.text(\"((')') || ('('))\")"),
    ],
)
def test_a_sqlite_default_of_one_word_comes_back_as_the_string_it_is(reflected: str, written: str) -> None:
    """SQLite takes `DEFAULT abc` and `DEFAULT "abc"` as the string 'abc', and Alembic reads them back, and writes
    them, in parentheses, where SQLite refuses them as not constant: they come back as that string. A keyword (the
    current time) is no string and stays as it is."""
    from sqlalchemy import text

    code, _ = _rollback_of_dropping("sqlite", Column("c", LargeBinary(), server_default=text(reflected)))
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line)
    assert written in line, line


@pytest.mark.parametrize(
    ("dialect", "type_"),
    [
        pytest.param("postgresql", Integer(), id="pg-serial"),
        pytest.param("postgresql", BigInteger(), id="pg-bigserial"),
        pytest.param("mysql", Integer(), id="mysql-auto-increment"),
    ],
)
def test_a_column_that_counts_by_itself_but_is_not_the_key_is_refused_by_name(dialect: str, type_: Any) -> None:
    """A `serial` or `bigserial` (PostgreSQL), or AUTO_INCREMENT (MySQL, MariaDB), column that is not the key reads back
    as a plain integer marked to count: its sequence went with it, and SQLAlchemy writes AUTO_INCREMENT only on a key,
    so no rollback Bast writes could make it count again."""
    from bast.models.migrate import UnportableRollback

    with pytest.raises(UnportableRollback, match=r"things\.seq: .*counts by itself.*Write that drop by hand"):
        _rollback_of_dropping(dialect, Column("seq", type_, autoincrement=True, nullable=False))


def test_a_dropped_column_that_counts_by_itself_is_refused_for_a_column_drop_too() -> None:
    from bast.models.migrate import UnportableRollback

    with pytest.raises(UnportableRollback, match=r"things\.seq"):
        _rollback_of_dropping_column("postgresql", Column("seq", Integer(), autoincrement=True, nullable=False))


def test_a_column_counting_from_a_sequence_it_does_not_own_keeps_its_default() -> None:
    """PostgreSQL marks any integer column with a `nextval(...)` default as counting. A sequence the column does not
    own stays when it is dropped (Alembic keeps such a default, unlike a serial's): the column falls back with it."""
    from sqlalchemy import text

    column = Column("seq", Integer(), autoincrement=True, server_default=text("nextval('shared_seq'::regclass)"))
    code, fallbacks = _rollback_of_dropping("postgresql", column)
    assert [fallback.reasons for fallback in fallbacks] == [("default",)]
    assert "nextval('shared_seq'::regclass)" in code, code


@pytest.mark.parametrize("default", ["'a\\:b'::text", "'a\\\\:id'::text", "'a:b'::text"])
def test_a_kept_default_s_backslash_before_a_colon_is_kept(default: str) -> None:
    """Alembic compiles the default and the revision's `sa.text` reads it again: each drops a backslash before a colon."""
    from sqlalchemy import text
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    code, _ = _rollback_of_dropping("postgresql", Column("c", postgresql.TEXT(), server_default=text(default)))
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line)
    written = eval(line.split("server_default=", 1)[1].split(", nullable", 1)[0], {"sa": __import__("sqlalchemy")})  # noqa: S307
    ddl = str(CreateTable(Table("t", MetaData(), Column("c", postgresql.TEXT(), server_default=written))).compile(dialect=postgresql.dialect()))
    assert f"DEFAULT {default}" in ddl, ddl


def test_a_refusal_shows_a_name_s_control_characters_escaped() -> None:
    from bast.models.migrate import UnportableRollback

    with pytest.raises(UnportableRollback) as refused:
        _rollback_of_dropping("postgresql", Column("s\x1b[2J", Integer(), autoincrement=True, nullable=False))
    assert "\x1b" not in str(refused.value) and "things.s\\x1b[2J" in str(refused.value), str(refused.value)


@pytest.mark.parametrize(
    ("reflected", "value"),
    [("('a') || ('b')", "ab"), ("(1) + (2)", 3), ("(')') || ('(')", ")("), ("(('x'))", "x"), ("abc", "abc")],
)
def test_a_kept_sqlite_default_writes_the_value_it_wrote_before(reflected: str, value: Any) -> None:
    """The rollback's column, created on SQLite, fills a new row with the value the dropped column's default gave."""
    import sqlite3

    import sqlalchemy as sa
    from sqlalchemy.dialects import sqlite
    from sqlalchemy.schema import CreateTable

    code, _ = _rollback_of_dropping("sqlite", Column("c", LargeBinary(), server_default=sa.text(reflected)))
    line = next(line for line in code.splitlines() if "sa.Column('c'" in line)
    written = eval(line.split("server_default=", 1)[1].rsplit(", nullable", 1)[0], {"sa": sa})  # noqa: S307
    column = Column("c", LargeBinary(), server_default=written)
    table = Table("t", MetaData(), Column("id", Integer(), primary_key=True), column)
    database = sqlite3.connect(":memory:")
    database.execute(str(CreateTable(table).compile(dialect=sqlite.dialect())))
    database.execute("INSERT INTO t (id) VALUES (1)")
    assert database.execute("SELECT c FROM t").fetchone() == (value,)


@pytest.mark.parametrize("type_", [SmallInteger(), Integer(), BigInteger()])
def test_a_column_whose_default_draws_on_a_sequence_it_owns_is_refused_by_name(type_: Any) -> None:
    """A `smallserial`, or any column that owns the sequence its default draws on: Alembic keeps that default, but
    the sequence goes with the column, so the rollback would name a sequence that is no longer there."""
    from sqlalchemy import text

    from bast.models.migrate import UnportableRollback

    column = Column("seq", type_, autoincrement=True, server_default=text("nextval('things_seq_seq'::regclass)"))
    with pytest.raises(UnportableRollback, match=r"things\.seq: .*counts by itself.*Write that drop by hand"):
        _rollback_of_dropping("postgresql", column, owned=frozenset({("things", "seq")}))


_OWNED_SEQUENCE = {
    "smallserial": ["ALTER TABLE users ADD COLUMN extra smallserial"],
    "owned-expression": [
        "CREATE SEQUENCE own_seq",
        "ALTER TABLE users ADD COLUMN extra integer DEFAULT (nextval('own_seq') * 10)",
        "ALTER SEQUENCE own_seq OWNED BY users.extra",
    ],
}


@pytest.mark.parametrize("statements", list(_OWNED_SEQUENCE.values()), ids=list(_OWNED_SEQUENCE))
def test_dropping_a_column_that_owns_its_sequence_is_refused_on_postgresql(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statements: list[str]
) -> None:
    url = _test_url(tmp_path)
    if _dialect_of(url) != "postgresql":
        pytest.skip("a sequence a column owns is PostgreSQL's")
    _use(url, monkeypatch)
    _write(project, config=FEATURES, models=WITHOUT_GADGETS, app=PLAIN_APP)
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    for statement in statements:
        _on_database(url, lambda conn, statement=statement: conn.exec_driver_sql(statement))
    try:
        count = len(_revisions(project))
        refused = invoke("migration:create", "-m", "drop extra")
        assert refused.exit_code == 1, (refused.output, refused.exception)
        assert "users.extra" in refused.output and "counts by itself" in refused.output, refused.output
        assert len(_revisions(project)) == count
    finally:
        _on_database(url, _drop_everything)


def test_dropping_a_column_on_a_shared_sequence_rolls_back_on_postgresql(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sequence the column does not own stays when it is dropped: the column comes back drawing on it."""
    url = _test_url(tmp_path)
    if _dialect_of(url) != "postgresql":
        pytest.skip("a sequence a column owns is PostgreSQL's")
    _use(url, monkeypatch)
    _write(project, config=FEATURES, models=WITHOUT_GADGETS, app=PLAIN_APP)
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    for statement in ["CREATE SEQUENCE shared_no", "ALTER TABLE users ADD COLUMN extra integer DEFAULT nextval('shared_no')"]:
        _on_database(url, lambda conn, statement=statement: conn.exec_driver_sql(statement))
    try:
        created = ok("migration:create", "-m", "drop extra")
        assert "WARNING: the rollback of dropping users.extra puts it back as" in created.output, created.output
        ok("migration:run")
        assert "extra" not in _columns(url, "users")
        ok("migration:rollback")
        assert "extra" in _columns(url, "users")
    finally:
        _on_database(url, _drop_everything)


def _constraint_definitions(url: str, *names: str) -> dict[str, str]:
    """PostgreSQL's own definition of each constraint of these names that the database has."""

    def look(conn: Connection) -> dict[str, str]:
        rows = conn.exec_driver_sql("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint").all()
        return {name: definition for name, definition in rows if name in names}

    return _on_database(url, look)


def test_a_dropped_unique_constraint_rolls_back_on_every_postgresql(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLAlchemy reads `postgresql_nulls_not_distinct=False` back from every plain unique constraint, which
    PostgreSQL 12 to 14 cannot parse (`NULLS DISTINCT`, ticket 17tnw2buh7k). One that is NULLS NOT DISTINCT
    (PostgreSQL 15 and later) stays so. Both on a dropped table and dropped alone."""
    url = _test_url(tmp_path)
    if _dialect_of(url) != "postgresql":
        pytest.skip("NULLS [NOT] DISTINCT is PostgreSQL's")
    _use(url, monkeypatch)
    _write(project, config=FEATURES, models=WITHOUT_GADGETS, app=PLAIN_APP)
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    statements = [
        "CREATE TABLE legacy_parts (id bigint PRIMARY KEY, a integer, b integer, CONSTRAINT uq_parts_plain UNIQUE (a))",
        "ALTER TABLE users ADD CONSTRAINT uq_users_plain UNIQUE (id, email)",
    ]
    version = _on_database(url, lambda conn: conn.dialect.server_version_info)
    assert version is not None
    if version >= (15,):
        statements += [
            "ALTER TABLE legacy_parts ADD CONSTRAINT uq_parts_nulls UNIQUE NULLS NOT DISTINCT (b)",
            "ALTER TABLE users ADD CONSTRAINT uq_users_nulls UNIQUE NULLS NOT DISTINCT (email, id)",
        ]
    for statement in statements:
        _on_database(url, lambda conn, statement=statement: conn.exec_driver_sql(statement))
    names = ("uq_parts_plain", "uq_users_plain", "uq_parts_nulls", "uq_users_nulls")
    before = _constraint_definitions(url, *names)
    assert len(before) == len(statements)

    ok("migration:create", "-m", "drop the constraints", "--allow-drop-tables")
    assert "postgresql_nulls_not_distinct=False" not in _revisions(project)[-1].read_text()
    ok("migration:run")
    assert _constraint_definitions(url, *names) == {}
    ok("migration:rollback")
    assert _constraint_definitions(url, *names) == before
