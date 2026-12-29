"""`Bast(model_extensions=...)` (17tnw2bu3a4): checked before anything is configured, kept by the other
callers of `registry.configure`, and seeded by `client.users.create` and `client.orgs.create`."""

import datetime
import os
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from alembic import command
from alembic.config import Config

from bast._context import context, system
from bast import Bast, ChangeLogged, Model, Settings, field
from bast.auth.models import ApiKey, User
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.models import registry
from bast.organizations.backfill import write_backfill
from bast.organizations.models import Invitation, Membership, Organization
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url

if TYPE_CHECKING:
    from sqlalchemy import Connection

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

FEATURES = ["database", "auth", "organizations"]


class AccountFields(Model, abstract=True):
    is_test: bool = False
    nickname: str | None = field(default=None, max_length=40)


class OrgFields(Model, abstract=True):
    onboarding_step: int = 0


class MemberFields(Model, abstract=True):
    all_locations: bool = True


class InviteFields(Model, abstract=True):
    all_locations: bool = True


class Second(Model, abstract=True):
    score: int | None = None


class Plain:
    pass


def _app(settings: Settings, features: list[str] | None = None, **extensions: Any) -> Bast:
    return Bast(features=FEATURES if features is None else features, settings=settings, **extensions)


def test_normalized(settings: Settings, fresh_process: None) -> None:
    app = _app(settings, model_extensions={User: AccountFields, Organization: [OrgFields, Second]})
    assert app.model_extensions == {User: (AccountFields,), Organization: (OrgFields, Second)}
    assert "is_test" in User.__table__.c  # pyright: ignore[reportAttributeAccessIssue]


def test_invitation_is_a_target(settings: Settings, fresh_process: None) -> None:
    app = _app(settings, model_extensions={Invitation: InviteFields})
    assert app.model_extensions == {Invitation: (InviteFields,)}
    assert "all_locations" in Invitation.__table__.c  # pyright: ignore[reportAttributeAccessIssue]


def test_none_is_an_empty_dict(settings: Settings, fresh_process: None) -> None:
    assert _app(settings).model_extensions == {}


@pytest.mark.parametrize(
    ("extensions", "features", "message"),
    [
        (
            {ApiKey: AccountFields},
            FEATURES,
            "is not a model Bast lets an app extend; extend User, Organization, Membership or Invitation",
        ),
        (
            {Invitation: InviteFields},
            ["database", "auth"],
            "model_extensions: Invitation needs the 'organizations' feature, which is off",
        ),
        ({"User": AccountFields}, FEATURES, "'User' is not a model Bast lets an app extend"),
        (
            {Organization: OrgFields},
            ["database", "auth"],
            "model_extensions: Organization needs the 'organizations' feature, which is off",
        ),
        ({User: AccountFields}, ["database"], "model_extensions: User needs the 'auth' feature, which is off"),
        (
            {User: User},
            FEATURES,
            f"model_extensions[User]: {User!r} is not an abstract model; declare it as class X(Model, abstract=True)",
        ),
        ({User: Plain}, FEATURES, "is not an abstract model; declare it as class X(Model, abstract=True)"),
        ({User: [Plain()]}, FEATURES, "is not an abstract model; declare it as class X(Model, abstract=True)"),
        ({User: [AccountFields, AccountFields]}, FEATURES, "model_extensions[User]: AccountFields is attached twice"),
        (
            {User: AccountFields},
            [],
            "model_extensions adds columns to tables: it needs the 'database' feature",
        ),
    ],
)
def test_refusals(
    extensions: dict[Any, Any], features: list[str], message: str, settings: Settings, fresh_process: None
) -> None:
    with pytest.raises(ConfigurationError) as raised:
        _app(settings, features, model_extensions=extensions)
    assert message in str(raised.value)
    assert "is_test" not in User.__table__.c  # pyright: ignore[reportAttributeAccessIssue]


class Recorded(ChangeLogged, abstract=True):
    recorded_note: str | None = None


class WithMethod(Model, abstract=True):
    given_name: str | None = None

    def shout(self) -> str:
        return (self.given_name or "").upper()


class Overrides(Model, abstract=True):
    given_name: str | None = None

    async def save(self) -> None:
        """Never Bast's."""


