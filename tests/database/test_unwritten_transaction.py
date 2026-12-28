"""`end_unwritten_transaction(ctx)`: rolls back a context's transaction, so its next statement begins a new one, only
when that can lose nothing: it is the session's own and wrote nothing."""

from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from bast._context import Context, context, open_context, system
from bast.auth import User
from bast.database import Database
from bast.database.session import end_unwritten_transaction
from bast.errors import ConfigurationError, TransactionRolledBack
from bast.settings import Settings
from tests.database.test_lock_timeout import EXPECTED, READ_BACK

SYSTEM = system("test")


def _user(email: str = "a@example.com") -> User:
    return User(email=email, password_hash="x", name="A")


async def _scalar(ctx: Context, sql: str) -> Any:
    return (await ctx.session.execute(text(sql))).scalar_one()


async def _emails() -> list[str]:
    async with context(actor=SYSTEM, org=None):
        return sorted(user.email for user in await User.where().get())


async def test_an_unwritten_transaction_ends_and_the_next_statement_begins_another(database: Database) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await User.where().get()
        assert ctx.session.in_transaction()
        assert await end_unwritten_transaction(ctx) is True
        assert not ctx.session.in_transaction()
        await _user().save()  # the context still commits what follows
    assert await _emails() == ["a@example.com"]


async def test_reads_after_it_see_what_was_committed_meanwhile(database: Database) -> None:
    """On MySQL and MariaDB a transaction keeps reading the database as its first read saw it."""
    async with context(actor=SYSTEM, org=None) as ctx:
        assert await User.where().get() == []
        async with context(actor=SYSTEM, org=None):
            await _user().save()
        await end_unwritten_transaction(ctx)
        assert len(await User.where().get()) == 1


async def test_a_context_that_ran_nothing_has_nothing_to_end(database: Database) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        assert await end_unwritten_transaction(ctx) is False


@pytest.mark.parametrize("how", ["saved", "sql", "row lock", "changed", "added"])
async def test_a_transaction_that_wrote_or_locked_stays_open(database: Database, how: str) -> None:
    async with context(actor=SYSTEM, org=None):
        await _user("old@example.com").save()
    async with context(actor=SYSTEM, org=None) as ctx:
        old = await User.where(email="old@example.com").first_or_fail()
        if how == "saved":
            await _user().save()
        elif how == "sql":
            await ctx.session.execute(text("UPDATE users SET name = 'B'"))
        elif how == "row lock":
            await User.where().for_update().get()
        elif how == "changed":
            old.name = "B"
        else:
            ctx.session.add(_user())
        assert await end_unwritten_transaction(ctx) is False
        assert ctx.session.in_transaction()
        assert old.email == "old@example.com"
    assert ("a@example.com" in await _emails()) is (how in ("saved", "added"))


async def test_a_write_bast_did_not_notice_is_undone_never_committed(database: Database) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await _user().save()
        ctx.wrote = False  # as after a `SELECT` of a function that writes
        assert await end_unwritten_transaction(ctx) is True
    assert await _emails() == []


async def test_a_savepoint_stays_open(database: Database) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        async with ctx.session.begin_nested():
            await User.where().get()
            assert await end_unwritten_transaction(ctx) is False


async def test_a_refused_statement_is_not_forgiven(database: Database) -> None:
    """Swallowed or not, a refusal finishes the transaction: ending it here must not hide that."""
    with pytest.raises(TransactionRolledBack):
        async with context(actor=SYSTEM, org=None) as ctx:
            try:
                await ctx.session.execute(text("SELECT nothing FROM no_such_table"))
            except Exception:
                pass
            await end_unwritten_transaction(ctx)


@pytest.mark.parametrize("mode", ["conditional_savepoint", "create_savepoint", "rollback_only", "control_fully"])
async def test_an_outer_transaction_and_its_rows_stay(database: Database, mode: Any) -> None:
    """A test suite may bind the session to a connection whose transaction it opened itself and rolls back at the end.
    SQLAlchemy's own rollback would take that transaction, and the suite's rows, with it. This also pins
    `SessionTransaction._connections`, which has no public counterpart."""
    async with database.engine.connect() as connection:
        outer = await connection.begin()
        await connection.execute(User.__table__.insert().values(email="outer@example.com", password_hash="x", name="O"))
        async with AsyncSession(bind=connection, join_transaction_mode=mode) as session:
            async with context(actor=SYSTEM, org=None) as ctx:
                mine, ctx.session = ctx.session, session
                await session.execute(select(User.__table__.c.id))
                assert await end_unwritten_transaction(ctx) is False
                assert outer.is_active
                count = await connection.scalar(select(func.count()).select_from(User.__table__))
                assert count == 1
                ctx.session = mine
        if outer.is_active:  # in `control_fully` mode, closing the session has ended it
            await outer.rollback()


async def test_loaded_objects_can_still_be_read(database: Database) -> None:
    """Detached, not expired: reading an expired one outside a query fails (`MissingGreenlet`)."""
    async with context(actor=SYSTEM, org=None):
        await _user().save()
    async with context(actor=SYSTEM, org=None) as ctx:
        loaded = await User.where().first_or_fail()
        assert await end_unwritten_transaction(ctx) is True
        assert {column.key: getattr(loaded, column.key) for column in User.__table__.columns}["email"] == "a@example.com"
        assert await User.find_or_fail(loaded.id) is not loaded


# --- what every transaction of the context starts with applies to the next one too --------------------------------


async def test_a_read_only_context_stays_read_only(database: Database) -> None:
    async with context(actor=SYSTEM, org=None) as writer:
        assert not writer.read_only
    with pytest.raises(ConfigurationError):
        async with open_context(
            actor=SYSTEM, org=None, via="internal", label="t", defer_events=True, read_only=True, audit_writes=False,
        ) as ctx:  # fmt: skip
            await User.where().get()
            assert await end_unwritten_transaction(ctx) is True
            if database.engine.dialect.name == "postgresql":
                assert await _scalar(ctx, "SHOW transaction_read_only") == "on"
            await _user().save()


async def test_the_statement_timeout_applies_again(database: Database) -> None:
    if database.engine.dialect.name != "postgresql":
        pytest.skip("only PostgreSQL sets it per transaction and can read it back")
    async with open_context(
        actor=SYSTEM, org=None, via="internal", label="t", defer_events=True, read_only=False, audit_writes=False,
        statement_timeout=7,
    ) as ctx:  # fmt: skip
        assert await _scalar(ctx, "SHOW statement_timeout") == "7s"
        assert await end_unwritten_transaction(ctx) is True
        assert await _scalar(ctx, "SHOW statement_timeout") == "7s"


async def test_the_lock_limit_applies_again(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    url = database.engine.url.render_as_string(hide_password=False)
    limited = Database(url, Settings(app_key=SecretStr("k" * 32), database_lock_timeout=2.5))
    name = limited.engine.dialect.name
    monkeypatch.setattr("bast.database.session.get_database", lambda: limited)
    try:
        async with context(actor=SYSTEM, org=None) as ctx:
            for _ in range(2):
                assert await _scalar(ctx, READ_BACK[name]) == EXPECTED[name]
                assert await end_unwritten_transaction(ctx) is True
    finally:
        await limited.engine.dispose()
