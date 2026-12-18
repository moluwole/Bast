"""Extension columns on User, Organization, Membership and Invitation (17tnw2bux86) in `panther migration:create` and `migrate` (17tnw2bu3a4).

An app that adds `model_extensions` to a database that already has rows autogenerates a revision that adds the
columns (with their database defaults, the foreign key and the check), and the upgrade fills the existing rows
from those defaults. A second `migration:create` finds nothing, and a rollback removes the columns again. On the
test database (SQLite file, or `TEST_DATABASE_URL`).
"""

import asyncio
import datetime
import os
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, Table, pool, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db

PROJECT_MODULES = ("xapp", "xmodels", "config", "config.app")
CHECK = "ck_organizations_onboarding_step_positive"
FOREIGN_KEY = "fk_organizations_created_by_id_users"
ADDED = {
    "users": {"is_test"},
    "organizations": {"onboarding_step", "created_by_id"},
    "memberships": {"all_locations"},
    "invitations": {"invite_all_locations"},
}

MODELS = """
from bast import Check, Model, field
from bast.auth.models import User


class AccountFields(Model, abstract=True):
    is_test: bool = False


class OrgFields(Model, abstract=True):
    onboarding_step: int = 0
    created_by: User | None = field(on_delete="set_null")

    class Meta:
        checks = [Check("onboarding_step >= 0", name="onboarding_step_positive")]


class MemberFields(Model, abstract=True):
    all_locations: bool = True


class InviteFields(Model, abstract=True):
    invite_all_locations: bool = True
"""

PLAIN_APP = """
from bast import Bast, Settings

app = Bast(modules=["xmodels"], settings=Settings())
"""

EXTENDED_APP = """
from bast import Bast, Settings
from bast.auth.models import User
from bast.organizations.models import Invitation, Membership, Organization

from xmodels import AccountFields, InviteFields, MemberFields, OrgFields

app = Bast(
    modules=["xmodels"],
    settings=Settings(),
    model_extensions={User: AccountFields, Organization: OrgFields, Membership: MemberFields, Invitation: InviteFields},
)
"""


def _url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/extensions.db"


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


def _purge() -> None:
    for name in PROJECT_MODULES:
        sys.modules.pop(name, None)


