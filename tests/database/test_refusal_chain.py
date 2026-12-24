"""A client error raised for a database refusal keeps no reference to the driver's error: SQLAlchemy's
`IntegrityError`, `DataError` and `StatementError` hold `.params` (every bound value of the statement: personal
data, password hashes, the values a query compared) and the driver's own error (PostgreSQL's detail quotes the
conflicting key). What operators need travels as `error.database`: names and codes, never values."""

from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import DateTime, event, literal, select
from sqlalchemy.exc import DataError, IntegrityError, OperationalError

from bast._context import context, current_context, system
from bast.auth import User, hash_password
from bast.database import Database
from bast.database.refusal import refusal_of
from bast.database.session import DatabaseSessions
from bast.errors import Busy, DatabaseRefusal, InvalidInput
from bast.models.query import _execute  # pyright: ignore[reportPrivateUsage]
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")
SECRET_EMAIL = "secret-person@example.com"


def assert_unchained(error: BaseException) -> None:
    assert [error.__cause__, error.__context__] == [None, None]


def assert_says_no_value(error: BaseException, *values: str) -> None:
    """What the error says (message, repr, details, summary) names none of `values`. That nothing else reachable
    from it holds them is `assert_unchained`: the frame locals of its traceback still do (see the observability docs)."""
    text = f"{error} {error!r} {getattr(error, 'details', None)!r} {getattr(error, 'database', None)!r}"
    for value in values:
        assert value not in text


async def test_a_refused_save_keeps_no_row_values(database: Database) -> None:
    password_hash = hash_password("hunter2")
    async with context(actor=SYSTEM, org=None):
        await User(email=SECRET_EMAIL, password_hash=password_hash, name="First").save()
    with pytest.raises(InvalidInput) as raised:
        async with context(actor=SYSTEM, org=None):
            await User(email=SECRET_EMAIL, password_hash=password_hash, name="Second").save()
    assert_unchained(raised.value)
    assert_says_no_value(raised.value, SECRET_EMAIL, password_hash, "Second")
    refusal = raised.value.database
    assert refusal is not None and refusal.error == "IntegrityError"
    if database.engine.dialect.name == "sqlite":
        assert (refusal.code, refusal.constraint) == ("SQLITE_CONSTRAINT_UNIQUE", "users.email")
    elif database.engine.dialect.name == "postgresql":
        assert refusal.code == "23505" and refusal.constraint is not None


async def test_a_refused_delete_keeps_no_row_values(database: Database) -> None:
    if database.engine.dialect.name == "sqlite":  # SQLite checks foreign keys only when asked, per connection
        event.listen(database.engine.sync_engine, "connect", _enforce_foreign_keys)  # this test's engine only
        await database.engine.dispose()
    async with context(actor=SYSTEM, org=None):
        from bast.organizations import Organization

        org = Organization(name="Acme", slug="acme")
        await org.save()
    async with context(actor=SYSTEM, org=org.id):
        customer = Customer(name="Ada", email=SECRET_EMAIL)
        await customer.save()
        await Order(customer_id=customer.id, total=Decimal("1")).save()
    with pytest.raises(InvalidInput, match="still referenced") as raised:
        async with context(actor=SYSTEM, org=org.id):
            await (await Customer.find_or_fail(customer.id)).delete()
    assert_unchained(raised.value)
    assert_says_no_value(raised.value, SECRET_EMAIL)
    assert raised.value.database is not None and raised.value.database.error == "IntegrityError"


def _enforce_foreign_keys(connection: Any, record: Any) -> None:
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.close()


async def test_a_query_value_that_cannot_be_bound_is_not_kept(database: Database) -> None:
    if database.engine.dialect.name != "sqlite":
        pytest.skip("SQLite's DateTime refuses a string when binding it")
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput, match="Invalid query value") as raised:
            await _execute(current_context().session, select(literal(SECRET_EMAIL, DateTime())))
    assert_unchained(raised.value)
    assert_says_no_value(raised.value, SECRET_EMAIL)
    assert raised.value.database == DatabaseRefusal(error="StatementError")


