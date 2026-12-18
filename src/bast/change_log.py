"""The change log: one append-only entry for every change to a row of a model that opts in (`bast.ChangeLogged`), and
for every business event an app records (`record_event`), part of the `audit` feature (17tnw2bu95x).

An entry is written in the transaction of the change it records, so it commits or rolls back with it: a refused save,
a failed action and a soft-delete hook's rolled-back savepoint leave none. That is the opposite of the audit log
(`bast.audit.AuditEntry`), one entry per action call written in its own transaction after the call, which a denied
or failed call still leaves: the two are different tables for that reason.

Append-only twice: Bast refuses to change or delete a saved entry (`save`, `delete`, and a flush of one changed or
deleted by hand), and two triggers refuse a raw UPDATE and DELETE on every database (`APPEND_ONLY`). TRUNCATE, and
dropping the table or a trigger, skip them: append-only stops the app and its database role, not a database
administrator, so the runtime role gets INSERT and SELECT only and must not own the table.
"""

from collections.abc import Mapping
from typing import Any, Final, Self, cast

from bast._context import USER_AGENT_LENGTH as _USER_AGENT_LENGTH
from bast._context import Context, current_context
from bast._redaction import REDACTED, hidden_names_of_class, is_sensitive_name
from bast.audit import _clean  # pyright: ignore[reportPrivateUsage]  # the audit log's JSON cleaning, shared
from bast.models.base import Model
from bast.models.changes import AppendOnly, Change, set_writer
from bast.models.fields import field
from bast.models.query import Query
from bast.models.table_schema import Index, Trigger

TABLE: Final = "bast_changes"
ACTION_LENGTH: Final = 64
"""The `action` column's length."""
TARGET_TYPE_LENGTH: Final = 100
"""The `target_type` column's length: the target's table name."""
CLIENT_ADDRESS_LENGTH: Final = 45
"""The `client_address` column's length, as the audit log's."""
USER_AGENT_LENGTH: Final = _USER_AGENT_LENGTH
"""The `user_agent` column's length; `ctx.user_agent` is cut to it where a door reads the header."""

AUTOMATIC_ACTIONS: Final = frozenset({"created", "updated", "deleted", "soft_deleted", "restored"})
"""The actions Bast records for a change to a `ChangeLogged` row; `record_event` refuses them."""

_REFUSED: Final = f"{TABLE} is append-only"

# PostgreSQL: one function serves both triggers. Each trigger creates it (`OR REPLACE`) and drops it with whatever
# still uses it (`CASCADE`), its own drop being `IF EXISTS`, so the two work in either order: a migration's downgrade
# and `drop_all` do not drop them in the same order, and a DROP TABLE on its own leaves the function behind.
_PG_FUNCTION: Final = (
    f"CREATE OR REPLACE FUNCTION {TABLE}_append_only() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
    f"RAISE EXCEPTION '{_REFUSED} (% refused)', TG_OP USING ERRCODE = 'restrict_violation'; END $$"
)
_PG_DROP_FUNCTION: Final = f"DROP FUNCTION IF EXISTS {TABLE}_append_only() CASCADE"

