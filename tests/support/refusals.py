"""Which rule of the database refused a write, read from the `InvalidInput` raised in its place."""

from bast.errors import InvalidInput


def assert_unique_refusal(error: InvalidInput, column: str) -> None:
    """A duplicate in `column`: the driver names the unique constraint or index (SQLite, its column). SQL Server names
    an index only, and gives a constraint's duplicate the constraint violation's SQLSTATE."""
    found = error.database
    assert found is not None and found.error == "IntegrityError", found
    if found.constraint is None:
        assert found.code == "23000", found
    else:
        assert found.constraint.endswith(column), found


def assert_check_refusal(error: InvalidInput, name: str) -> None:
    """The CHECK constraint `name`: PostgreSQL and SQLite name it, MySQL and MariaDB have a code of their own for a
    CHECK (3819, 4025), and SQL Server gives the constraint violation's SQLSTATE only."""
    found = error.database
    assert found is not None, error
    if found.constraint is not None:
        assert (found.error, found.constraint) == ("IntegrityError", name), found
    else:
        assert (found.error, found.code) in (
            ("OperationalError", "3819"),
            ("OperationalError", "4025"),
            ("IntegrityError", "23000"),
        ), found
