"""`users.email` is lower-case in the database itself (`ck_users_email_lower`, ticket 17tnw2bv189): Bast's doors
lower-case every address, and the check refuses a row written any other way (a direct save, SQL) that is not.
On the test database (SQLite file, or `TEST_DATABASE_URL`)."""

from typing import Any

import pytest

from bast._context import context, system
from bast.auth import User
from bast.database import Database
from bast.errors import InvalidInput


def _user(email: str) -> User:
    return User(email=email, password_hash="x", name="Ada")


def _refused_by_a_constraint(error: InvalidInput) -> None:
    """The database refused the row: an `IntegrityError`, or on MySQL and MariaDB, whose drivers raise a CHECK
    violation (3819, 4025) as an `OperationalError`, that."""
    found = error.database
    assert found is not None and "conflicts" in error.message
    assert (found.error, found.code) in (("OperationalError", "3819"), ("OperationalError", "4025")) or found.error == "IntegrityError"


async def test_a_mixed_case_email_is_refused_on_insert(database: Database) -> None:
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=system("t"), org=None) as ctx:
            ctx.session.add(_user("Ada@Example.test"))
    _refused_by_a_constraint(refused.value)


async def test_a_mixed_case_email_is_refused_on_update(database: Database) -> None:
    async with context(actor=system("t"), org=None) as ctx:
        ctx.session.add(_user("ada@example.test"))
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=system("t"), org=None):
            user = await User.where(email="ada@example.test").first()
            assert user is not None
            user.email = "ADA@example.test"
    _refused_by_a_constraint(refused.value)
    async with context(actor=system("t"), org=None):
        assert [u.email for u in await User.query().get()] == ["ada@example.test"]


async def test_lower_case_and_non_ascii_lower_case_emails_are_stored(database: Database) -> None:
    async with context(actor=system("t"), org=None) as ctx:
        ctx.session.add(_user("ada@example.test"))
        ctx.session.add(_user("émile@example.test"))
    async with context(actor=system("t"), org=None):
        assert sorted(u.email for u in await User.query().get()) == ["ada@example.test", "émile@example.test"]


async def test_a_direct_save_is_refused_as_invalid_input_naming_the_check(database: Database) -> None:
    """`save()` answers a database refusal with `InvalidInput`, whose refusal names the check (where the driver
    names it: PostgreSQL and SQLite do), never the row: PostgreSQL's own message would quote the row."""
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=system("t"), org=None):
            await _user("Ada@Example.test").save()
    found = refused.value.database
    mysql = database.engine.dialect.name in ("mysql", "mariadb")  # a CHECK violation: an OperationalError there
    assert found is not None and found.error == ("OperationalError" if mysql else "IntegrityError")
    if database.engine.dialect.name in ("postgresql", "sqlite"):
        assert found.constraint == "ck_users_email_lower"
    assert "Ada@Example.test" not in str(refused.value)


async def test_sqlite_lower_folds_ascii_letters_only(database: Database) -> None:
    """The documented limit: on SQLite a non-ASCII capital passes the check (its `lower()` leaves it)."""
    if database.engine.dialect.name != "sqlite":
        pytest.skip("SQLite's lower() only")
    async with context(actor=system("t"), org=None) as ctx:
        ctx.session.add(_user("Émile@example.test"))
    async with context(actor=system("t"), org=None):
        assert [u.email for u in await User.query().get()] == ["Émile@example.test"]


def test_the_named_constant_is_the_check_the_table_has() -> None:
    """`refused_address` matches a refusal by `EMAIL_LOWER_CHECK`: the name `User.Meta.checks` builds, kept in step."""
    from sqlalchemy import CheckConstraint

    from bast.auth.models import EMAIL_LOWER_CHECK

    table: Any = User.__table__
    names = {str(c.name) for c in table.constraints if isinstance(c, CheckConstraint)}
    assert EMAIL_LOWER_CHECK in names
