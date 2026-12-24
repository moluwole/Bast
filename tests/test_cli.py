"""The `panther` CLI: migration:*, generate:key, users:grant and run (tests/apps/minishop.py).

The commands run against `TEST_DATABASE_URL` when it is set (emptied before and after each test), and
a SQLite file database otherwise. The tests look at the result through the same URL, so the SQL they
write themselves is the portable subset every supported database accepts."""

import asyncio
import os
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import quote_plus

import httpx
import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, inspect, make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

from bast import Bast, cli
from bast.database import engine as bast_db

APP_MODULE = "tests.apps.minishop"

APP_SOURCE = """
from bast import Settings
from tests.apps.minishop import create_app


def build():
    return create_app(Settings())


app = build()
"""

FACTORY_ONLY_SOURCE = APP_SOURCE.rsplit("app = build()", 1)[0]

T = TypeVar("T")


def _database_url(project: Path) -> str:
    """The database the commands under test use: `TEST_DATABASE_URL`, or a SQLite file in the project."""
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{project}/cli.db"


def _on_database(project: Path, work: Callable[[Connection], T]) -> T:
    """Run `work` on a synchronous connection to the project's database, in one committed transaction.

    Through the async driver the app itself uses (`run_sync`), so no second, synchronous driver is needed."""

    async def run() -> T:
        engine = create_async_engine(_database_url(project))
        try:
            async with engine.begin() as conn:
                return await conn.run_sync(work)
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _drop_everything(conn: Connection) -> None:
    """Every table in the database, the CLI's own (`alembic_version`) and the tests' (`legacy`) included."""
    metadata = MetaData()
    metadata.reflect(conn)
    metadata.drop_all(conn)