@pytest.mark.parametrize("extension", [Recorded, Overrides])
@pytest.mark.parametrize("target", [User, Organization, Membership, Invitation])
def test_an_app_does_not_start_with_what_it_would_lose_or_replace(
    target: type[Model], extension: type[Model], settings: Settings, fresh_process: None
) -> None:
    """Refused when the app is built, and the next app starts with plain tables (17tnw2bwvdj, 17tnw2bwxmu)."""
    with pytest.raises(ConfigurationError, match=f"^{extension.__name__}.*{target.__name__}"):
        _app(settings, model_extensions={target: extension})
    _app(settings)
    assert not {"recorded_note", "given_name"} & set(target.__table__.c.keys())


@pytest.mark.parametrize("target", [User, Organization, Membership, Invitation])
def test_a_method_works_in_an_app_and_is_gone_in_the_next(
    target: type[Model], settings: Settings, fresh_process: None
) -> None:
    _app(settings, model_extensions={target: WithMethod})
    record: Any = target(given_name="ada")
    assert (record.shout(), isinstance(record, WithMethod)) == ("ADA", True)
    _app(settings)
    assert not hasattr(target, "shout")


def test_app_without_extensions_after_one_with(settings: Settings, fresh_process: None) -> None:
    _app(settings, model_extensions={User: AccountFields})
    assert "is_test" in User.__table__.c  # pyright: ignore[reportAttributeAccessIssue]
    _app(settings)
    assert "is_test" not in User.__table__.c  # pyright: ignore[reportAttributeAccessIssue]
    assert not hasattr(User, "is_test")


def test_backfill_keeps_extensions(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    _app(settings, model_extensions={Membership: MemberFields})
    (tmp_path / "alembic.ini").write_text("")
    config = Config(str(tmp_path / "alembic.ini"))
    config.set_main_option("script_location", str(tmp_path / "migrations"))
    command.init(config, str(tmp_path / "migrations"))
    write_backfill(config, frozenset(FEATURES), "Acme", "acme")
    assert "all_locations" in Membership.__table__.c  # pyright: ignore[reportAttributeAccessIssue]
    assert registry.configured_extensions() == {Membership: (MemberFields,)}


class OrgNote(Model, abstract=True):
    note: str = "x"  # TEXT: no database default


class MemberNote(Model, abstract=True):
    member_note: str = "m"
    tier: int = 2  # has a database default


class FactoryDefault(Model, abstract=True):
    token: uuid.UUID = field(default=uuid.uuid4)


ASYNC_ENV = """
import asyncio

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine


def run(connection):
    context.configure(connection=connection, target_metadata=None, render_as_batch=connection.dialect.name == "sqlite")
    with context.begin_transaction():
        context.run_migrations()


async def main():
    engine = create_async_engine(context.config.get_main_option("sqlalchemy.url"), poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()
    await engine.dispose()


asyncio.run(main())
"""


def _backfill_url(tmp_path: Path) -> str:
    """The database the backfill runs on: the suite's configured one (`TEST_DATABASE_URL`), else a SQLite file."""
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path / 'backfill.db'}"


def _on_backfill_database(url: str, work: "Callable[[Connection], None]") -> None:
    import asyncio

    from sqlalchemy import pool as sa_pool
    from sqlalchemy.ext.asyncio import create_async_engine

    async def go() -> None:
        engine = create_async_engine(url, poolclass=sa_pool.NullPool)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(work)
        finally:
            await engine.dispose()

    asyncio.run(go())


def _drop_everything(conn: "Connection") -> None:
    import sqlalchemy as sa

    metadata = sa.MetaData()
    metadata.reflect(conn)
    metadata.drop_all(conn)


def _backfill_config(tmp_path: Path) -> tuple[Config, str]:
    """An Alembic script directory in `tmp_path` whose env.py runs its revisions on `_backfill_url`."""
    (tmp_path / "alembic.ini").write_text("")
    config = Config(str(tmp_path / "alembic.ini"))
    config.set_main_option("script_location", str(tmp_path / "migrations"))
    command.init(config, str(tmp_path / "migrations"))
    (tmp_path / "migrations" / "env.py").write_text(ASYNC_ENV)
    url = _backfill_url(tmp_path)
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    config.config_file_name = None  # the empty alembic.ini configures no logging
    return config, url


def _one_user(conn: "Connection") -> None:
    """A project with one user, before organizations: only the columns the backfill reads."""
    import sqlalchemy as sa

    users = sa.Table(
        "users",
        sa.MetaData(),
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("created_at", sa.DateTime(timezone=True)),
    )
    users.create(conn)
    conn.execute(users.insert().values(id=1, created_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)))


def _rows(conn: "Connection", sql: str) -> list[tuple[Any, ...]]:
    import sqlalchemy as sa

    return [tuple(row) for row in conn.execute(sa.text(sql)).all()]


