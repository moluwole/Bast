"""The `bast` CLI: makemigrations, migrate and run (tests/apps/minishop.py, a SQLite file database)."""

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import create_engine, inspect

from bast import cli
from bast import db as bast_db

APP_MODULE = "tests.apps.minishop"

APP_SOURCE = """
from bast import Settings
from tests.apps.minishop import create_app


def build():
    return create_app(Settings())


app = build()
"""

FACTORY_ONLY_SOURCE = APP_SOURCE.rsplit("app = build()", 1)[0]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A working directory with an app module, a SQLite file database and the environment pointing at both."""
    (tmp_path / "shopapp.py").write_text(APP_SOURCE)
    (tmp_path / "factoryapp.py").write_text(FACTORY_ONLY_SOURCE)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BAST_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/cli.db")
    monkeypatch.setenv("BAST_SECRET_KEY", "cli-tests-secret-key-at-least-32-bytes")
    monkeypatch.delenv("BAST_APP", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name in (APP_MODULE, "shopapp", "factoryapp"):
        sys.modules.pop(name, None)
    yield tmp_path
    for name in (APP_MODULE, "shopapp", "factoryapp"):
        sys.modules.pop(name, None)
    bast_db.reset()


def invoke(*args: str) -> Result:
    return CliRunner().invoke(cli.main, list(args))


def _revisions(project: Path) -> list[Path]:
    return sorted((project / "migrations" / "versions").glob("*.py"))


def test_makemigrations_creates_dir_and_revision(project: Path) -> None:
    result = invoke("--app", "shopapp:app", "makemigrations", "-m", "initial")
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


def test_migrate_creates_tables(project: Path) -> None:
    assert invoke("--app", "shopapp:app", "makemigrations", "-m", "initial").exit_code == 0
    result = invoke("--app", "shopapp:app", "migrate")
    assert result.exit_code == 0, result.output
    engine = create_engine(f"sqlite:///{project}/cli.db")
    tables = set(inspect(engine).get_table_names())
    engine.dispose()
    assert {"orders", "customers", "organizations", "bast_audit_entries", "alembic_version"} <= tables


def test_second_makemigrations_without_changes_reports_no_changes(project: Path) -> None:
    assert invoke("--app", "shopapp:app", "makemigrations", "-m", "initial").exit_code == 0
    assert invoke("--app", "shopapp:app", "migrate").exit_code == 0
    result = invoke("--app", "shopapp:app", "makemigrations", "-m", "again")
    assert result.exit_code == 0, result.output
    assert "No changes detected" in result.output
    assert len(_revisions(project)) == 1


def test_makemigrations_with_an_unmigrated_revision_still_reports_changes_against_the_database(project: Path) -> None:
    """Alembic compares with the database: before `migrate`, a second makemigrations refuses to run."""
    assert invoke("--app", "shopapp:app", "makemigrations", "-m", "initial").exit_code == 0
    result = invoke("--app", "shopapp:app", "makemigrations", "-m", "again")
    assert result.exit_code != 0
    assert "Traceback" not in result.output
    assert "migrate" in result.output


def test_migrate_to_a_revision_and_base(project: Path) -> None:
    assert invoke("--app", "shopapp:app", "makemigrations", "-m", "initial").exit_code == 0
    assert invoke("--app", "shopapp:app", "migrate", "--to", "head").exit_code == 0
    assert invoke("--app", "shopapp:app", "migrate", "--to", "base").exit_code == 0
    engine = create_engine(f"sqlite:///{project}/cli.db")
    tables = set(inspect(engine).get_table_names())
    engine.dispose()
    assert "orders" not in tables


def test_app_from_environment_and_factory(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BAST_APP", "factoryapp:build")
    result = invoke("makemigrations", "-m", "initial")
    assert result.exit_code == 0, result.output
    assert len(_revisions(project)) == 1


@pytest.mark.parametrize("spec", ["nomodule_xyz:app", "shopapp:missing", "no-colon", "shopapp:APP_SOURCE_NOT_AN_APP"])
def test_bad_app_is_a_click_error(project: Path, spec: str) -> None:
    result = invoke("--app", spec, "migrate")
    assert result.exit_code == 2
    assert "Traceback" not in result.output
    assert "Error" in result.output


def test_non_app_attribute_is_a_click_error(project: Path) -> None:
    (project / "notapp.py").write_text("thing = 42\n")
    result = invoke("--app", "notapp:thing", "migrate")
    assert result.exit_code == 2
    assert "Bast" in result.output


def test_missing_app_is_a_click_error(project: Path) -> None:
    result = invoke("migrate")
    assert result.exit_code == 2
    assert "BAST_APP" in result.output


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


def _migrated(project: Path) -> None:
    assert invoke("--app", "shopapp:app", "makemigrations", "-m", "initial").exit_code == 0
    assert invoke("--app", "shopapp:app", "migrate").exit_code == 0


def _sql(project: Path, statement: str) -> None:
    engine = create_engine(f"sqlite:///{project}/cli.db")
    with engine.begin() as conn:
        conn.exec_driver_sql(statement)
    engine.dispose()


def test_unknown_table_is_not_dropped_by_default(project: Path) -> None:
    _migrated(project)
    _sql(project, "CREATE TABLE legacy (id INTEGER PRIMARY KEY)")
    result = invoke("--app", "shopapp:app", "makemigrations", "-m", "again")
    assert result.exit_code == 0, result.output
    assert "No changes detected" in result.output
    assert len(_revisions(project)) == 1


def test_unknown_table_is_dropped_with_allow_drop_tables_and_warned(project: Path) -> None:
    _migrated(project)
    _sql(project, "CREATE TABLE legacy (id INTEGER PRIMARY KEY)")
    result = invoke("--app", "shopapp:app", "makemigrations", "-m", "again", "--allow-drop-tables")
    assert result.exit_code == 0, result.output
    assert "drop_table('legacy')" in max(_revisions(project), key=lambda p: p.stat().st_mtime_ns).read_text()
    assert "WARNING" in result.output
    assert "table legacy" in result.output
    assert "Review it before running `bast migrate`" in result.output


def test_dropped_column_is_warned_about(project: Path) -> None:
    _migrated(project)
    _sql(project, "ALTER TABLE customers ADD COLUMN legacy_note VARCHAR")
    result = invoke("--app", "shopapp:app", "makemigrations", "-m", "drop note")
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


@pytest.mark.parametrize("command_args", [["migrate"], ["makemigrations", "-m", "x"]])
def test_unreachable_database_is_a_clean_error(
    project: Path, monkeypatch: pytest.MonkeyPatch, command_args: list[str]
) -> None:
    assert invoke("--app", "shopapp:app", "makemigrations", "-m", "initial").exit_code == 0
    _restart(monkeypatch, BAST_DATABASE_URL=f"postgresql+asyncpg://bob:{PASSWORD}@127.0.0.1:1/nodb")
    result = invoke("--app", "shopapp:app", *command_args)
    _assert_clean_failure(result, "Could not reach the database")


@pytest.mark.parametrize("command_args", [["migrate"], ["makemigrations", "-m", "x"]])
def test_malformed_database_url_is_a_clean_error(
    project: Path, monkeypatch: pytest.MonkeyPatch, command_args: list[str]
) -> None:
    _restart(monkeypatch, BAST_DATABASE_URL=f"not-a-url-{PASSWORD}")
    result = invoke("--app", "shopapp:app", *command_args)
    _assert_clean_failure(result, "ArgumentError", code=2)  # an app that cannot be built: usage error


def test_failing_migration_reports_the_sql_error(project: Path) -> None:
    assert invoke("--app", "shopapp:app", "makemigrations", "-m", "initial").exit_code == 0
    _sql(project, "CREATE TABLE already_here (id INTEGER PRIMARY KEY)")
    (revision,) = _revisions(project)
    revision.write_text(
        revision.read_text().replace(
            "def upgrade() -> None:",
            "def upgrade() -> None:\n    op.execute('CREATE TABLE already_here (id INTEGER PRIMARY KEY)')",
        )
    )
    result = invoke("--app", "shopapp:app", "migrate")
    _assert_clean_failure(result, "Migration failed")
    assert "already_here" in result.output
    assert "already exists" in result.output


def test_mask_hides_the_database_url_and_password(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"postgresql+asyncpg://bob:{PASSWORD}@127.0.0.1:1/nodb"
    monkeypatch.setenv("BAST_DATABASE_URL", url)
    cli._apps.clear()  # pyright: ignore[reportPrivateUsage]
    masked = cli._mask(f"boom at {url}; password={PASSWORD}", "shopapp:app")  # pyright: ignore[reportPrivateUsage]
    assert PASSWORD not in masked
    assert "boom at" in masked


def test_invalid_settings_list_only_field_names(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _restart(monkeypatch, BAST_ACCESS_TOKEN_TTL=f"not-a-number-{PASSWORD}")
    result = invoke("--app", "shopapp:app", "migrate")
    _assert_clean_failure(result, "access_token_ttl", code=2)
    assert "invalid settings" in result.output
