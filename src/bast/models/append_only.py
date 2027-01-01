"""The database's half of an append-only model (`bast.AppendOnly`): the triggers that refuse a raw UPDATE and DELETE on
every database. The Python half, which refuses the change before any statement, is `bast.models.changes`.

`append_only_triggers(table)` are ordinary `Trigger` declarations: `bast.models.base` adds them to the model's own, so
`create_all` and `migration:create` make them as they make any `Meta.triggers`. Two, because SQLite, MySQL and MariaDB
take one event per trigger. On SQLite the first comes with a third, `..._no_replace`: an INSERT OR REPLACE deletes the
row it replaces without firing a DELETE trigger, so an insert of a saved id is refused too. (One that replaces a row
through another unique key is not seen.)

Each `create` first drops the trigger of that name, so it also puts back one that is missing on one server only.

TRUNCATE, dropping or disabling a trigger, and dropping the table go past them: they stop the app and its database
role, not whoever owns the table.

`append_only_lifted(connection, table)` is how a migration corrects saved rows: the triggers are gone inside its block
and back after it.
"""

import logging
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import Table
from sqlalchemy.engine import Connection, NestedTransaction

from bast._dialects import MYSQL_FAMILY
from bast.errors import ConfigurationError
from bast.models.ddl import database_of, table_schema_of, trigger_names
from bast.models.table_schema import MAX_NAME, Trigger, statements

if TYPE_CHECKING:
    from bast.models.base import Relation

logger: Final = logging.getLogger("bast.models")

CHANGE_LOG_TABLE: Final = "bast_changes"
"""The change log's table: its triggers keep the names they had before app models could be append-only."""


def is_append_only(model: type) -> bool:
    """Whether `model`'s saved rows are never changed or deleted (`bast.AppendOnly`)."""
    return bool(getattr(model, "_bast_append_only", False))


def refuse_row_operations(where: str, name: str, operations: tuple[str, ...], changing: tuple[str, ...]) -> None:
    """Refuse the first of `operations` (the `Meta` option `where` of the append-only model `name`) in `changing`:
    what it names could only fail, or never happen."""
    for operation in operations:
        if operation in changing:
            raise ConfigurationError(
                f"{where}: {name} is append-only, so a saved row is never {_PAST.get(operation, operation)}: "
                f"remove {operation!r}"
            )


_PAST: Final = {"update": "updated", "delete": "deleted"}


def refuse_reference_actions(name: str, relations: "Mapping[str, Relation]", stamps: frozenset[str]) -> None:
    """Refuse a belongs-to of the append-only model `name` whose `on_delete` changes or deletes its rows. Its triggers
    would not stop it everywhere: MySQL and MariaDB fire none for a foreign key's own action. A stamp
    (`bast.auth.CreatedBy`) is declared by Bast's mixin, not by the app: its key becomes `restrict`."""
    for relation in relations.values():
        if relation.on_delete not in ("set_null", "cascade"):
            continue
        if relation.name in stamps:
            relation.on_delete = "restrict"
            continue
        what = "change" if relation.on_delete == "set_null" else "delete"
        raise ConfigurationError(
            f"{name}.{relation.name}: on_delete={relation.on_delete!r} would {what} a saved row when its "
            f"{relation.target_name} is deleted, and {name} is append-only: use on_delete='restrict'"
        )


def _name(table: str, what: str) -> str:
    """The name of `table`'s object `what`. The `bast` in it keeps it apart from an app's own triggers. One over 63
    bytes (what PostgreSQL keeps) has the table cut and a digest of it added: the app cannot rename it."""
    if table == CHANGE_LOG_TABLE:
        return f"{table}_{what}"
    name = f"{table}_bast_{what}"
    if len(name.encode()) <= MAX_NAME:
        return name
    end = f"_{sha256(table.encode()).hexdigest()[:8]}_bast_{what}"
    return table.encode()[: MAX_NAME - len(end)].decode(errors="ignore") + end