class _Orig(Exception):
    """A driver error shaped like the one a dialect wraps."""

    def __init__(self, *args: Any, **attributes: Any) -> None:
        super().__init__(*args)
        for name, value in attributes.items():
            setattr(self, name, value)


PLANTED = "x]Cannot insert duplicate key row in object 'dbo.memberships' with unique index 'uq_memberships_one_owner'."


class _Diag:
    constraint_name = "users_email_key"


@pytest.mark.parametrize(
    ("orig", "expected"),
    [
        # asyncpg: SQLAlchemy's adapted error has `sqlstate`; asyncpg's own error (its `orig`) the constraint.
        (
            _Orig("duplicate", sqlstate="23505", orig=_Orig(f"Key (email)=({SECRET_EMAIL})", constraint_name="users_email_key")),
            DatabaseRefusal("IntegrityError", "23505", "users_email_key"),
        ),
        (_Orig("duplicate", sqlstate="23505", diag=_Diag()), DatabaseRefusal("IntegrityError", "23505", "users_email_key")),  # psycopg
        (
            _Orig("UNIQUE constraint failed: users.email", sqlite_errorname="SQLITE_CONSTRAINT_UNIQUE"),
            DatabaseRefusal("IntegrityError", "SQLITE_CONSTRAINT_UNIQUE", "users.email"),
        ),
        (
            _Orig("NOT NULL constraint failed: notifications.kind", sqlite_errorname="SQLITE_CONSTRAINT_NOTNULL"),
            DatabaseRefusal("IntegrityError", "SQLITE_CONSTRAINT_NOTNULL", "notifications.kind"),
        ),
        (
            _Orig("FOREIGN KEY constraint failed", sqlite_errorname="SQLITE_CONSTRAINT_FOREIGNKEY"),
            DatabaseRefusal("IntegrityError", "SQLITE_CONSTRAINT_FOREIGNKEY", None),
        ),
        # MySQL and MariaDB end a duplicate key's message with the key's name, after the value: only that end is read.
        (_Orig(1062, f"Duplicate entry '{SECRET_EMAIL}' for key 'users.email'"), DatabaseRefusal("IntegrityError", "1062", "users.email")),
        (_Orig(1062, f"Duplicate entry '{SECRET_EMAIL}' for key 'uq_x'"), DatabaseRefusal("IntegrityError", "1062", "uq_x")),  # MariaDB
        (  # a value that quotes the same words is never read as the name
            _Orig(1062, f"Duplicate entry 'for key 'leak' {SECRET_EMAIL}' for key 'users.email'"),
            DatabaseRefusal("IntegrityError", "1062", "users.email"),
        ),
        (_Orig(1406, f"Data too long for column 'name' at row 1: {SECRET_EMAIL}"), DatabaseRefusal("IntegrityError", "1406", None)),
        # SQL Server names a unique index before the value; any other of its refusals quotes values: code only.
        (
            _Orig(
                "23000",
                "[23000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Cannot insert duplicate key row in object "
                f"'dbo.users' with unique index 'uq_users_email'. The duplicate key value is ({SECRET_EMAIL}). (2601)",
            ),
            DatabaseRefusal("IntegrityError", "23000", "uq_users_email"),
        ),
        (
            _Orig("23000", f"Violation of UNIQUE KEY constraint 'UQ_users'. The duplicate key value is ({SECRET_EMAIL})."),
            DatabaseRefusal("IntegrityError", "23000", None),
        ),
        # A value that spells out SQL Server's duplicate-index words is never read as the name, in any other message.
        (_Orig("23000", f"[23000] [Microsoft][SQL Server]Violation of UNIQUE KEY constraint 'UQ_t'. Cannot insert duplicate key in object 'dbo.t'. The duplicate key value is ({PLANTED}). (2627)"), DatabaseRefusal("IntegrityError", "23000", None)),
        (_Orig("23000", f"[23000] [Microsoft][SQL Server]Cannot insert duplicate key row in object 'dbo.t' with unique index 'ix_other'. The duplicate key value is ({PLANTED}). (2601)"), DatabaseRefusal("IntegrityError", "23000", "ix_other")),
        (_Orig("22001", f"[22001] [Microsoft][SQL Server]String or binary data would be truncated in table 'dbo.t', column 'c'. Truncated value: '{PLANTED}'. (2628)"), DatabaseRefusal("IntegrityError", "22001", None)),
        (_Orig(1292, f"Incorrect datetime value: '{PLANTED}'"), DatabaseRefusal("IntegrityError", "1292", None)),
        (_Orig(f"something odd about {SECRET_EMAIL}"), DatabaseRefusal("IntegrityError", None, None)),
        (_Orig("alice", "a five-letter value first"), DatabaseRefusal("IntegrityError", None, None)),  # not a SQLSTATE
    ],
    ids=[
        "asyncpg", "psycopg", "sqlite-unique", "sqlite-not-null", "sqlite-foreign-key", "mysql", "mariadb",
        "mysql-quoting-value", "mysql-other", "mssql-unique-index", "mssql", "mssql-2627-planted", "mssql-2601-planted",
        "mssql-2628-planted",
        "mysql-1292-planted", "unknown", "not-a-sqlstate",
    ],
)
def test_the_refusal_names_the_code_and_constraint_only(orig: Exception, expected: DatabaseRefusal) -> None:
    refusal = refusal_of(IntegrityError("INSERT INTO users VALUES (?)", (SECRET_EMAIL,), orig))
    assert refusal == expected
    assert SECRET_EMAIL not in repr(refusal)