APPEND_ONLY: Final = (
    Trigger(
        f"{TABLE}_no_update",
        create={
            "postgresql": [
                _PG_FUNCTION,
                f"CREATE TRIGGER {TABLE}_no_update BEFORE UPDATE ON {TABLE} "
                f"FOR EACH ROW EXECUTE FUNCTION {TABLE}_append_only()",
            ],
            "sqlite": f"CREATE TRIGGER {TABLE}_no_update BEFORE UPDATE ON {TABLE} "
            f"BEGIN SELECT RAISE(ABORT, '{_REFUSED}'); END",
            "mysql": f"CREATE TRIGGER {TABLE}_no_update BEFORE UPDATE ON {TABLE} FOR EACH ROW "
            f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_REFUSED}'",
            "mariadb": f"CREATE TRIGGER {TABLE}_no_update BEFORE UPDATE ON {TABLE} FOR EACH ROW "
            f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_REFUSED}'",
            "mssql": f"CREATE TRIGGER {TABLE}_no_update ON {TABLE} INSTEAD OF UPDATE AS "
            f"THROW 50000, '{_REFUSED}', 1;",
        },
        drop={
            "postgresql": [f"DROP TRIGGER IF EXISTS {TABLE}_no_update ON {TABLE}", _PG_DROP_FUNCTION],
            "sqlite": f"DROP TRIGGER {TABLE}_no_update",
            "mysql": f"DROP TRIGGER {TABLE}_no_update",
            "mariadb": f"DROP TRIGGER {TABLE}_no_update",
            "mssql": f"DROP TRIGGER {TABLE}_no_update",
        },
    ),
    Trigger(
        f"{TABLE}_no_delete",
        create={
            "postgresql": [
                _PG_FUNCTION,
                f"CREATE TRIGGER {TABLE}_no_delete BEFORE DELETE ON {TABLE} "
                f"FOR EACH ROW EXECUTE FUNCTION {TABLE}_append_only()",
            ],
            "sqlite": f"CREATE TRIGGER {TABLE}_no_delete BEFORE DELETE ON {TABLE} "
            f"BEGIN SELECT RAISE(ABORT, '{_REFUSED}'); END",
            "mysql": f"CREATE TRIGGER {TABLE}_no_delete BEFORE DELETE ON {TABLE} FOR EACH ROW "
            f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_REFUSED}'",
            "mariadb": f"CREATE TRIGGER {TABLE}_no_delete BEFORE DELETE ON {TABLE} FOR EACH ROW "
            f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_REFUSED}'",
            "mssql": f"CREATE TRIGGER {TABLE}_no_delete ON {TABLE} INSTEAD OF DELETE AS "
            f"THROW 50000, '{_REFUSED}', 1;",
        },
        drop={
            "postgresql": [f"DROP TRIGGER IF EXISTS {TABLE}_no_delete ON {TABLE}", _PG_DROP_FUNCTION],
            "sqlite": f"DROP TRIGGER {TABLE}_no_delete",
            "mysql": f"DROP TRIGGER {TABLE}_no_delete",
            "mariadb": f"DROP TRIGGER {TABLE}_no_delete",
            "mssql": f"DROP TRIGGER {TABLE}_no_delete",
        },
    ),
)
"""The triggers that refuse a raw UPDATE and DELETE of `bast_changes` on every database. Two, because SQLite, MySQL and
MariaDB take one event per trigger."""


class ChangeEntry(AppendOnly):
    """One change log entry (the `audit` feature's table `bast_changes`). Never changed or deleted once saved
    (`AppendOnly`: `save()` of a saved entry, `delete()` and a flush of one changed by hand raise `ConfigurationError`).

    `created_at` is when the change was flushed. `target_type` is the changed row's table and `target_id` its primary
    key (none for a `record_event` with no target). `organization_id`, `actor_type` and `actor_id` are plain values,
    no foreign keys, so an entry never blocks deleting a user or an organization and is never blanked when one goes.
    `changes` is `{"before": {...}, "after": {...}}` with only the keys that changed, secrets masked after the diff."""

    action: str = field(max_length=ACTION_LENGTH)
    target_type: str = field(max_length=TARGET_TYPE_LENGTH)
    target_id: int | None
    organization_id: int | None
    actor_type: str
    actor_id: str | None
    via: str
    changes: dict[str, Any]
    metadata: dict[str, Any]
    client_address: str | None = field(max_length=CLIENT_ADDRESS_LENGTH)
    user_agent: str | None = field(max_length=USER_AGENT_LENGTH)

    class Meta:
        table = TABLE
        global_model = True
        requires = ("audit",)
        indexes = [
            Index("target_type", "target_id", "id", name=f"{TABLE}_target_idx"),
            Index("organization_id", "id", name=f"{TABLE}_org_idx"),
        ]
        triggers = list(APPEND_ONLY)

    @classmethod
    def for_current_org(cls) -> Query[Self]:
        """Entries of the current context's organization; with no organization, no entries at all."""
        org = current_context().organization_id
        if org is None:
            return cls.query().where(id__in=[])
        return cls.query().where(organization_id=org)

    @classmethod
    def for_record(cls, record: Model) -> Query[Self]:
        """The entries of one row (`record`'s table and id), oldest first."""
        return cls.query().where(target_type=type(record).__bast__.table_name, target_id=getattr(record, "id")).order_by("id")  # noqa: B009


