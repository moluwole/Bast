"""Turning `organizations` on in a project that already has rows (Review Focus 5).

`panther migration:create` refuses to add `organization_id` to existing tables that have rows (or
when `users` has one) and points to `panther organizations:backfill`, whose migration moves every
row, API key and user into one organization (and whose downgrade restores the app-wide state). The project is a directory with
`config/app.py`, its own models and an app module; the switch from `["database", "auth"]` to
`["database", "auth", "organizations"]` rewrites `config/app.py`. SQLite file, or Postgres with
`TEST_DATABASE_URL`.
"""

import asyncio
import importlib
import importlib.util
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner, Result
from sqlalchemy import Connection, MetaData, inspect, pool, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from bast import cli
from bast.database import engine as bast_db

BACKFILL_NEEDED = (
    "Turning on organizations for existing tables needs a backfill: "
    "run 'panther organizations:backfill --name <organization name>'"
)
PASSWORD = "correct horse battery staple"
WITHOUT = ["database", "auth"]
WITH = ["database", "auth", "organizations"]
AUDITED = ["database", "auth", "audit"]
AUDITED_WITH = ["database", "auth", "audit", "organizations"]
TOOLED = ["database", "auth", "mcp"]
TOOLED_WITH = ["database", "auth", "mcp", "organizations"]
PROJECT_MODULES = ("bfapp", "bfmodels", "bftools", "config", "config.app")

MODELS_SOURCE = '''
from typing import Any

from bast import Model, policy
from bast._context import Actor
from bast.models.fields import field


class Customer(Model):
    name: str
    email: str = field(unique=True, max_length=320)

    class Meta:
        expose = ["list", "get", "create"]


class Invoice(Model):
    customer: Customer
    total: int


def _member(actor: Actor, record: Any | None) -> bool:
    return bool(actor.roles)


for _op in ("list", "get", "create"):
    policy(f"customers.{_op}")(_member)
'''

APP_SOURCE = """
from bast import Bast, Settings

app = Bast(modules=["bfmodels"], settings=Settings())
"""


TOOLS_SOURCE = """
from typing import Any

from bast import Action, Context, policy
from bast._context import Actor


@policy("bftools.who")
def _signed_in(actor: Actor, record: Any | None) -> bool:
    return actor.type == "user"


class Who(Action):
    \"\"\"Who is calling, in which organization.\"\"\"

    policy = "bftools.who"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> dict[str, Any]:
        return {"id": ctx.actor.id, "roles": sorted(ctx.actor.roles), "organization_id": ctx.organization_id}
"""

TOOLED_APP_SOURCE = """
from bast import Bast, Settings

app = Bast(modules=["bfmodels", "bftools"], settings=Settings())
"""


def _purge() -> None:
    for name in PROJECT_MODULES:
        sys.modules.pop(name, None)


def _set_features(project: Path, features: list[str]) -> None:
    (project / "config" / "app.py").write_text(f"features = {features!r}\n")
    for name in ("bfapp", "config", "config.app"):  # the models stay imported (declared once)
        sys.modules.pop(name, None)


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


@pytest.fixture
def project_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Iterator[Path]:
    """A project with features ["database", "auth"], its own models and an empty database."""
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/backfill.db"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "bfmodels.py").write_text(MODELS_SOURCE)
    (tmp_path / "bfapp.py").write_text(APP_SOURCE)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_KEY", "backfill-tests-secret-key-at-least-32-bytes")
    monkeypatch.setenv("APP_MODULE", "bfapp:app")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # config/app.py is rewritten within a second
    _purge()
    _set_features(tmp_path, WITHOUT)
    _in_database(url, _drop_everything)
    try:
        yield tmp_path
    finally:
        _purge()
        bast_db.reset()
        _in_database(url, _drop_everything)


def invoke(*args: str) -> Result:
    return CliRunner().invoke(cli.main, list(args))


def _ok(*args: str) -> Result:
    result = invoke(*args)
    assert result.exit_code == 0, result.output
    return result