def _fresh_app_modules() -> None:
    """Forget the app and its config, so the next command builds the app afresh (the models stay imported: a model
    is declared once)."""
    for name in PROJECT_MODULES:
        if name != "xmodels":
            sys.modules.pop(name, None)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    url = _url(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text("features = ['database', 'auth', 'organizations']\n")
    (tmp_path / "xmodels.py").write_text(MODELS)
    (tmp_path / "xapp.py").write_text(PLAIN_APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "extension-migration-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "xapp:app")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    _purge()
    _on_database(url, _drop_everything)
    try:
        yield tmp_path
    finally:
        _purge()
        bast_db.reset()
        _on_database(url, _drop_everything)


def invoke(*args: str) -> Result:
    _fresh_app_modules()
    return CliRunner().invoke(cli.main, list(args))


def ok(*args: str) -> Result:
    result = invoke(*args)
    assert result.exit_code == 0, (result.output, result.exception)
    return result


def _revisions(project: Path) -> list[Path]:
    return sorted((project / "migrations" / "versions").glob("*.py"))


def _nothing_changed(project: Path, count: int) -> None:
    again = ok("migration:create", "-m", "nothing changed")
    assert "No changes detected" in again.output, [path.read_text() for path in _revisions(project)[count:]]
    assert len(_revisions(project)) == count


def _filler(column: Any) -> Any:
    """A value for a NOT NULL column the database does not fill itself."""
    python_type = column.type.python_type
    if python_type is bool:
        return True
    if python_type is int:
        return 0
    if python_type is datetime.datetime:
        return datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    return "x"


def _insert(conn: Connection, table: Table, values: dict[str, Any]) -> None:
    """One row with `values`, and a filler for every other NOT NULL column without a database default."""
    row = dict(values)
    for column in table.columns:
        if column.name in row or column.nullable or column.server_default is not None:
            continue
        if column.primary_key and column.autoincrement in (True, "auto"):
            continue
        row[column.name] = _filler(column)
    conn.execute(table.insert().values(**row))


def _seed(conn: Connection) -> None:
    """A user, an organization, a membership and an invitation, written with plain SQL before the extensions exist."""
    metadata = MetaData()
    metadata.reflect(conn, only=["users", "organizations", "memberships", "invitations"])
    users, organizations, memberships, invitations = (
        metadata.tables[name] for name in ("users", "organizations", "memberships", "invitations")
    )
    _insert(conn, users, {"email": "ada@example.com", "password_hash": "x", "name": "Ada", "is_active": True})
    _insert(conn, organizations, {"name": "Acme", "slug": "acme"})
    user_id = conn.execute(select(users.c.id)).scalar_one()
    organization_id = conn.execute(select(organizations.c.id)).scalar_one()
    _insert(conn, memberships, {"user_id": user_id, "organization_id": organization_id, "role": "owner"})
    invited = {"organization_id": organization_id, "email": "bob@example.com", "role": "member", "token_hash": "h"}
    _insert(conn, invitations, {**invited, "expires_at": datetime.datetime(2030, 1, 1)})


def _columns(url: str) -> dict[str, set[str]]:
    def look(conn: Connection) -> dict[str, set[str]]:
        inspector = sa_inspect(conn)
        return {table: {column["name"] for column in inspector.get_columns(table)} for table in ADDED}

    return _on_database(url, look)


def _stored(url: str) -> tuple[Any, ...]:
    """The existing rows' extension values: `is_test`, `onboarding_step`, `created_by_id`, `all_locations`,
    `invite_all_locations`."""

    def read(conn: Connection) -> tuple[Any, ...]:
        metadata = MetaData()
        metadata.reflect(conn, only=list(ADDED))
        users, organizations, memberships = (metadata.tables[name] for name in ("users", "organizations", "memberships"))
        [is_test] = conn.execute(select(users.c.is_test)).scalars().all()
        [(step, created_by)] = conn.execute(select(organizations.c.onboarding_step, organizations.c.created_by_id)).all()
        [all_locations] = conn.execute(select(memberships.c.all_locations)).scalars().all()
        [invite_all] = conn.execute(select(metadata.tables["invitations"].c.invite_all_locations)).scalars().all()
        return (bool(is_test), step, created_by, bool(all_locations), bool(invite_all))

    return _on_database(url, read)


def _extend(project: Path) -> Path:
    """From a plain schema with one row in each table to the extended app's revision, migrated. Returns it."""
    url = os.environ["DATABASE_URL"]
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    [first] = _revisions(project)
    _on_database(url, _seed)
    assert all(not (ADDED[table] & found) for table, found in _columns(url).items())

    (project / "xapp.py").write_text(EXTENDED_APP)
    second = ok("migration:create", "-m", "extensions")
    assert "No changes detected" not in second.output
    assert "WARNING" not in second.output, second.output  # every NOT NULL column it adds has a database default
    [revision] = [path for path in _revisions(project) if path != first]
    source = revision.read_text()
    for column in ("is_test", "onboarding_step", "created_by_id", "all_locations", "invite_all_locations"):
        assert f"sa.Column('{column}'" in source, source
    assert FOREIGN_KEY in source and CHECK in source, source
    # The downgrade drops each column that has a database default together with it: SQL Server refuses to drop a
    # column its (system-named) default constraint is on (error 5074). `created_by_id` has no default.
    downgrade = source.split("def downgrade", 1)[1]
    for column in ("is_test", "onboarding_step", "all_locations", "invite_all_locations"):
        assert re.search(rf"drop_column\(('\w+', )?'{column}', mssql_drop_default=True\)", downgrade), downgrade
    assert re.search(r"drop_column\(('\w+', )?'created_by_id'\)", downgrade), downgrade
    ok("migration:run")
    return revision


def test_adding_extensions_migrates_existing_rows(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    _extend(project)
    assert all(ADDED[table] <= found for table, found in _columns(url).items())
    assert _stored(url) == (False, 0, None, True, True)


def test_second_autogenerate_is_empty(project: Path) -> None:
    """Once the extensions' revision has run, the models and the database agree on the columns, foreign keys,
    indexes and checks. Database defaults are not compared at all (a changed default writes no revision: see
    "Defaults and migrations" in docs/models.md), so this says nothing about them."""
    _extend(project)
    _nothing_changed(project, 2)


def test_downgrade_round_trip(project: Path) -> None:
    url = os.environ["DATABASE_URL"]
    _extend(project)
    ok("migration:rollback")
    assert all(not (ADDED[table] & found) for table, found in _columns(url).items())
    ok("migration:run")
    assert all(ADDED[table] <= found for table, found in _columns(url).items())
    assert _stored(url) == (False, 0, None, True, True)
    _nothing_changed(project, 2)


WITHOUT_ACCOUNT_FIELDS_APP = """
from bast import Bast, Settings
from bast.organizations.models import Invitation, Membership, Organization

from xmodels import InviteFields, MemberFields, OrgFields

app = Bast(
    modules=["xmodels"],
    settings=Settings(),
    model_extensions={Organization: OrgFields, Membership: MemberFields, Invitation: InviteFields},
)
"""


def test_removing_an_extension_column_warns_and_upgrades(project: Path) -> None:
    """A later revision that drops `users.is_test` (a column with a database default) names it in the data-loss
    warning, and upgrades on every database: SQL Server refuses to drop a column its default constraint is on
    (error 5074) unless the drop takes the constraint with it."""
    url = os.environ["DATABASE_URL"]
    _extend(project)
    before = set(_revisions(project))
    (project / "xapp.py").write_text(WITHOUT_ACCOUNT_FIELDS_APP)
    third = ok("migration:create", "-m", "no account fields")
    assert "WARNING: this migration drops data: column users.is_test" in third.output, third.output
    [revision] = set(_revisions(project)) - before
    upgrade = revision.read_text().split("def downgrade", 1)[0]
    assert re.search(r"drop_column\(('\w+', )?'is_test', mssql_drop_default=True\)", upgrade), upgrade
    ok("migration:run")
    assert "is_test" not in _columns(url)["users"]
    assert _stored_organization_and_membership(url) == (0, None, True)
    _nothing_changed(project, 3)


def _stored_organization_and_membership(url: str) -> tuple[Any, ...]:
    def read(conn: Connection) -> tuple[Any, ...]:
        metadata = MetaData()
        metadata.reflect(conn, only=["organizations", "memberships"])
        organizations, memberships = metadata.tables["organizations"], metadata.tables["memberships"]
        [(step, created_by)] = conn.execute(select(organizations.c.onboarding_step, organizations.c.created_by_id)).all()
        [all_locations] = conn.execute(select(memberships.c.all_locations)).scalars().all()
        return (step, created_by, bool(all_locations))

    return _on_database(url, read)


BIO_MODELS = MODELS + """

class BioFields(Model, abstract=True):
    bio: str = ""  # TEXT: no database default
"""

BIO_APP = """
from bast import Bast, Settings
from bast.auth.models import User

from xmodels import BioFields

app = Bast(modules=["xmodels"], settings=Settings(), model_extensions={User: BioFields})
"""


BIO_WARNING = (
    "WARNING: existing rows need a value for column users.bio: give it a database default or fill it in the revision"
)
DROPS_LINE = '    config.attributes["drops"] = _drops(upgrade_ops.ops)\n'
UNFILLED_LINE = '    config.attributes["unfilled"] = _unfilled(upgrade_ops.ops)\n'
UNFILLED_HOOK = '''def _unfilled(ops: list[Any]) -> list[str]:
    """Every NOT NULL column the revision adds to a table that exists with no database default."""
    found: list[str] = []
    for op in ops:
        if type(op).__name__ == "AddColumnOp":
            if not op.column.nullable and op.column.server_default is None:
                found.append(f"column {op.table_name}.{op.column.name}")
        elif hasattr(op, "ops"):
            found.extend(_unfilled(op.ops))
    return found


'''


def _without_hook(env: str) -> str:
    """`env` as a project made before the warning has it (main's template): no `_unfilled` hook."""
    env = env.replace(UNFILLED_LINE, "")
    start = env.find("def _unfilled(")
    if start != -1:
        env = env[:start] + env[env.index("def _adds_organization_column(", start) :]
    return env


def _with_old_hook(env: str) -> str:
    """`env` with the hook an earlier build of this branch (and its upgrade note) put in env.py."""
    plain = _without_hook(env)
    return plain.replace(DROPS_LINE, DROPS_LINE + UNFILLED_LINE).replace(
        "def _adds_organization_column(", UNFILLED_HOOK + "def _adds_organization_column("
    )


@pytest.mark.parametrize("env", ["scaffolded", "without_hook", "with_old_hook"])
def test_adding_a_not_null_column_with_no_database_default_warns(project: Path, env: str) -> None:
    """The column is added to a table that has rows, and nothing fills them: `migration:create` says so, once,
    whatever the project's env.py: the one scaffolded now, one made before the warning, or one that kept the hook
    an earlier build put there."""
    ok("migration:create", "-m", "initial")
    ok("migration:run")
    path = project / "migrations" / "env.py"
    if env == "without_hook":
        path.write_text(_without_hook(path.read_text()))
        assert "_unfilled" not in path.read_text()
    elif env == "with_old_hook":
        path.write_text(_with_old_hook(path.read_text()))
        assert UNFILLED_LINE in path.read_text()
    (project / "xmodels.py").write_text(BIO_MODELS)
    (project / "xapp.py").write_text(BIO_APP)
    sys.modules.pop("xmodels", None)
    second = ok("migration:create", "-m", "bio")
    assert second.output.count(BIO_WARNING) == 1, second.output