def _tables(project: Path) -> set[str]:
    return _on_database(project, lambda conn: set(inspect(conn).get_table_names()))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A working directory with an app module, a SQLite file database and the environment pointing at both."""
    (tmp_path / "shopapp.py").write_text(APP_SOURCE)
    (tmp_path / "factoryapp.py").write_text(FACTORY_ONLY_SOURCE)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", _database_url(tmp_path))
    monkeypatch.setenv("APP_KEY", "cli-tests-secret-key-at-least-32-bytes")
    monkeypatch.delenv("APP_MODULE", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name in (APP_MODULE, "shopapp", "factoryapp", "roleapp", "kernelapp", "app"):
        sys.modules.pop(name, None)
    server = make_url(_database_url(tmp_path)).get_backend_name() != "sqlite"
    if server:  # a server database outlives the test: start and leave it empty
        _on_database(tmp_path, _drop_everything)
    yield tmp_path
    for name in (APP_MODULE, "shopapp", "factoryapp", "roleapp", "kernelapp", "app"):
        sys.modules.pop(name, None)
    bast_db.reset()
    if server:
        _on_database(tmp_path, _drop_everything)


def invoke(*args: str) -> Result:
    return CliRunner().invoke(cli.main, list(args))


def _revisions(project: Path) -> list[Path]:
    return sorted((project / "migrations" / "versions").glob("*.py"))


def test_migration_create_creates_dir_and_revision(project: Path) -> None:
    result = invoke("--app", "shopapp:app", "migration:create", "-m", "initial")
    assert result.exit_code == 0, result.output
    assert (project / "migrations" / "env.py").is_file()
    assert (project / "migrations" / "script.py.mako").is_file()
    assert not (project / "alembic.ini").exists()
    revisions = _revisions(project)
    assert len(revisions) == 1
    assert "initial" in revisions[0].name
    source = revisions[0].read_text()
    assert "orders" in source
    assert "bast_audit_entries" in source


def test_migration_run_creates_tables(project: Path) -> None:
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "initial").exit_code == 0
    result = invoke("--app", "shopapp:app", "migration:run")
    assert result.exit_code == 0, result.output
    tables = _tables(project)
    assert {"orders", "customers", "organizations", "bast_audit_entries", "alembic_version"} <= tables


def test_existing_auth_tables_gain_the_session_generation_through_migration_create(project: Path) -> None:
    """A project made before session generations: `migration:create` adds `users.session_generation` and
    `refresh_tokens.generation` (nullable integers: existing rows count as generation 0), as it ships every
    auth column, and `migration:run` applies it."""
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "initial").exit_code == 0
    assert invoke("--app", "shopapp:app", "migration:run").exit_code == 0

    def drop(conn: Connection) -> None:
        conn.execute(text("ALTER TABLE users DROP COLUMN session_generation"))
        conn.execute(text("ALTER TABLE refresh_tokens DROP COLUMN generation"))

    _on_database(project, drop)
    result = invoke("--app", "shopapp:app", "migration:create", "-m", "session generation")
    assert result.exit_code == 0, result.output
    [revision] = [path.read_text() for path in _revisions(project) if "session_generation" in path.name]
    upgrade = revision.split("def upgrade() -> None:", 1)[1].split("def downgrade", 1)[0]
    assert "sa.Column('session_generation', sa.BigInteger(), nullable=True)" in upgrade
    assert "sa.Column('generation', sa.BigInteger(), nullable=True)" in upgrade
    result = invoke("--app", "shopapp:app", "migration:run")
    assert result.exit_code == 0, result.output
    users = _on_database(project, lambda conn: {c["name"]: c for c in inspect(conn).get_columns("users")})
    assert users["session_generation"]["nullable"]
    result = invoke("--app", "shopapp:app", "migration:create", "-m", "nothing")
    assert "No changes" in result.output, result.output


DDL_WARNED = "Alembic cannot roll them back"


def test_migrations_warn_once_about_non_transactional_ddl_when_a_revision_runs(project: Path) -> None:
    """MySQL and MariaDB (and Oracle) commit each DDL statement: `migration:run`, `rollback` and `reset`
    say so once, on stderr, for the live database, and only when a revision is applied. The others never."""
    warned = make_url(_database_url(project)).get_backend_name() in ("mysql", "mariadb")
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "initial").exit_code == 0
    created = invoke("--app", "shopapp:app", "migration:create", "-m", "again")
    assert DDL_WARNED not in created.output
    for args, applies in (
        (["migration:run"], True),
        (["migration:run"], False),  # nothing left to apply
        (["migration:rollback"], True),
        (["migration:run"], True),
        (["migration:reset", "--yes"], True),
        (["migration:reset", "--yes"], False),
    ):
        result = invoke("--app", "shopapp:app", *args)
        assert result.exit_code == 0, result.output
        assert result.stderr.count(DDL_WARNED) == (1 if warned and applies else 0), (args, result.stderr)
        assert DDL_WARNED not in result.stdout


def test_second_migration_create_without_changes_reports_no_changes(project: Path) -> None:
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "initial").exit_code == 0
    assert invoke("--app", "shopapp:app", "migration:run").exit_code == 0
    result = invoke("--app", "shopapp:app", "migration:create", "-m", "again")
    assert result.exit_code == 0, result.output
    assert "No changes detected" in result.output
    assert len(_revisions(project)) == 1


def test_migration_create_with_an_unmigrated_revision_still_reports_changes_against_the_database(project: Path) -> None:
    """Alembic compares with the database: before `migration:run`, a second migration:create refuses to run."""
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "initial").exit_code == 0
    result = invoke("--app", "shopapp:app", "migration:create", "-m", "again")
    assert result.exit_code != 0
    assert "Traceback" not in result.output
    assert "migration:run" in result.output


def test_initial_downgrade_drops_tables_whole(project: Path) -> None:
    """No `drop_index` before `drop_table`: MySQL/MariaDB refuse to drop an index a foreign key needs."""
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "initial").exit_code == 0
    (revision,) = _revisions(project)
    downgrade = revision.read_text().split("def downgrade() -> None:", 1)[1]
    assert "drop_table('orders')" in downgrade
    assert "drop_index" not in downgrade


def test_migration_run_to_a_revision_and_base(project: Path) -> None:
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "initial").exit_code == 0
    assert invoke("--app", "shopapp:app", "migration:run", "--to", "head").exit_code == 0
    assert invoke("--app", "shopapp:app", "migration:run", "--to", "base").exit_code == 0
    tables = _tables(project)
    assert "orders" not in tables


def test_app_from_environment_and_factory(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_MODULE", "factoryapp:build")
    result = invoke("migration:create", "-m", "initial")
    assert result.exit_code == 0, result.output
    assert len(_revisions(project)) == 1


@pytest.mark.parametrize("spec", ["nomodule_xyz:app", "shopapp:missing", "no-colon", "shopapp:APP_SOURCE_NOT_AN_APP"])
def test_bad_app_is_a_click_error(project: Path, spec: str) -> None:
    result = invoke("--app", spec, "migration:run")
    assert result.exit_code == 2
    assert "Traceback" not in result.output
    assert "Error" in result.output


def test_non_app_attribute_is_a_click_error(project: Path) -> None:
    (project / "notapp.py").write_text("thing = 42\n")
    result = invoke("--app", "notapp:thing", "migration:run")
    assert result.exit_code == 2
    assert "Bast" in result.output


def test_missing_app_is_a_click_error(project: Path) -> None:
    """No --app, no APP_MODULE and no app.py: the default `app:app` cannot be imported."""
    result = invoke("migration:run")
    assert result.exit_code == 2
    assert "APP_MODULE" in result.output


def test_run_invokes_granian(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    served: list[bool] = []

    class FakeGranian:
        def __init__(self, target: str, **kwargs: Any) -> None:
            calls.append({"target": target, **kwargs})

        def serve(self) -> None:
            served.append(True)

    monkeypatch.setattr(cli, "Granian", FakeGranian)
    result = invoke("--app", "shopapp:app", "run", "--host", "0.0.0.0", "--port", "9001", "--reload")
    assert result.exit_code == 0, result.output
    assert served == [True]
    (call,) = calls
    assert call["target"] == "shopapp:app"
    assert call["address"] == "0.0.0.0"
    assert call["port"] == 9001
    assert call["reload"] is True
    assert call["factory"] is False
    assert str(call["interface"]).lower().endswith("asgi")


def test_run_defaults_and_factory(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class FakeGranian:
        def __init__(self, target: str, **kwargs: Any) -> None:
            calls.append({"target": target, **kwargs})

        def serve(self) -> None:
            pass

    monkeypatch.setattr(cli, "Granian", FakeGranian)
    result = invoke("--app", "factoryapp:build", "run")
    assert result.exit_code == 0, result.output
    (call,) = calls
    assert call["target"] == "factoryapp:build"
    assert call["factory"] is True
    assert call["address"] == "127.0.0.1"
    assert call["port"] == 8000
    assert call["reload"] is False


def test_run_takes_its_port_from_the_environment(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A platform's PORT is where `panther run` listens, as `panther health` probes it; --port still wins."""
    calls: list[dict[str, Any]] = []

    class FakeGranian:
        def __init__(self, target: str, **kwargs: Any) -> None:
            calls.append(kwargs)

        def serve(self) -> None:
            pass

    monkeypatch.setattr(cli, "Granian", FakeGranian)
    monkeypatch.setenv("PORT", "9123")
    assert invoke("--app", "shopapp:app", "run").exit_code == 0
    assert invoke("--app", "shopapp:app", "run", "--port", "9001").exit_code == 0
    assert [call["port"] for call in calls] == [9123, 9001]