def _http[T](steps: Callable[[httpx.AsyncClient], Awaitable[T]]) -> T:
    """Run `steps` against the project's app (built for the current config/app.py)."""

    async def go() -> T:
        sys.modules.pop("bfapp", None)
        app = importlib.import_module("bfapp").app
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await steps(client)
        finally:
            await app.database.engine.dispose()
            bast_db.reset()
            sys.modules.pop("bfapp", None)  # the next command builds its own app

    return asyncio.run(go())


async def _login(client: httpx.AsyncClient, email: str = "ada@example.com") -> dict[str, str]:
    r = await client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _url() -> str:
    return os.environ["DATABASE_URL"]


def _rows(statement: str) -> list[tuple[Any, ...]]:
    return _in_database(_url(), lambda conn: [tuple(row) for row in conn.execute(text(statement))])


def _tables() -> set[str]:
    return _in_database(_url(), lambda conn: set(inspect(conn).get_table_names()))


def _columns(table: str) -> dict[str, dict[str, Any]]:
    return _in_database(_url(), lambda conn: {c["name"]: dict(c) for c in inspect(conn).get_columns(table)})


def _uniques(table: str) -> set[str]:
    """The unique constraints' names. SQLAlchemy does not reflect them on SQL Server: there they are read
    from `sys.key_constraints` (type UQ), so a plain unique index does not count."""

    def names(conn: Connection) -> set[str]:
        if conn.dialect.name == "mssql":
            rows = conn.execute(
                text("SELECT name FROM sys.key_constraints WHERE type = 'UQ' AND parent_object_id = OBJECT_ID(:t)"),
                {"t": table},
            )
            return {str(row[0]) for row in rows}
        return {str(u["name"]) for u in inspect(conn).get_unique_constraints(table)}

    return _in_database(_url(), names)


def _revisions(project: Path) -> list[Path]:
    return sorted((project / "migrations" / "versions").glob("*.py"))


