"""MySQL and MariaDB report a row that breaks a CHECK constraint as an `OperationalError` (3819, 4025), where every
other database raises an `IntegrityError`. Bast reads all of them as a refused row: `InvalidInput`, a client error,
never `internal_error` (ticket 17tnw2bu3a6). Any other `OperationalError` is not one."""

import pytest
from sqlalchemy.exc import DataError, IntegrityError, OperationalError

from bast.database.refusal import is_constraint_refusal, is_refused_value
from bast.database.session import DatabaseSessions
from bast.errors import InvalidInput


class DriverError(Exception):
    """A driver's error: MySQL's carry the error number first."""


def _operational(number: int) -> OperationalError:
    return OperationalError("INSERT ...", {}, DriverError(number, "message"))


@pytest.mark.parametrize("number", [3819, 4025])
def test_a_broken_check_on_mysql_or_mariadb_is_a_refused_row(number: int) -> None:
    error = _operational(number)
    assert is_constraint_refusal(error)
    translated = DatabaseSessions().translate_error(error)
    assert isinstance(translated, InvalidInput)
    assert translated.database is not None and translated.database.code == str(number)


@pytest.mark.parametrize("number", [1205, 2013, 1045])
def test_other_operational_errors_are_not(number: int) -> None:
    assert not is_constraint_refusal(_operational(number))
    assert not isinstance(DatabaseSessions().translate_error(_operational(number)), InvalidInput)


def test_integrity_and_data_errors_are_refusals() -> None:
    integrity = IntegrityError("INSERT ...", {}, DriverError("dup"))
    data = DataError("INSERT ...", {}, DriverError("too long"))
    assert is_constraint_refusal(integrity) and is_refused_value(integrity)
    assert not is_constraint_refusal(data) and is_refused_value(data)