MIDDLEWARE_APP_SOURCE = """
from bast import Bast, Middleware


class Stamp:
    def __init__(self, app, value="yes"):
        self.app = app
        self.value = value.encode()

    async def __call__(self, scope, receive, send):
        async def stamped(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (b"x-stamp", self.value)]}
            await send(message)

        await self.app(scope, receive, stamped)


async def passthrough(call, call_next):
    return await call_next()


app = Bast(
    modules=["tests.apps.bare"],
    middleware=[Middleware(Stamp, value="served")],
    action_middleware=[passthrough],
)
"""


def test_run_serves_app_with_middleware(
    project: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    """An app built with `middleware=` is a `Bast`: `panther run` serves it as an instance, no wrapper needed."""
    (project / "middlewareapp.py").write_text(MIDDLEWARE_APP_SOURCE)
    sys.modules.pop("middlewareapp", None)
    sys.modules.pop("tests.apps.bare", None)
    calls: list[dict[str, Any]] = []

    class FakeGranian:
        def __init__(self, target: str, **kwargs: Any) -> None:
            calls.append({"target": target, **kwargs})

        def serve(self) -> None:
            pass

    monkeypatch.setattr(cli, "Granian", FakeGranian)
    try:
        result = invoke("--app", "middlewareapp:app", "run")
        assert result.exit_code == 0, result.output
        (call,) = calls
        assert call["target"] == "middlewareapp:app"
        assert call["factory"] is False

        app = cli.load_app("middlewareapp:app")
        assert isinstance(app, Bast)

        async def health() -> httpx.Response:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.get("/health")

        response = asyncio.run(health())
        assert response.status_code == 200
        assert response.headers["x-stamp"] == "served"
    finally:
        sys.modules.pop("middlewareapp", None)


class _QuietGranian:
    def __init__(self, target: str, **kwargs: Any) -> None:
        pass

    def serve(self) -> None:
        pass


@pytest.mark.parametrize(
    ("args", "url"),
    [
        ((), "http://127.0.0.1:8000/graphql"),
        (("--host", "0.0.0.0", "--port", "9001"), "http://localhost:9001/graphql"),
        (("--host", "::"), "http://localhost:8000/graphql"),
        (("--host", "::1"), "http://[::1]:8000/graphql"),
        (("--host", "192.168.1.5", "--port", "8080"), "http://192.168.1.5:8080/graphql"),
        (("--host", "0:0:0:0:0:0:0:0"), "http://localhost:8000/graphql"),
        (("--host", "[::1]"), "http://[::1]:8000/graphql"),
        (("--host", "[::]"), "http://localhost:8000/graphql"),
        (("--host", "fe80::1%en0"), "http://[fe80::1%25en0]:8000/graphql"),
        (("--host", "localhost"), "http://localhost:8000/graphql"),
        (("--host", "api.example.test"), "http://api.example.test:8000/graphql"),
    ],
)
def test_run_prints_the_playground_url_in_development(
    project: Path, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...], url: str
) -> None:
    """DEBUG=true in ./.env and GRAPHQL_IDE unset: the app serves GraphiQL, and `run` says where."""
    monkeypatch.delenv("DEBUG", raising=False)
    monkeypatch.delenv("GRAPHQL_IDE", raising=False)
    (project / ".env").write_text("DEBUG=true\n")
    monkeypatch.setattr(cli, "Granian", _QuietGranian)
    result = invoke("--app", "shopapp:app", "run", *args)
    assert result.exit_code == 0, result.output
    assert f"GraphiQL playground: {url}\n" in result.output


