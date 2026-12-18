"""`users.email` is lower-case in the database itself (`ck_users_email_lower`, ticket 17tnw2bv189): Bast's doors
lower-case every address, and the check refuses a row written any other way (a direct save, SQL) that is not.
On the test database (SQLite file, or `TEST_DATABASE_URL`)."""

import pytest
from sqlalchemy.exc import IntegrityError

from bast._context import context, system
from bast.auth import User
from bast.database import Database


def _user(email: str) -> User:
    return User(email=email, password_hash="x", name="Ada")


async def test_a_mixed_case_email_is_refused_on_insert(database: Database) -> None:
    with pytest.raises(IntegrityError):
        async with context(actor=system("t"), org=None) as ctx:
            ctx.session.add(_user("Ada@Example.test"))


async def test_a_mixed_case_email_is_refused_on_update(database: Database) -> None:
    async with context(actor=system("t"), org=None) as ctx:
        ctx.session.add(_user("ada@example.test"))
    with pytest.raises(IntegrityError):
        async with context(actor=system("t"), org=None):
            user = await User.where(email="ada@example.test").first()
            assert user is not None
            user.email = "ADA@example.test"
    async with context(actor=system("t"), org=None):
        assert [u.email for u in await User.query().get()] == ["ada@example.test"]


async def test_lower_case_and_non_ascii_lower_case_emails_are_stored(database: Database) -> None:
    async with context(actor=system("t"), org=None) as ctx:
        ctx.session.add(_user("ada@example.test"))
        ctx.session.add(_user("émile@example.test"))
    async with context(actor=system("t"), org=None):
        assert sorted(u.email for u in await User.query().get()) == ["ada@example.test", "émile@example.test"]