def test_backfill_fills_extension_defaults(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    """A NOT NULL extension field with no database default gets its constant default in the rows the backfill
    inserts: the organization, and each user's membership. On the configured test database (SQLite by default)."""
    _app(settings, model_extensions={Organization: OrgNote, Membership: MemberNote})
    config, url = _backfill_config(tmp_path)
    _on_backfill_database(url, _drop_everything)
    try:
        _on_backfill_database(url, _one_user)
        write_backfill(config, frozenset(FEATURES), "Acme", "acme")
        command.upgrade(config, "head")
        found: dict[str, list[tuple[Any, ...]]] = {}

        def read(conn: "Connection") -> None:
            found["organizations"] = _rows(conn, "SELECT slug, note FROM organizations")
            found["memberships"] = _rows(conn, "SELECT user_id, member_note, tier FROM memberships")

        _on_backfill_database(url, read)
        assert found == {"organizations": [("acme", "x")], "memberships": [(1, "m", 2)]}
    finally:
        _on_backfill_database(url, _drop_everything)


def test_backfill_refuses_a_default_it_cannot_write(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    _app(settings, model_extensions={Membership: FactoryDefault})
    config, _ = _backfill_config(tmp_path)
    with pytest.raises(ConfigurationError) as raised:
        write_backfill(config, frozenset(FEATURES), "Acme", "acme")
    message = str(raised.value)
    assert "Membership.token (from FactoryDefault)" in message
    assert "give it a constant default the database can store, or make it nullable" in message
    assert list((tmp_path / "migrations" / "versions").glob("*.py")) == []
    assert registry.configured_extensions() == {Membership: (FactoryDefault,)}


class EvilText(str):
    def __repr__(self) -> str:
        return "__import__('os').system('echo owned')"


class EvilNote(Model, abstract=True):
    note: str = EvilText("x")


def test_backfill_refuses_a_str_subclass_default(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    """A subclass's repr would be written into the migration as code: only the built-in types are constants."""
    _app(settings, model_extensions={Organization: EvilNote})
    config, _ = _backfill_config(tmp_path)
    with pytest.raises(ConfigurationError, match=r"Organization\.note \(from EvilNote\): .*give it a constant default"):
        write_backfill(config, frozenset(FEATURES), "Acme", "acme")
    revisions = list((tmp_path / "migrations" / "versions").glob("*.py"))
    assert revisions == []
    assert not any("echo owned" in path.read_text() for path in (tmp_path / "migrations").rglob("*.py"))


def test_search_helper_keeps_extensions(settings: Settings, fresh_process: None) -> None:
    from bast.testing.search import _isolated  # pyright: ignore[reportPrivateUsage]

    _app(settings, model_extensions={User: AccountFields})
    with _isolated():
        pass
    assert "is_test" in User.__table__.c  # pyright: ignore[reportAttributeAccessIssue]


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    configured = settings.model_copy(update={"database_url": test_database_url(tmp_path)})
    app = _app(configured, model_extensions={User: AccountFields, Organization: OrgFields})
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


async def test_users_create_takes_extension_fields(client: TestClient) -> None:
    user: Any = await client.users.create(email="a@example.test", is_test=True, nickname="ada")
    assert user.is_test is True
    assert user.nickname == "ada"
    async with context(actor=system("test"), org=None):
        fresh: Any = await User.where(id=user.id).first()
    assert fresh.is_test is True
    other: Any = await client.users.create(email="b@example.test")
    assert other.is_test is False


async def test_orgs_create_takes_extension_fields(client: TestClient) -> None:
    org: Any = await client.orgs.create("Acme", onboarding_step=3)
    assert org.onboarding_step == 3
    async with context(actor=system("test"), org=None):
        fresh: Any = await Organization.where(id=org.id).first()
    assert fresh.onboarding_step == 3


async def test_users_create_refuses_other_fields(client: TestClient) -> None:
    with pytest.raises(TypeError, match=r"client\.users\.create: User has no extension field 'email_verified'"):
        await client.users.create(email_verified=True)
    with pytest.raises(TypeError, match=r"client\.users\.create: User has no extension field 'nope'"):
        await client.users.create(nope=1)


async def test_orgs_create_refuses_other_fields(client: TestClient) -> None:
    with pytest.raises(TypeError, match=r"client\.orgs\.create: Organization has no extension field 'slug'"):
        await client.orgs.create("Acme", slug="x")