@pytest.mark.parametrize("env", ["", "DEBUG=false\n", "DEBUG=true\nGRAPHQL_IDE=false\n"])
def test_run_prints_no_playground_url_when_it_is_off(project: Path, monkeypatch: pytest.MonkeyPatch, env: str) -> None:
    monkeypatch.delenv("DEBUG", raising=False)
    monkeypatch.delenv("GRAPHQL_IDE", raising=False)
    (project / ".env").write_text(env)
    monkeypatch.setattr(cli, "Granian", _QuietGranian)
    result = invoke("--app", "shopapp:app", "run")
    assert result.exit_code == 0, result.output
    assert "GraphiQL" not in result.output and "/graphql" not in result.output


DOORLESS_GRAPHQL_SOURCE = """
from bast import Bast, Settings

app = Bast(modules=["tests.apps.bare"], features=[], settings=Settings(), doors=["rest"])
"""


def test_run_prints_no_playground_url_when_graphql_is_turned_off(
    project: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    monkeypatch.delenv("DEBUG", raising=False)
    monkeypatch.delenv("GRAPHQL_IDE", raising=False)
    (project / ".env").write_text("DEBUG=true\n")
    (project / "kernelapp.py").write_text(DOORLESS_GRAPHQL_SOURCE)
    monkeypatch.setattr(cli, "Granian", _QuietGranian)
    result = invoke("--app", "kernelapp:app", "run")
    assert result.exit_code == 0, result.output
    assert "GraphiQL" not in result.output and "/graphql" not in result.output


def _migrated(project: Path) -> None:
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "initial").exit_code == 0
    assert invoke("--app", "shopapp:app", "migration:run").exit_code == 0