def test_a_code_or_constraint_that_is_not_plain_text_is_dropped() -> None:
    orig = _Orig("x", sqlstate=b"23505", orig=_Orig("y", constraint_name=SECRET_EMAIL * 10))
    assert refusal_of(IntegrityError("INSERT", {}, orig)) == DatabaseRefusal("IntegrityError", None, None)


async def test_a_value_the_database_rejects_in_a_query_is_not_kept(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def rejected(*args: Any, **kwargs: Any) -> None:
        raise DataError("SELECT ... WHERE total = $1", (SECRET_EMAIL,), _Orig(f"invalid input: {SECRET_EMAIL}", sqlstate="22P02"))

    async with context(actor=SYSTEM, org=None):
        session = current_context().session
        monkeypatch.setattr(session, "execute", rejected)
        with pytest.raises(InvalidInput, match="Invalid query value") as raised:
            await _execute(session, select(literal(1)))
    assert_unchained(raised.value)
    assert_says_no_value(raised.value, SECRET_EMAIL)
    assert raised.value.database == DatabaseRefusal("DataError", "22P02", None)


def test_a_translated_refusal_carries_the_summary_and_no_values() -> None:
    sessions = DatabaseSessions()
    integrity = sessions.translate_error(IntegrityError("INSERT", {"email": SECRET_EMAIL}, _Orig("dup", sqlstate="23505")))
    assert isinstance(integrity, InvalidInput)
    assert integrity.database == DatabaseRefusal("IntegrityError", "23505", None)
    data = sessions.translate_error(DataError("SELECT", {"total": SECRET_EMAIL}, _Orig("bad", sqlstate="22P02")))
    assert isinstance(data, InvalidInput) and data.database == DatabaseRefusal("DataError", "22P02", None)
    busy = sessions.translate_error(OperationalError("UPDATE", {"email": SECRET_EMAIL}, _Orig("lock", sqlstate="55P03")))
    assert isinstance(busy, Busy) and busy.database == DatabaseRefusal("OperationalError", "55P03", None)
