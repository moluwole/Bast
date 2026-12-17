"""`Bast(model_extensions=...)` (17tnw2bu3a4): checked before anything is configured, kept by the other
callers of `registry.configure`, and seeded by `client.users.create` and `client.orgs.create`."""

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config

from bast._context import context, system
from bast import Bast, Model, Settings, field
from bast.auth.models import User
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.models import registry
from bast.organizations.backfill import write_backfill
from bast.organizations.models import Invitation, Membership, Organization
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

FEATURES = ["database", "auth", "organizations"]


class AccountFields(Model, abstract=True):
    is_test: bool = False
    nickname: str | None = field(default=None, max_length=40)


class OrgFields(Model, abstract=True):
    onboarding_step: int = 0


class MemberFields(Model, abstract=True):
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


def test_none_is_an_empty_dict(settings: Settings, fresh_process: None) -> None:
    assert _app(settings).model_extensions == {}


@pytest.mark.parametrize(
    ("extensions", "features", "message"),
    [
        ({Invitation: AccountFields}, FEATURES, "is not a model Bast lets an app extend; extend User, Organization or Membership"),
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


def _backfill_config(tmp_path: Path) -> tuple[Config, str]:
    """An Alembic script directory in `tmp_path` and the SQLite URL its revisions run against."""
    (tmp_path / "alembic.ini").write_text("")
    config = Config(str(tmp_path / "alembic.ini"))
    config.set_main_option("script_location", str(tmp_path / "migrations"))
    command.init(config, str(tmp_path / "migrations"))
    url = f"sqlite:///{tmp_path / 'backfill.db'}"
    config.set_main_option("sqlalchemy.url", url)
    config.config_file_name = None  # the empty alembic.ini configures no logging
    return config, url


def test_backfill_fills_extension_defaults(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    """A NOT NULL extension field with no database default gets its constant default in the rows the backfill
    inserts: the organization, and each user's membership."""
    import sqlalchemy as sa

    _app(settings, model_extensions={Organization: OrgNote, Membership: MemberNote})
    config, url = _backfill_config(tmp_path)
    engine = sa.create_engine(url)
    with engine.begin() as conn:  # a project with one user, before organizations
        conn.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY, created_at TIMESTAMP)"))
        conn.execute(sa.text("INSERT INTO users (id, created_at) VALUES (1, '2026-01-01 00:00:00')"))
    write_backfill(config, frozenset(FEATURES), "Acme", "acme")
    command.upgrade(config, "head")
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT slug, note FROM organizations")).all() == [("acme", "x")]
        assert conn.execute(sa.text("SELECT user_id, member_note, tier FROM memberships")).all() == [(1, "m", 2)]
    engine.dispose()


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