def diff(
    model: type[Model] | None, before: Mapping[str, Any] | None, after: Mapping[str, Any] | None
) -> dict[str, Any]:
    """`{"before": ..., "after": ...}` for a change from `before` to `after` (either may be None: a row created or
    deleted, kept whole), as plain JSON.

    With both, only the keys whose values differ are kept, compared once both are plain JSON (so `Decimal("1.50")`
    and itself are no change). Then, and only then, values are masked as `"[redacted]"`: a top-level key that is a
    hidden field of `model` (`field(hidden=True)`, whatever it is called), and a key at any depth whose name is a
    secret's (`bast._redaction.SENSITIVE_NAME`). A changed secret so still shows as changed, masked on both sides."""
    plain_before = None if before is None else _plain(before)
    plain_after = None if after is None else _plain(after)
    if plain_before is not None and plain_after is not None:
        keys = [key for key in {**plain_before, **plain_after} if plain_before.get(key) != plain_after.get(key)]
        plain_before = {key: plain_before.get(key) for key in keys}
        plain_after = {key: plain_after.get(key) for key in keys}
    hidden = hidden_names_of_class(model) if model is not None else frozenset[str]()
    changes: dict[str, Any] = {}
    if plain_before is not None:
        changes["before"] = _masked(plain_before, hidden)
    if plain_after is not None:
        changes["after"] = _masked(plain_after, hidden)
    return changes


def _plain(values: Mapping[str, Any]) -> dict[str, Any]:
    """`values` as plain JSON, nothing masked yet."""
    return {str(key): _clean(value, names=False) for key, value in values.items()}


def _masked(values: dict[str, Any], hidden: frozenset[str]) -> dict[str, Any]:
    return {key: REDACTED if key in hidden else _mask_names(key, value) for key, value in values.items()}


def _mask_names(key: str, value: Any) -> Any:
    """`value`, under `key`, with every secret-named key masked at any depth (the value is plain JSON already)."""
    if is_sensitive_name(key):
        return REDACTED
    if isinstance(value, dict):
        mapping = cast("dict[str, Any]", value)
        return {inner: _mask_names(inner, item) for inner, item in mapping.items()}
    if isinstance(value, list):
        return [_mask_names("", item) for item in cast("list[Any]", value)]
    return value


def _rows(ctx: Context, changes: list[Change]) -> list[dict[str, Any]]:
    """The entries of the changes one flush wrote in `ctx`: an update whose values are all the same once plain JSON
    (only `updated_at` changed, `Decimal("1.5")` set over `1.50`) records nothing."""
    rows: list[dict[str, Any]] = []
    for change in changes:
        values = diff(change.model, change.before, change.after)
        if change.action == "updated" and not values.get("after"):
            continue
        rows.append(_row(ctx, change.action, change.model.__bast__.table_name, change.target_id, change.organization_id, values, {}))
    return rows


def _row(
    ctx: Context,
    action: str,
    target_type: str,
    target_id: int | None,
    organization_id: int | None,
    changes: dict[str, Any],
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """An entry's columns, the actor, door and caller being `ctx`'s."""
    return {
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "organization_id": organization_id,
        "actor_type": ctx.actor.type,
        "actor_id": ctx.actor.id,
        "via": ctx.via,
        "changes": changes,
        "metadata": metadata,
        "client_address": ctx.client_address,
        "user_agent": ctx.user_agent,
    }


set_writer(ChangeEntry, _rows)