def _ansi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _backticks(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _brackets(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def append_only_triggers(table: str) -> tuple[Trigger, Trigger]:
    """The two triggers that refuse an UPDATE and a DELETE of `table`'s rows, on every database."""
    return _trigger(table, "UPDATE"), _trigger(table, "DELETE")


def guards_of(table: Table) -> tuple[Trigger, ...]:
    """The append-only triggers a model gave `table`, or none when it is not append-only."""
    found = table_schema_of(table)
    if found is None:
        return ()
    names = {trigger.name for trigger in append_only_triggers(table.name)}
    return tuple(trigger for trigger in found[1].triggers if trigger.name in names)


def _trigger(table: str, event: str) -> Trigger:
    name = _name(table, f"no_{event.lower()}")
    refused = f"{table} is append-only".replace("'", "''")

    # PostgreSQL: one function serves both triggers. Each trigger creates it (`OR REPLACE`), and its drop takes it away
    # only when the other no longer uses it: an app can keep one of the two, and a downgrade and `drop_all` do not drop
    # them in the same order.
    function = _ansi(_name(table, "append_only"))
    pg_drop = f"DROP TRIGGER IF EXISTS {_ansi(name)} ON {_ansi(table)}"
    pg_drop_function = (
        f"DO $$ BEGIN DROP FUNCTION IF EXISTS {function}(); EXCEPTION WHEN dependent_objects_still_exist THEN NULL; END $$"
    )
    pg_create = [
        pg_drop,
        f"CREATE OR REPLACE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        f"RAISE EXCEPTION '{refused.replace('%', '%%')} (% refused)', TG_OP USING ERRCODE = 'restrict_violation'; END $$",
        f"CREATE TRIGGER {_ansi(name)} BEFORE {event} ON {_ansi(table)} FOR EACH ROW EXECUTE FUNCTION {function}()",
    ]

    sqlite_drop = [f"DROP TRIGGER IF EXISTS {_ansi(name)}"]
    sqlite_create = [
        f"CREATE TRIGGER {_ansi(name)} BEFORE {event} ON {_ansi(table)} BEGIN SELECT RAISE(ABORT, '{refused}'); END"
    ]
    if event == "UPDATE":
        replace = _ansi(_name(table, "no_replace"))
        sqlite_drop.append(f"DROP TRIGGER IF EXISTS {replace}")
        sqlite_create.append(
            f"CREATE TRIGGER {replace} BEFORE INSERT ON {_ansi(table)} "
            f"WHEN EXISTS (SELECT 1 FROM {_ansi(table)} WHERE id = NEW.id) BEGIN SELECT RAISE(ABORT, '{refused}'); END"
        )

    mysql_drop = f"DROP TRIGGER IF EXISTS {_backticks(name)}"
    mysql_create = [
        mysql_drop,
        f"CREATE TRIGGER {_backticks(name)} BEFORE {event} ON {_backticks(table)} FOR EACH ROW "
        f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{refused}'",
    ]

    mssql_drop = f"DROP TRIGGER IF EXISTS {_brackets(name)}"
    mssql_create = [
        mssql_drop,
        f"CREATE TRIGGER {_brackets(name)} ON {_brackets(table)} INSTEAD OF {event} AS THROW 50000, '{refused}', 1;",
    ]
    return Trigger(
        name,
        create={
            "postgresql": pg_create,
            "sqlite": [*sqlite_drop, *sqlite_create],
            "mysql": mysql_create,
            "mariadb": mysql_create,
            "mssql": mssql_create,
        },
        drop={
            "postgresql": [pg_drop, pg_drop_function],
            "sqlite": sqlite_drop,
            "mysql": mysql_drop,
            "mariadb": mysql_drop,
            "mssql": mssql_drop,
        },
    )


@contextmanager
def append_only_lifted(connection: Connection, table: str) -> Generator[None]:
    """Let `connection` change and delete saved rows of the append-only `table` inside the block, for a migration that
    must correct them:

        def upgrade() -> None:
            with append_only_lifted(op.get_bind(), "ledger_entries"):
                op.execute("UPDATE ledger_entries SET currency = 'NGN' WHERE currency = 'NIG'")

    It drops the table's triggers and puts them back when the block ends, so it needs the role that owns the table:
    the app's own role, with INSERT and SELECT only, is refused by the database. Use SQL in the block: a model's
    `save()` and `delete()` still refuse.

    On PostgreSQL, SQLite and SQL Server the block is a savepoint: an error in it undoes its changes and the drop, and
    no other connection sees the table unprotected. MySQL and MariaDB commit at every DDL statement, so there what the
    transaction wrote before the block is committed when it starts, and the block when it ends; an error in it undoes
    the block's own changes and puts the triggers back; and other connections can change rows while it is open. A
    process that dies in the block leaves the table without its triggers there: `panther migration:create` finds them
    missing, and `panther migration:run` puts them back.

    Do not commit in the block: that keeps its changes and the drop, and other connections can change rows until the
    block ends. It then puts the triggers back and raises `ConfigurationError`.

    A table with no such triggers is left as it is, with a warning in the log."""
    database = database_of(connection.dialect)
    triggers = append_only_triggers(table)
    if not trigger_names(connection, table) & {trigger.name for trigger in triggers}:
        logger.warning("%s has no append-only triggers this role can see: there is nothing to lift", table)
        yield
        return
    drops = [sql for trigger in triggers for sql in statements(table, trigger.drop, "drop")[database]]
    creates = [sql for trigger in triggers for sql in statements(table, trigger.create, "create")[database]]
    savepoint = None
    if database not in MYSQL_FAMILY:
        if database == "sqlite":  # outside a transaction, which its driver begins late, a savepoint's end commits
            driver: Any = connection.connection.driver_connection
            if not driver.in_transaction:
                connection.exec_driver_sql("BEGIN")
        savepoint = connection.begin_nested()
    try:
        _run(connection, drops)
        transaction = connection.get_transaction()
        yield
        if transaction is None or not transaction.is_active:
            raise ConfigurationError(
                f"append_only_lifted({table!r}): do not commit or roll back inside the block; its triggers are put back "
                "when it ends. To correct the rows in several transactions, open one block in each"
            )
        _run(connection, creates)
        if savepoint is not None:
            savepoint.commit()
    except BaseException:
        if savepoint is None or not _undone(savepoint):
            _put_back(connection, table, creates)
        raise


def _undone(savepoint: NestedTransaction) -> bool:
    """Whether rolling `savepoint` back undid the block, the drop of the triggers included: not once the block has
    ended the transaction the savepoint was in."""
    if not savepoint.is_active:
        return False
    try:
        savepoint.rollback()
    except Exception:
        return False
    return True


def _put_back(connection: Connection, table: str, creates: list[str]) -> None:
    """Create the triggers again, committed, after dropping the rows the block has not committed. On the driver's own
    connection: SQLAlchemy's may be in a `begin()` block the caller's commit has closed, which refuses every statement."""
    try:
        driver = connection.connection
        driver.rollback()
        cursor = driver.cursor()
        try:
            for statement in creates:
                cursor.execute(statement)
        finally:
            cursor.close()
        driver.commit()
    except Exception:
        logger.exception(
            "%s may be without its append-only triggers: 'panther migration:create' finds what is missing, and "
            "'panther migration:run' puts it back",
            table,
        )
        if not connection.closed:
            connection.invalidate()  # it may be dead: closing it would raise, in place of the block's own error


def _run(connection: Connection, sql: list[str]) -> None:
    for statement in sql:
        connection.exec_driver_sql(statement)

