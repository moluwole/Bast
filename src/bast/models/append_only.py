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
"""

from collections.abc import Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, Final

from bast.errors import ConfigurationError
from bast.models.table_schema import MAX_NAME, Trigger

if TYPE_CHECKING:
    from bast.models.base import Relation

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


def _trigger(table: str, event: str) -> Trigger:
    name = _name(table, f"no_{event.lower()}")
    refused = f"{table} is append-only".replace("'", "''")

    # PostgreSQL: one function serves both triggers. Each trigger creates it (`OR REPLACE`) and drops it with whatever
    # still uses it (`CASCADE`), its own drop being `IF EXISTS`, so the two work in either order: a migration's
    # downgrade and `drop_all` do not drop them in the same order.
    function = _ansi(_name(table, "append_only"))
    pg_drop = f"DROP TRIGGER IF EXISTS {_ansi(name)} ON {_ansi(table)}"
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
            "postgresql": [pg_drop, f"DROP FUNCTION IF EXISTS {function}() CASCADE"],
            "sqlite": sqlite_drop,
            "mysql": mysql_drop,
            "mariadb": mysql_drop,
            "mssql": mssql_drop,
        },
    )