def _project_with_rows(project: Path) -> str:
    """Migrate without organizations; Ada (global roles owner and editor), Bo (no role), 3
    customers, an invoice and an API key. Returns the API key."""
    _ok("migration:create", "-m", "initial")
    _ok("migration:run")

    async def register(client: httpx.AsyncClient) -> None:
        for name in ("Ada", "Bo"):
            r = await client.post(
                "/api/auth/register",
                json={"email": f"{name.lower()}@example.com", "password": PASSWORD, "name": name},
            )
            assert r.status_code in (200, 201), r.text

    _http(register)
    _ok("users:grant", "ada@example.com", "owner")
    _ok("users:grant", "ada@example.com", "editor")

    async def fill(client: httpx.AsyncClient) -> str:
        headers = await _login(client)
        for name in ("Ann", "Bob", "Cy"):
            r = await client.post("/api/customers", json={"name": name, "email": f"{name}@x.io"}, headers=headers)
            assert r.status_code == 201, r.text
        r = await client.post("/api/auth/api-keys", json={"name": "ci", "role": "member"}, headers=headers)
        assert r.status_code in (200, 201), r.text
        return r.json()["api_key"]

    api_key = _http(fill)
    first_customer = _rows("SELECT min(id) FROM customers")[0][0]
    _in_database(
        _url(),
        lambda conn: conn.execute(
            text(
                "INSERT INTO invoices (customer_id, total, created_at, updated_at) "
                "VALUES (:customer, 42, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"customer": first_customer},
        ),
    )
    return api_key


def _user_ids() -> tuple[int, int]:
    ((ada,),) = _rows("SELECT id FROM users WHERE email = 'ada@example.com'")
    ((bo,),) = _rows("SELECT id FROM users WHERE email = 'bo@example.com'")
    return ada, bo


def _backfilled(project: Path, features: list[str] = WITH) -> None:
    """Switch organizations on: migration:create refuses, organizations:backfill + migration:run."""
    _set_features(project, features)
    revisions = _revisions(project)
    refused = invoke("migration:create", "-m", "orgs")
    assert refused.exit_code == 2, refused.output
    assert BACKFILL_NEEDED in refused.output
    assert "Traceback" not in refused.output
    assert _revisions(project) == revisions  # nothing written
    written = _ok("organizations:backfill", "--name", "Acme")
    assert "panther migration:run" in written.output
    assert len(_revisions(project)) == len(revisions) + 1
    ran = _ok("migration:run")
    ada, _ = _user_ids()
    assert f"User {ada} keeps the role owner in the organization (dropped: editor)" in ran.output


def test_backfill_moves_existing_rows_into_one_organization(project_db: Path) -> None:
    api_key = _project_with_rows(project_db)
    _backfilled(project_db)

    ((org_id, name, slug),) = _rows("SELECT id, name, slug FROM organizations")
    assert (name, slug) == ("Acme", "acme")
    assert _rows("SELECT organization_id FROM customers") == [(org_id,)] * 3
    assert _rows("SELECT organization_id FROM invoices") == [(org_id,)]
    assert _rows("SELECT organization_id FROM api_keys") == [(org_id,)]
    for table in ("customers", "invoices", "api_keys"):
        assert _columns(table)["organization_id"]["nullable"] is False, table
    assert _uniques("customers") == {"uq_customers_organization_id_email"}
    ada, bo = _user_ids()
    assert _rows("SELECT user_id, organization_id, role FROM memberships ORDER BY user_id") == [
        (ada, org_id, "owner"),
        (bo, org_id, "member"),  # no app-wide role: still a member (ruling R9)
    ]
    assert "user_roles" not in _tables()

    # The registered models and the database now agree.
    again = _ok("migration:create", "-m", "after backfill")
    assert "No changes detected" in again.output

    async def use(client: httpx.AsyncClient) -> None:
        headers = await _login(client)
        listed = await client.get("/api/customers", headers={**headers, "X-Organization": str(org_id)})
        assert listed.status_code == 200, listed.text
        assert sorted(c["name"] for c in listed.json()["items"]) == ["Ann", "Bob", "Cy"]
        by_key = await client.get("/api/customers", headers={"X-API-Key": api_key, "X-Organization": str(org_id)})
        assert by_key.status_code == 200, by_key.text
        assert len(by_key.json()["items"]) == 3
        roleless = await _login(client, "bo@example.com")
        by_bo = await client.get("/api/customers", headers={**roleless, "X-Organization": str(org_id)})
        assert by_bo.status_code == 200, by_bo.text
        assert len(by_bo.json()["items"]) == 3

    _http(use)


def test_turning_organizations_on_keeps_the_tablewide_public_id_key(project_db: Path) -> None:
    """With `public_ids = "uid"` the public id is unique across the whole table, organizations or not: the
    backfill revision neither drops nor adds `uq_customers_uid`, and adds no per-organization key for it (ticket
    17tnw2bu6zd). The email, a plain unique column, still moves to its per-organization key. Only the revision's
    text is checked: running it with public ids is ticket 17tnw2bu8ke."""
    app_config = project_db / "config" / "app.py"

    def configure(features: list[str]) -> None:
        app_config.write_text(f"features = {features!r}\npublic_ids = 'uid'\n")
        for name in ("bfapp", "config", "config.app"):
            sys.modules.pop(name, None)

    configure(WITHOUT)
    _ok("migration:create", "-m", "initial")
    _ok("migration:run")
    assert {"uq_customers_uid", "uq_customers_email"} <= _uniques("customers")

    configure(WITH)
    before = set(_revisions(project_db))
    _ok("organizations:backfill", "--name", "Acme")
    (written,) = set(_revisions(project_db)) - before
    revision = written.read_text()
    assert "uq_customers_email" in revision  # the file is the backfill: it moves the email's key
    assert "uq_customers_uid" not in revision
    assert "uq_customers_organization_id_uid" not in revision


def test_backfill_downgrade_restores_global_state(project_db: Path) -> None:
    _project_with_rows(project_db)
    _backfilled(project_db)
    ada, _ = _user_ids()

    _ok("migration:rollback")

    tables = _tables()
    assert not {"organizations", "memberships", "invitations"} & tables  # the upgrade created them
    assert _rows("SELECT user_id, role FROM user_roles") == [(ada, "owner")]  # none for Bo ("member")
    for table in ("customers", "invoices", "api_keys"):
        assert "organization_id" not in _columns(table), table
    assert _uniques("customers") == {"uq_customers_email"}
    assert len(_rows("SELECT id FROM customers")) == 3

    (backfill,) = (path for path in _revisions(project_db) if path.name.endswith("_organizations_backfill.py"))
    backfill.unlink()  # organizations go off again: the backfill migration goes too
    _set_features(project_db, WITHOUT)
    assert "No changes detected" in _ok("migration:create", "-m", "back to global").output

    async def use(client: httpx.AsyncClient) -> None:
        listed = await client.get("/api/customers", headers=await _login(client))
        assert listed.status_code == 200, listed.text
        assert len(listed.json()["items"]) == 3

    _http(use)


LEDGER_SOURCE = """

from bast import AppendOnly


class LedgerEntry(AppendOnly):
    memo: str = field(unique=True, max_length=40)
"""


def _refuses_a_change() -> bool:
    refused: set[bool] = set()
    for statement in ("UPDATE ledger_entries SET memo = 'b'", "DELETE FROM ledger_entries"):
        try:
            _in_database(_url(), lambda conn, sql=statement: conn.execute(text(sql)))
        except DBAPIError as exc:
            assert "ledger_entries is append-only" in str(exc)
            refused.add(True)
        else:
            refused.add(False)
    return refused == {True}


def test_an_append_only_models_rows_move_too_and_it_stays_append_only(project_db: Path) -> None:
    with (project_db / "bfmodels.py").open("a") as models:
        models.write(LEDGER_SOURCE)
    _project_with_rows(project_db)
    _in_database(
        _url(),
        lambda conn: conn.execute(
            text(
                "INSERT INTO ledger_entries (memo, created_at, updated_at) "
                "VALUES ('a', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        ),
    )
    assert _refuses_a_change()

    _backfilled(project_db)
    [(organization_id,)] = _rows("SELECT id FROM organizations")
    assert _rows("SELECT memo, organization_id FROM ledger_entries") == [("a", organization_id)]
    assert _refuses_a_change()
    assert "No changes detected" in _ok("migration:create", "-m", "nothing").output

    _ok("migration:rollback")
    assert "organization_id" not in _columns("ledger_entries")
    assert _rows("SELECT memo FROM ledger_entries") == [("a",)]
    assert _refuses_a_change()


CONSENT_SOURCE = """

from bast import AppendOnly


class LedgerEntry(AppendOnly):
    memo: str = field(unique=True, max_length=40)

    class Meta:
        requires = ["organizations"]
"""


def test_an_append_only_model_that_needs_organizations_starts_append_only(project_db: Path) -> None:
    with (project_db / "bfmodels.py").open("a") as models:
        models.write(CONSENT_SOURCE)
    _project_with_rows(project_db)
    _backfilled(project_db)
    _in_database(
        _url(),
        lambda conn: conn.execute(
            text(
                "INSERT INTO ledger_entries (organization_id, memo, created_at, updated_at) "
                "SELECT id, 'a', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM organizations"
            )
        ),
    )
    assert _refuses_a_change()
    assert "No changes detected" in _ok("migration:create", "-m", "nothing").output


def test_backfill_downgrade_refuses_while_another_organization_owns_rows(project_db: Path) -> None:
    _project_with_rows(project_db)
    _backfilled(project_db)

    def other_organization(conn: Connection) -> None:
        conn.execute(
            text(
                "INSERT INTO organizations (name, slug, created_at, updated_at) "
                "VALUES ('Other', 'other', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO customers (organization_id, name, email, created_at, updated_at) "
                "SELECT id, 'Zed', 'zed@x.io', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM organizations "
                "WHERE slug = 'other'"
            )
        )

    _in_database(_url(), other_organization)
    result = invoke("migration:rollback")
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "Rollback failed: customers has rows of other organizations" in result.output
    assert "organization_id" in _columns("customers")
    assert "user_roles" not in _tables()


def test_backfill_slug_option_and_validation(project_db: Path) -> None:
    _ok("migration:create", "-m", "initial")
    _set_features(project_db, WITH)
    bad = invoke("organizations:backfill", "--name", "Acme", "--slug", "Not A Slug")
    assert bad.exit_code == 2
    assert "--slug" in bad.output
    _ok("organizations:backfill", "--name", "Acme Ltd.", "--slug", "acme-hq")
    (backfill,) = (project_db / "migrations" / "versions").glob("*_organizations_backfill.py")
    source = backfill.read_text()
    assert "ORGANIZATION_NAME = 'Acme Ltd.'" in source
    assert "ORGANIZATION_SLUG = 'acme-hq'" in source


def test_backfill_needs_organizations(project_db: Path) -> None:
    result = invoke("organizations:backfill", "--name", "Acme")
    assert result.exit_code == 2
    assert "This command needs the 'organizations' feature: add it to features in config/app.py" in result.output


def test_new_project_with_organizations_is_not_refused(project_db: Path) -> None:
    """Organizations on from the start: the tables are created whole, nothing needs a backfill."""
    _set_features(project_db, WITH)
    _ok("migration:create", "-m", "initial")
    _ok("migration:run")
    assert "No changes detected" in _ok("migration:create", "-m", "again").output


def test_backfill_with_audit_downgrades_and_upgrades_again(project_db: Path) -> None:
    """Audit entries written in the organization lose its id on downgrade (it would point at a
    deleted row and block the foreign key of the next upgrade)."""
    _set_features(project_db, AUDITED)
    _project_with_rows(project_db)
    _backfilled(project_db, AUDITED_WITH)
    ((org_id,),) = _rows("SELECT id FROM organizations")
    assert "No changes detected" in _ok("migration:create", "-m", "after the backfill").output

    async def audited(client: httpx.AsyncClient) -> None:
        headers = {**await _login(client), "X-Organization": str(org_id)}
        r = await client.post("/api/customers", json={"name": "Dee", "email": "dee@x.io"}, headers=headers)
        assert r.status_code == 201, r.text

    _http(audited)
    assert _rows("SELECT organization_id FROM bast_audit_entries WHERE action = 'create_customer' ORDER BY id")[-1] == (
        org_id,
    )

    _ok("migration:rollback")
    assert _rows("SELECT count(*) FROM bast_audit_entries WHERE organization_id IS NOT NULL") == [(0,)]
    assert len(_rows("SELECT id FROM bast_audit_entries WHERE action = 'create_customer'")) == 4

    _ok("migration:run")  # the backfill again
    ((again_id,),) = _rows("SELECT id FROM organizations")
    assert _rows("SELECT DISTINCT organization_id FROM customers") == [(again_id,)]
    assert "No changes detected" in _ok("migration:create", "-m", "after the second backfill").output


def test_backfill_keeps_personal_mcp_tokens_working(project_db: Path) -> None:
    """A personal token made before the backfill still works on /mcp after it, in the new organization: each
    new membership is dated to its user's own `created_at` (the user's original membership), so it is no
    newer than the user's tokens. Dated to the backfill, every existing token was a former member's."""
    from tests.support.mcp import body, mcp_client, running

    (project_db / "bftools.py").write_text(TOOLS_SOURCE)
    (project_db / "bfapp.py").write_text(TOOLED_APP_SOURCE)
    _set_features(project_db, TOOLED)
    _project_with_rows(project_db)

    async def make(client: httpx.AsyncClient) -> str:
        r = await client.post("/api/auth/mcp-tokens", json={"name": "Ada laptop"}, headers=await _login(client))
        assert r.status_code == 200, r.text
        return r.json()["token"]

    token = _http(make)
    _backfilled(project_db, TOOLED_WITH)
    ((org_id,),) = _rows("SELECT id FROM organizations")
    assert _rows("SELECT organization_id FROM bast_mcp_tokens") == [(org_id,)]
    dated = "SELECT count(*) FROM memberships m JOIN users u ON u.id = m.user_id WHERE m.created_at = u.created_at"
    assert _rows(dated) == [(2,)]
    assert "No changes detected" in _ok("migration:create", "-m", "after the backfill").output
    ada, _ = _user_ids()

    async def who() -> Any:
        sys.modules.pop("bfapp", None)
        app = importlib.import_module("bfapp").app
        try:
            async with running(app), mcp_client(app, {"Authorization": f"Bearer {token}"}) as client:
                result = await client.call_tool("who", {})
        finally:
            await app.database.engine.dispose()
            bast_db.reset()
            sys.modules.pop("bfapp", None)
        assert result.is_error is False, body(result)
        return body(result)

    assert asyncio.run(who()) == {"id": str(ada), "roles": ["owner"], "organization_id": org_id}


def _conn_dialect() -> str:
    return _in_database(_url(), lambda conn: conn.dialect.name)


def _written_backfill(project: Path) -> Path:
    _set_features(project, AUDITED)
    _project_with_rows(project)
    _set_features(project, AUDITED_WITH)
    before = _revisions(project)
    _ok("organizations:backfill", "--name", "Acme")
    [written] = [path for path in _revisions(project) if path not in before]
    return written


def test_backfill_uses_connection_dialect(project_db: Path) -> None:
    """Whether the audit log's `organization_id` needs a type change is decided when the migration runs, by
    the live connection's dialect (not by a pair of dialects chosen when it was written)."""
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from bast.models.fields import ID_TYPE

    written = _written_backfill(project_db)
    source = written.read_text()
    assert "_differs(" in source
    spec = importlib.util.spec_from_file_location("backfill_under_test", written)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def differs(conn: Connection) -> bool:
        with Operations.context(MigrationContext.configure(conn)):
            return migration._differs(sa.BigInteger(), ID_TYPE)  # pyright: ignore[reportPrivateUsage]

    # ID_TYPE is BIGINT everywhere but SQLite (INTEGER, for its rowid alias).
    assert _in_database(_url(), differs) is (_conn_dialect() == "sqlite")


def test_backfill_warns_on_non_transactional_ddl(project_db: Path) -> None:
    """MySQL, MariaDB and Oracle cannot roll a failed DDL migration back: say so when the backfill is written
    and once before it runs (the migration environment says it, the migration itself no longer does).
    Databases with transactional DDL print nothing."""
    _set_features(project_db, AUDITED)
    _project_with_rows(project_db)
    _set_features(project_db, AUDITED_WITH)
    written = _ok("organizations:backfill", "--name", "Acme")
    ran = _ok("migration:run")
    warned = _conn_dialect() in ("mysql", "mariadb")
    for output in (written.output, ran.output):
        assert output.count("Alembic cannot roll them back") == (1 if warned else 0), output


def test_backfill_server_defaults_follow_the_live_database(project_db: Path) -> None:
    """The timestamp server defaults of the tables the backfill creates are the database's own UTC clock,
    chosen when the migration runs: written as one dialect's SQL (Postgres' `now()`), SQL Server refused
    the migration ("'now' is not a recognized built-in function name")."""
    source = _written_backfill(project_db).read_text()
    assert "server_default=_utc_now()" in source
    assert "sa.text('now()')" not in source
    for dialect, sql in {
        "postgresql": "now()",
        "sqlite": "CURRENT_TIMESTAMP",
        "mysql": "UTC_TIMESTAMP(6)",
        "mariadb": "UTC_TIMESTAMP(6)",
        "mssql": "SYSUTCDATETIME()",
        "oracle": "CURRENT_TIMESTAMP",
    }.items():
        assert f"{dialect!r}: {sql!r}" in source, dialect
    assert 'UTC_NOW_SQL.get(op.get_bind().dialect.name, "CURRENT_TIMESTAMP")' in source  # any other dialect


def test_backfill_migration_imports_nothing_from_bast(project_db: Path) -> None:
    """A generated migration depends only on Alembic and SQLAlchemy: a later rename inside Bast must not
    break `panther migration:*` in user projects. Dialect facts are written into it as literals."""
    source = _written_backfill(project_db).read_text()
    assert "from bast" not in source
    assert "import bast" not in source
    ran = _ok("migration:run")  # and it still runs on this database
    assert "Migrated to head" in ran.output


# Turning organizations on in a project whose tables hold no rows (17tnw2bv7xa): `migration:create` writes the
# ordinary revision, whose upgrade checks the tables are still empty before any DDL; tables with rows still need
# the backfill.

ORG_CHECK = (
    '    if "organizations" in app.features and _adds_organization_column(upgrade_ops.ops):\n'
    "        raise BackfillNeeded()\n"
)
ORG_COLUMN_WARNING = "existing rows need a value for column customers.organization_id"


def _migrated_without_rows() -> None:
    _ok("migration:create", "-m", "initial")
    _ok("migration:run")


def _insert_customer() -> None:
    _in_database(
        _url(),
        lambda conn: conn.execute(
            text(
                "INSERT INTO customers (name, email, created_at, updated_at) "
                "VALUES ('Ann', 'ann@x.io', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        ),
    )


def _register(organization_name: str | None = None) -> int:
    async def go(client: httpx.AsyncClient) -> int:
        body = {"email": "ada@example.com", "password": PASSWORD, "name": "Ada"}
        if organization_name is not None:
            body["organization_name"] = organization_name
        r = await client.post("/api/auth/register", json=body)
        return r.status_code

    return _http(go)


def _alembic_version() -> list[tuple[Any, ...]]:
    return _rows("SELECT version_num FROM alembic_version")


def _assert_turned_on_without_a_backfill(project: Path) -> None:
    revisions = _revisions(project)
    created = _ok("migration:create", "-m", "orgs")
    assert len(_revisions(project)) == len(revisions) + 1
    assert BACKFILL_NEEDED not in created.output
    assert "organization_id" not in created.output, created.output  # no "existing rows need a value" warning
    _ok("migration:run")
    for table in ("customers", "invoices", "api_keys"):
        assert _columns(table)["organization_id"]["nullable"] is False, table
    assert {"organizations", "memberships", "user_roles"} <= _tables()  # user_roles is left alone
    assert _register("Acme") in (200, 201)
    assert ((1,),) == tuple(_rows("SELECT count(*) FROM memberships"))
    assert "No changes detected" in _ok("migration:create", "-m", "again").output


def test_empty_tables_turn_organizations_on_without_a_backfill(project_db: Path) -> None:
    _migrated_without_rows()
    _set_features(project_db, WITH)
    _assert_turned_on_without_a_backfill(project_db)


def test_empty_tables_turn_organizations_on_with_the_env_py_check_of_earlier_builds(project_db: Path) -> None:
    """A project scaffolded before the fix keeps env.py's inline refusal of every `organization_id` added to an
    existing table: Bast's own hook runs first and lets the guarded columns past it."""
    _migrated_without_rows()
    env = project_db / "migrations" / "env.py"
    assert ORG_CHECK in env.read_text()
    _set_features(project_db, WITH)
    _assert_turned_on_without_a_backfill(project_db)


@pytest.mark.parametrize("env", ["scaffolded", "without_the_env_py_check"])
@pytest.mark.parametrize("rows", ["customer", "user"])
def test_rows_still_need_a_backfill(project_db: Path, rows: str, env: str) -> None:
    """A row in a table that gains `organization_id`, or a user (who would be left with no membership): refused
    as before, whatever the project's env.py."""
    _migrated_without_rows()
    if rows == "customer":
        _insert_customer()
    else:
        assert _register() in (200, 201)
    path = project_db / "migrations" / "env.py"
    if env == "without_the_env_py_check":
        path.write_text(path.read_text().replace(ORG_CHECK, ""))
        assert ORG_CHECK not in path.read_text()
    _set_features(project_db, WITH)
    revisions = _revisions(project_db)
    refused = invoke("migration:create", "-m", "orgs")
    assert refused.exit_code == 2, refused.output
    assert BACKFILL_NEEDED in refused.output
    assert "Traceback" not in refused.output
    assert _revisions(project_db) == revisions


@pytest.mark.parametrize("rows", ["customer", "user"])
def test_the_revision_refuses_rows_added_before_it_runs(project_db: Path, rows: str) -> None:
    """Written against empty tables, run where they are not (another database): the upgrade stops before any
    DDL, names the table and the backfill, and the database is as it was."""
    _migrated_without_rows()
    _set_features(project_db, WITH)
    _ok("migration:create", "-m", "orgs")
    if rows == "customer":
        _insert_customer()
        table = "customers"
    else:
        _set_features(project_db, WITHOUT)
        assert _register() in (200, 201)
        _set_features(project_db, WITH)
        table = "users"
    version = _alembic_version()
    tables = _tables()
    ran = invoke("migration:run")
    assert ran.exit_code == 1, ran.output
    assert f"Error: Tables with rows: {table}. This revision turns organizations on for empty tables only." in ran.output
    assert "panther organizations:backfill --name <organization name>" in ran.output
    assert "Traceback" not in ran.output
    assert _alembic_version() == version
    assert _tables() == tables
    assert "organization_id" not in _columns("customers")


def test_no_check_when_organizations_add_no_column_to_an_existing_table(project_db: Path) -> None:
    """Organizations on from the start: the revision creates tables whole and has no emptiness check."""
    _set_features(project_db, WITH)
    _ok("migration:create", "-m", "initial")
    (revision,) = _revisions(project_db)
    assert "organizations:backfill" not in revision.read_text()


def test_allow_drop_tables_drops_user_roles_on_the_empty_path(project_db: Path) -> None:
    """`user_roles` has no model once organizations are on: kept by default, dropped when asked, as any such table."""
    _migrated_without_rows()
    _set_features(project_db, WITH)
    created = _ok("migration:create", "-m", "orgs", "--allow-drop-tables")
    assert "WARNING: this migration drops data: table user_roles" in created.output
    _ok("migration:run")
    assert "user_roles" not in _tables()
    assert "organizations" in _tables()


def _after_the_check(project: Path, code: str) -> None:
    """Put `code`, one line, in the organizations revision's upgrade right after its first emptiness check."""
    (revision,) = [path for path in _revisions(project) if "bast_filled" in path.read_text()]
    lines = revision.read_text().splitlines(keepends=True)
    at = next(i for i, line in enumerate(lines) if "', '.join(bast_filled)" in line)
    lines.insert(at + 1, f"    {code}\n")
    revision.write_text("".join(lines))


def test_each_table_is_checked_again_right_before_its_column(project_db: Path) -> None:
    """MySQL and MariaDB commit each change on its own, so a row can come between the first check and a table's
    ADD COLUMN: each table is checked again right before its column, and the run stops there."""
    _migrated_without_rows()
    _set_features(project_db, WITH)
    _ok("migration:create", "-m", "orgs")
    _after_the_check(
        project_db,
        'op.execute("INSERT INTO customers (name, email, created_at, updated_at) '
        "VALUES ('Ann', 'ann@x.io', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)\")",
    )
    version = _alembic_version()
    ran = invoke("migration:run")
    assert ran.exit_code == 1, ran.output
    assert "Error: Tables with rows: customers. This revision turns organizations on for empty tables only." in ran.output
    assert "panther organizations:backfill --name <organization name>" in ran.output
    assert "Traceback" not in ran.output
    if _conn_dialect() not in ("mysql", "mariadb"):  # one transaction: nothing of the run is left
        assert _alembic_version() == version
        assert "organization_id" not in _columns("customers")


_HELD_LOCKS = {
    "postgresql": (
        "SELECT c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
        "WHERE l.pid = pg_backend_pid() AND l.mode = 'ShareLock'"
    ),
    "mssql": (
        "SELECT OBJECT_NAME(resource_associated_entity_id) FROM sys.dm_tran_locks "
        "WHERE request_session_id = @@SPID AND resource_type = 'OBJECT' AND request_mode = 'S'"
    ),
}


def test_the_check_locks_the_tables_it_checks_until_the_run_ends(project_db: Path) -> None:
    """PostgreSQL and SQL Server: the checked tables stay locked against writes from the check to the end of the
    run's transaction, so no row can come between the check and the ADD COLUMN."""
    dialect = _conn_dialect()
    if dialect not in _HELD_LOCKS:
        pytest.skip(f"no table lock on {dialect}")
    _migrated_without_rows()
    _set_features(project_db, WITH)
    _ok("migration:create", "-m", "orgs")
    _after_the_check(
        project_db,
        "raise CommandError('locked: ' + ','.join(sorted(str(r[0]) for r in op.get_bind().execute(sa.text("
        f"{_HELD_LOCKS[dialect]!r})))))",
    )
    ran = invoke("migration:run")
    assert ran.exit_code == 1, ran.output
    assert "locked: " in ran.output, ran.output
    locked = set(ran.output.split("locked: ", 1)[1].strip().split(","))
    assert {"customers", "invoices", "api_keys", "users", "user_roles"} <= locked, ran.output