def _sql(project: Path, statement: str, **params: Any) -> None:
    _on_database(project, lambda conn: conn.execute(text(statement), params))


def test_unknown_table_is_not_dropped_by_default(project: Path) -> None:
    _migrated(project)
    _sql(project, "CREATE TABLE legacy (id INTEGER PRIMARY KEY)")
    result = invoke("--app", "shopapp:app", "migration:create", "-m", "again")
    assert result.exit_code == 0, result.output
    assert "No changes detected" in result.output
    assert len(_revisions(project)) == 1


def test_unknown_table_is_dropped_with_allow_drop_tables_and_warned(project: Path) -> None:
    _migrated(project)
    _sql(project, "CREATE TABLE legacy (id INTEGER PRIMARY KEY)")
    result = invoke("--app", "shopapp:app", "migration:create", "-m", "again", "--allow-drop-tables")
    assert result.exit_code == 0, result.output
    assert "drop_table('legacy')" in max(_revisions(project), key=lambda p: p.stat().st_mtime_ns).read_text()
    assert "WARNING" in result.output
    assert "table legacy" in result.output
    assert "Review it before running `panther migration:run`" in result.output


def test_dropped_column_is_warned_about(project: Path) -> None:
    _migrated(project)
    _sql(project, "ALTER TABLE customers ADD legacy_note VARCHAR(50)")
    result = invoke("--app", "shopapp:app", "migration:create", "-m", "drop note")
    assert result.exit_code == 0, result.output
    assert "WARNING" in result.output
    assert "column customers.legacy_note" in result.output


PASSWORD = "hunter2secret"


def _assert_clean_failure(result: Result, expected: str, code: int = 1) -> None:
    """A deliberate click error: SystemExit with the message, never a raw exception or the password."""
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == code, result.output
    assert expected in result.output
    assert PASSWORD not in result.output
    assert "Traceback" not in result.output


def _restart(monkeypatch: pytest.MonkeyPatch, **env: str) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    sys.modules.pop("shopapp", None)  # rebuild the app; minishop stays imported (its policies register once)


@pytest.mark.parametrize("command_args", [["migration:run"], ["migration:create", "-m", "x"]])
def test_unreachable_database_is_a_clean_error(
    project: Path, monkeypatch: pytest.MonkeyPatch, command_args: list[str]
) -> None:
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "initial").exit_code == 0
    _restart(monkeypatch, DATABASE_URL=f"postgresql+asyncpg://bob:{PASSWORD}@127.0.0.1:1/nodb")
    result = invoke("--app", "shopapp:app", *command_args)
    _assert_clean_failure(result, "Could not reach the database")


@pytest.mark.parametrize("command_args", [["migration:run"], ["migration:create", "-m", "x"]])
def test_malformed_database_url_is_a_clean_error(
    project: Path, monkeypatch: pytest.MonkeyPatch, command_args: list[str]
) -> None:
    _restart(monkeypatch, DATABASE_URL=f"not-a-url-{PASSWORD}")
    result = invoke("--app", "shopapp:app", *command_args)
    _assert_clean_failure(result, "DATABASE_URL could not be read", code=2)  # an app that cannot be built: usage error


def test_failing_migration_reports_the_sql_error(project: Path) -> None:
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "initial").exit_code == 0
    _sql(project, "CREATE TABLE already_here (id INTEGER PRIMARY KEY)")
    (revision,) = _revisions(project)
    revision.write_text(
        revision.read_text().replace(
            "def upgrade() -> None:",
            "def upgrade() -> None:\n    op.execute('CREATE TABLE already_here (id INTEGER PRIMARY KEY)')",
        )
    )
    result = invoke("--app", "shopapp:app", "migration:run")
    _assert_clean_failure(result, "Migration failed")
    assert "already_here" in result.output
    assert "already" in result.output  # "already exists"; SQL Server: "There is already an object named"


