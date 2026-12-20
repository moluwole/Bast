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
from sqlalchemy import Column, Connection, Integer, LargeBinary, MetaData, String, Table, Text, pool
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


def test_a_dropped_column_bast_cannot_type_is_refused_by_name(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = _test_url(tmp_path)
    _use(url, monkeypatch)
    _write(project, config=FEATURES, models=WITHOUT_GADGETS, app=PLAIN_APP)
    ok("migration:create", "-m", "initial")
    ok("migration:run")

    def legacy(conn: Connection) -> None:
        metadata = MetaData()
        Table("legacy", metadata, Column("id", Integer, primary_key=True), Column("photo", LargeBinary))
        metadata.create_all(conn)

    _on_database(url, legacy)
    count = len(_revisions(project))
    refused = invoke("migration:create", "-m", "drop legacy", "--allow-drop-tables")
    assert refused.exit_code == 1, (refused.output, refused.exception)
    assert "legacy.photo" in refused.output, refused.output
    assert len(_revisions(project)) == count  # no revision is written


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


def _refused_cases() -> list[Any]:
    from sqlalchemy import BigInteger, Enum, SmallInteger, text
    from sqlalchemy.dialects import mssql, mysql, postgresql

    return [
        pytest.param("postgresql", Column("c", postgresql.BYTEA()), "things.c", id="binary"),
        # A Bast `int` is a BIGINT; a narrower integer is only an id on SQLite, where every id is an INTEGER.
        pytest.param("postgresql", Column("c", Integer()), "things.c", id="pg-integer"),
        pytest.param("mssql", Column("c", SmallInteger()), "things.c", id="mssql-smallint"),
        pytest.param("mssql", Column("c", mssql.UNIQUEIDENTIFIER()), "things.c", id="mssql-uniqueidentifier"),
        pytest.param("mysql", Column("c", mysql.ENUM("a", "b")), "things.c", id="mysql-enum"),
        pytest.param("postgresql", Column("c", Enum("a", "b", name="kind")), "things.c", id="pg-enum"),
        pytest.param("postgresql", Column("c", BigInteger(), server_default=text("nextval('seq')")), "nextval", id="expression-default"),
        pytest.param("sqlite", Column("c", String(9), server_default=text("'a' || 'b'")), "things.c", id="concatenation"),
        pytest.param("sqlite", Column("c", String(9), server_default=text("'''lead'")), "things.c", id="leading-quote"),
        # MySQL and MariaDB refuse a literal DEFAULT on TEXT and JSON (error 1101): Bast never writes one there.
        pytest.param("postgresql", Column("c", postgresql.TEXT(), server_default=text("'x'::text")), "things.c", id="text-default"),
        pytest.param("postgresql", Column("c", postgresql.JSONB(), server_default=text("'{}'::jsonb")), "things.c", id="json-default"),
    ]


@pytest.mark.parametrize(("dialect", "column", "named"), _refused_cases())
def test_a_column_or_default_bast_does_not_write_is_refused_by_name(dialect: str, column: Any, named: str) -> None:
    from bast.models.migrate import UnportableRollback

    with pytest.raises(UnportableRollback, match=re.escape(named)):
        _downgrade_of_dropping(dialect, column)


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


def test_an_identity_column_that_is_not_the_key_is_refused_by_name() -> None:
    from sqlalchemy import BigInteger, Identity

    from bast.models.migrate import UnportableRollback

    with pytest.raises(UnportableRollback, match=r"things\.seq"):
        _downgrade_of_dropping_table(
            "mssql", Column("id", Integer, primary_key=True), Column("seq", BigInteger, Identity(start=1, increment=1))
        )