def test_mask_hides_the_database_url_and_password(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"postgresql+asyncpg://bob:{PASSWORD}@127.0.0.1:1/nodb"
    monkeypatch.setenv("DATABASE_URL", url)
    cli._apps.clear()  # pyright: ignore[reportPrivateUsage]
    masked = cli._mask(f"boom at {url}; password={PASSWORD}", "shopapp:app")  # pyright: ignore[reportPrivateUsage]
    assert PASSWORD not in masked
    assert "boom at" in masked


def test_odbc_connect_password_masked() -> None:
    odbc = f"DRIVER={{ODBC Driver 18 for SQL Server}};SERVER=h;DATABASE=d;UID=sa;PWD={PASSWORD}"
    url = f"mssql+aioodbc:///?odbc_connect={quote_plus(odbc)}"
    secrets = cli._url_secrets(url)  # pyright: ignore[reportPrivateUsage]
    for text in (f"boom at {url}", f"driver said {odbc}", f"encoded {quote_plus(odbc)}", f"only PWD={PASSWORD};x"):
        assert PASSWORD not in cli._hide(text, secrets), text  # pyright: ignore[reportPrivateUsage]
    assert "boom at" in cli._hide(f"boom at {url}", secrets)  # pyright: ignore[reportPrivateUsage]


def test_odbc_connect_password_masked_when_app_is_not_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    odbc = f"DRIVER={{x}};SERVER=h;PWD={PASSWORD}"
    monkeypatch.setenv("DATABASE_URL", f"mssql+aioodbc:///?odbc_connect={quote_plus(odbc)}")
    described = cli._describe(RuntimeError(f"login failed: {odbc}"))  # pyright: ignore[reportPrivateUsage]
    assert PASSWORD not in described


def test_invalid_settings_list_only_field_names(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _restart(monkeypatch, ACCESS_TOKEN_TTL=f"not-a-number-{PASSWORD}")
    result = invoke("--app", "shopapp:app", "migration:run")
    _assert_clean_failure(result, "ACCESS_TOKEN_TTL", code=2)
    assert "Invalid settings (values withheld)" in result.output


# --- panther: rollback, reset, keys, roles, alias, defaults ---------------------------------------


def _current_revision(project: Path) -> str | None:
    rows = _rows(project, "SELECT version_num FROM alembic_version")
    return rows[0][0] if rows else None


def test_migration_rollback_and_reset(project: Path) -> None:
    _migrated(project)
    (first,) = _revisions(project)
    _sql(project, "ALTER TABLE customers ADD legacy_note VARCHAR(50)")
    assert invoke("--app", "shopapp:app", "migration:create", "-m", "drop note").exit_code == 0
    assert invoke("--app", "shopapp:app", "migration:run").exit_code == 0
    assert _current_revision(project) != first.name.split("_")[1]
    result = invoke("--app", "shopapp:app", "migration:rollback")
    assert result.exit_code == 0, result.output
    assert _current_revision(project) == first.name.split("_")[1]
    result = invoke("--app", "shopapp:app", "migration:reset", "--yes")
    assert result.exit_code == 0, result.output
    assert _current_revision(project) is None
    tables = _tables(project)
    assert "orders" not in tables


def test_migration_reset_asks_for_confirmation(project: Path) -> None:
    _migrated(project)
    declined = CliRunner().invoke(cli.main, ["--app", "shopapp:app", "migration:reset"], input="n\n")
    assert declined.exit_code == 1
    assert _current_revision(project) is not None
    no_tty = CliRunner().invoke(cli.main, ["--app", "shopapp:app", "migration:reset"])
    assert no_tty.exit_code == 1
    assert _current_revision(project) is not None
    confirmed = CliRunner().invoke(cli.main, ["--app", "shopapp:app", "migration:reset"], input="y\n")
    assert confirmed.exit_code == 0, confirmed.output
    assert _current_revision(project) is None


def test_generate_key_writes_dotenv(tmp_path: Path) -> None:
    result = invoke("generate:key")
    assert result.exit_code == 0, result.output
    text = (tmp_path / ".env").read_text()
    assert re.search(r"^APP_KEY=\S{64}$", text, re.MULTILINE)
    key = text.split("=", 1)[1].strip()
    assert key not in result.output


def test_generate_key_fills_an_empty_line_and_keeps_other_settings(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("DEBUG=true\nAPP_KEY=\nDATABASE_URL=sqlite+aiosqlite:///x.db\n")
    assert invoke("generate:key").exit_code == 0
    text = (tmp_path / ".env").read_text()
    assert re.search(r"^APP_KEY=\S{64}$", text, re.MULTILINE)
    assert "DEBUG=true\n" in text
    assert text.endswith("DATABASE_URL=sqlite+aiosqlite:///x.db\n")


def test_generate_key_appends_when_the_file_has_no_key(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("DEBUG=true")
    assert invoke("generate:key").exit_code == 0
    lines = (tmp_path / ".env").read_text().splitlines()
    assert lines[0] == "DEBUG=true"
    assert re.fullmatch(r"APP_KEY=\S{64}", lines[1])


def test_generate_key_refuses_to_replace_without_force(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("APP_KEY=keep-this-one\n")
    result = invoke("generate:key")
    assert result.exit_code == 1
    assert "--force" in result.output
    assert (tmp_path / ".env").read_text() == "APP_KEY=keep-this-one\n"
    assert invoke("generate:key", "--force").exit_code == 0
    assert re.fullmatch(r"APP_KEY=\S{64}\n", (tmp_path / ".env").read_text())


GLOBAL_APP_SOURCE = """
from bast import Bast, Settings

app = Bast(modules=["tests.apps.roleshop"], features=["database", "auth", "audit"], settings=Settings())
"""


def _register_user(project: Path, email: str) -> None:
    """Insert a user (and, in organization apps, nothing else) with plain SQL."""
    _sql(
        project,
        "INSERT INTO users (email, password_hash, name, is_active, created_at, updated_at) "
        "VALUES (:email, 'x', 'Ada', :active, '2026-01-01 00:00:00', '2026-01-01 00:00:00')",
        email=email,
        active=True,  # a bound boolean: Postgres refuses the integer 1, SQL Server has no TRUE
    )


def _rows(project: Path, statement: str) -> list[tuple[Any, ...]]:
    return _on_database(project, lambda conn: [tuple(row) for row in conn.execute(text(statement))])


@pytest.fixture
def project_with_auth(project: Path, fresh_process: None) -> Path:
    """An app with `auth` but not `organizations` (app-wide roles), migrated, with one user."""
    (project / "roleapp.py").write_text(GLOBAL_APP_SOURCE)
    sys.modules.pop("tests.apps.roleshop", None)
    assert invoke("--app", "roleapp:app", "migration:create", "-m", "initial").exit_code == 0
    assert invoke("--app", "roleapp:app", "migration:run").exit_code == 0
    _register_user(project, "ada@example.com")
    return project


def test_users_grant_global_role(project_with_auth: Path) -> None:
    result = invoke("--app", "roleapp:app", "users:grant", "Ada@Example.com", "editor")
    assert result.exit_code == 0, result.output
    assert _rows(project_with_auth, "SELECT role FROM user_roles") == [("editor",)]
    assert invoke("--app", "roleapp:app", "users:grant", "ada@example.com", "editor").exit_code == 0
    assert len(_rows(project_with_auth, "SELECT role FROM user_roles")) == 1
    audit = _rows(project_with_auth, "SELECT action FROM bast_audit_entries")
    assert ("cli.users.grant",) in audit


def test_users_grant_rejects_bad_input(project_with_auth: Path) -> None:
    unknown = invoke("--app", "roleapp:app", "users:grant", "nobody@example.com", "editor")
    assert unknown.exit_code == 1
    assert "nobody@example.com" in unknown.output
    bad_role = invoke("--app", "roleapp:app", "users:grant", "ada@example.com", "Bad Role!")
    assert bad_role.exit_code == 1
    assert "Invalid role" in bad_role.output
    needs_orgs = invoke("--app", "roleapp:app", "users:grant", "ada@example.com", "editor", "--organization", "acme")
    assert needs_orgs.exit_code == 2
    assert _rows(project_with_auth, "SELECT role FROM user_roles") == []


def test_users_grant_membership_with_organizations(project: Path) -> None:
    _migrated(project)
    _register_user(project, "ada@example.com")
    _sql(
        project,
        "INSERT INTO organizations (name, slug, created_at, updated_at) "
        "VALUES ('Acme', 'acme', '2026-01-01 00:00:00', '2026-01-01 00:00:00')",
    )
    missing = invoke("--app", "shopapp:app", "users:grant", "ada@example.com", "admin")
    assert missing.exit_code == 2
    assert "--organization" in missing.output
    unknown_org = invoke("--app", "shopapp:app", "users:grant", "ada@example.com", "admin", "--organization", "nope")
    assert unknown_org.exit_code == 1
    assert "nope" in unknown_org.output
    created = invoke("--app", "shopapp:app", "users:grant", "ada@example.com", "member", "--organization", "acme")
    assert created.exit_code == 0, created.output
    assert _rows(project, "SELECT role FROM memberships") == [("member",)]
    updated = invoke("--app", "shopapp:app", "users:grant", "ada@example.com", "owner", "--organization", "acme")
    assert updated.exit_code == 0, updated.output
    assert _rows(project, "SELECT role FROM memberships") == [("owner",)]


KERNEL_APP_SOURCE = """
from bast import Bast

app = Bast(modules=["tests.apps.bare"])
"""


@pytest.fixture
def kernel_project(project: Path, fresh_process: None) -> Path:
    (project / "kernelapp.py").write_text(KERNEL_APP_SOURCE)
    sys.modules.pop("tests.apps.bare", None)
    return project


@pytest.mark.parametrize("name", ["migration:create", "migration:run", "migration:rollback", "migration:reset"])
def test_migration_commands_need_database(kernel_project: Path, name: str) -> None:
    result = invoke("--app", "kernelapp:app", name)
    assert result.exit_code == 2
    assert "This command needs the 'database' feature: add it to features in config/app.py" in result.output


def test_users_grant_needs_auth(kernel_project: Path) -> None:
    result = invoke("--app", "kernelapp:app", "users:grant", "ada@example.com", "editor")
    assert result.exit_code == 2
    assert "This command needs the 'auth' feature: add it to features in config/app.py" in result.output


def test_bast_alias_warns(project: Path) -> None:
    from bast.cli import RENAME_NOTICE

    result = CliRunner().invoke(cli.main, ["--app", "shopapp:app", "migration:create", "-m", "x"], prog_name="bast")
    assert result.exit_code == 0, result.output
    assert result.output.count(RENAME_NOTICE) == 1
    assert RENAME_NOTICE in result.stderr
    quiet = CliRunner().invoke(cli.main, ["--app", "shopapp:app", "migration:run"], prog_name="panther")
    assert RENAME_NOTICE not in quiet.output


def test_default_app_module_is_app_colon_app(project: Path) -> None:
    (project / "app.py").write_text(APP_SOURCE)
    sys.modules.pop("app", None)
    result = invoke("migration:create", "-m", "initial")
    assert result.exit_code == 0, result.output
    assert len(_revisions(project)) == 1


def test_a_one_character_password_is_masked_only_where_it_stands_as_the_password() -> None:
    """QA H9: masking replaced every substring equal to the password, so a one-letter password mangled
    the whole message ("c***uld n***t c***nnect")."""
    url = "postgresql+asyncpg://bob:o@db.internal:5432/app"
    secrets = cli._url_secrets(url)  # pyright: ignore[reportPrivateUsage]
    message = f"could not connect to {url}: password o was rejected (password=o)"
    masked = cli._hide(message, secrets)  # pyright: ignore[reportPrivateUsage]
    assert masked == "could not connect to ***: password *** was rejected (password=***)"
    assert cli._hide("bob:o@db.internal", secrets) == "bob:***@db.internal"  # pyright: ignore[reportPrivateUsage]
