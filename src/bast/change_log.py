"""The change log: one append-only entry for every change to a row of a model that opts in (`bast.ChangeLogged`), and
for every business event an app records (`record_event`), part of the `audit` feature (17tnw2bu95x).

An entry is written in the transaction of the change it records, so it commits or rolls back with it: a refused save,
a failed action and a soft-delete hook's rolled-back savepoint leave none. That is the opposite of the audit log
(`bast.audit.AuditEntry`), one entry per action call written in its own transaction after the call, which a denied
or failed call still leaves: the two are different tables for that reason.

Append-only twice: Bast refuses to change or delete a saved entry (`save`, `delete`, and a flush of one changed or
deleted by hand) and to save one built by hand, and two triggers refuse a raw UPDATE and DELETE on every database
(`APPEND_ONLY`; on SQLite, an INSERT OR REPLACE of a saved entry too). TRUNCATE, and
dropping the table or a trigger, skip them: append-only stops the app and its database role, not a database
administrator, so the runtime role gets INSERT and SELECT only and must not own the table.
"""

import json
import math
import re
from collections.abc import Mapping, Set
from copy import deepcopy
from datetime import date, time
from decimal import Decimal
from enum import Enum
from typing import Any, ClassVar, Final, Literal, Self, cast
from uuid import UUID

from sqlalchemy import ColumnElement, false, or_

from bast._context import USER_AGENT_LENGTH as _USER_AGENT_LENGTH
from bast._context import Context, current_context
from bast._missing_organization import refuse
from bast._redaction import REDACTED, hidden_names_of_class, is_sensitive_name, redact_personal, stored_address, stored_user_agent
from bast.audit import _clean  # pyright: ignore[reportPrivateUsage]  # the audit log's JSON cleaning, shared
from bast.errors import ConfigurationError, InvalidInput, PolicyDenied
from bast.hooks import get_hooks
from bast.models.base import Model
from bast.models.changes import (
    AppendOnly,
    Change,
    in_organization_or_none,
    is_saved,
    log_entry,
    permit_insert,
    set_writer,
)
from bast.models.fields import field
from bast.models.query import Page, Q, Query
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

MAX_VALUE_LENGTH: Final = 10_000
"""The longest value an entry keeps, in characters of its JSON: a longer one is recorded as its length only
(`"[12,345 characters]"`), since an entry can never be shrunk."""

AUTOMATIC_ACTIONS: Final = frozenset({"created", "updated", "deleted", "soft_deleted", "restored"})
"""The actions Bast records for a change to a `ChangeLogged` row; `record_event` refuses them."""
EVENT_ACTION: Final = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,63}")
"""A `record_event` action: 1 to 64 characters of ASCII letters, digits and `_.:-`, starting with a letter."""


class _Unset(Enum):
    UNSET = "UNSET"


UNSET: Final = _Unset.UNSET
"""`record_event`'s `organization` when not given: the context's."""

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
            # SQLite: a REPLACE deletes the old row without firing a DELETE trigger, so an insert of a saved id is
            # refused too (`_no_replace`, created and dropped with this one).
            "sqlite": [
                f"CREATE TRIGGER {TABLE}_no_update BEFORE UPDATE ON {TABLE} "
                f"BEGIN SELECT RAISE(ABORT, '{_REFUSED}'); END",
                f"CREATE TRIGGER {TABLE}_no_replace BEFORE INSERT ON {TABLE} "
                f"WHEN EXISTS (SELECT 1 FROM {TABLE} WHERE id = NEW.id) "
                f"BEGIN SELECT RAISE(ABORT, '{_REFUSED}'); END",
            ],
            "mysql": f"CREATE TRIGGER {TABLE}_no_update BEFORE UPDATE ON {TABLE} FOR EACH ROW "
            f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_REFUSED}'",
            "mariadb": f"CREATE TRIGGER {TABLE}_no_update BEFORE UPDATE ON {TABLE} FOR EACH ROW "
            f"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_REFUSED}'",
            "mssql": f"CREATE TRIGGER {TABLE}_no_update ON {TABLE} INSTEAD OF UPDATE AS "
            f"THROW 50000, '{_REFUSED}', 1;",
        },
        drop={
            "postgresql": [f"DROP TRIGGER IF EXISTS {TABLE}_no_update ON {TABLE}", _PG_DROP_FUNCTION],
            "sqlite": [f"DROP TRIGGER {TABLE}_no_replace", f"DROP TRIGGER {TABLE}_no_update"],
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
MariaDB take one event per trigger; on SQLite the first also refuses an `INSERT OR REPLACE` of a saved entry."""


class ChangeEntry(AppendOnly):
    """One change log entry (the `audit` feature's table `bast_changes`). Never changed or deleted once saved
    (`AppendOnly`: `save()` of a saved entry, `delete()` and a flush of one changed by hand raise `ConfigurationError`).

    `created_at` is when the change was flushed. `target_type` is the changed row's table and `target_id` its primary
    key (none for a `record_event` with no target). `organization_id` is whose the entry is (None: nobody's, as a global
    row's), `acting_organization_id` where the change was made. Both, `actor_type` and `actor_id` are plain values, no
    foreign keys, so an entry never blocks deleting a user or an organization and is never blanked when one goes.
    `changes` is `{"before": {...}, "after": {...}}` with only the keys that changed, secrets masked after the diff."""

    _bast_written_by_bast: ClassVar[bool] = True  # record_event and the flush write entries; nothing else may

    action: str = field(max_length=ACTION_LENGTH)
    target_type: str = field(max_length=TARGET_TYPE_LENGTH)
    target_id: int | None
    organization_id: int | None
    acting_organization_id: int | None
    """The organization the actor acted in, a global row's entry included; None for a change made in none."""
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
        """Entries of the current context's organization; with no organization, no entries at all (a door's call is
        refused: `organization_required`)."""
        ctx = current_context()
        org = ctx.organization_id
        if org is None:
            refuse(ctx)
            return cls.query().where(id__in=[])
        return cls.query().where(organization_id=org)

    @classmethod
    def for_record(cls, record: Model) -> Query[Self]:
        """The entries of one row (`record`'s table and id), oldest first: the context's organization's and those of
        none, so another organization's events about a shared global row stay theirs. With no organization, only
        those of none (a door's call is refused: `organization_required`), so nothing of an organization's own
        record.

        An organization reads its own entries and those of changes made in it whole, but for another user's stamp on a
        shared row (the one before). Any other entry is a copy without the person: no `actor_id` (a system's name
        stays), `client_address`, `user_agent`, `acting_organization_id` or user stamps in `changes`
        (`_RecordEntries`). `ChangeEntry.where(...)` reads every organization's entries, whole."""
        query = cls.query().where(target_type=type(record).__bast__.table_name, target_id=getattr(record, "id")).order_by("id")  # noqa: B009
        ctx = current_context()
        org = ctx.organization_id
        if org is None:
            refuse(ctx)
            query = query.where(organization_id=None)
        else:
            query = in_organization_or_none(query, org)
        if "organizations" not in ctx.features:  # no other organization to hide anyone from
            return query
        return cast("Query[Self]", _RecordEntries.over(cast("Query[ChangeEntry]", query), type(record), org))


_PERSON: Final = ("actor_id", "client_address", "user_agent", "acting_organization_id")
"""The columns that tell who made a change, or where they acted."""
_HIDDEN: Final = frozenset({*_PERSON, "changes"})
"""The columns `for_record` may hide, all or in part: `changes` holds a global row's user stamps."""


class _RecordEntries(Query[ChangeEntry]):
    """`ChangeEntry.for_record`'s query, read by the organization `_reader` (None: none). An entry is whole when it is
    the reader's or its actor acted in the reader's organization; any other is handed out as a copy without the person
    (`_copy`), never the loaded record, which other queries of the context share.

    A filter on a column of `_HIDDEN` matches only entries whose value the reader is shown, so none can confirm a
    hidden one, in a `Q` too; ordering by one is refused. Every public method of `Query` that is not in `_ANSWERED`
    is refused, one added later included."""

    __slots__ = ("_reader", "_stamps")

    _reader: int | None
    _stamps: frozenset[str]

    @classmethod
    def over(cls, query: Query[ChangeEntry], model: type[Model], reader: int | None) -> "_RecordEntries":
        info = model.__bast__
        shared = () if info.tenant else info.stamps  # a tenant row's stamps are its own organization's people
        columns = (info.relations[name].column for name in shared)
        return cls._of(query, reader, frozenset(column for column in columns if column is not None))

    @classmethod
    def _of(cls, query: Query[ChangeEntry], reader: int | None, stamps: frozenset[str]) -> "_RecordEntries":
        new = cls(query._model)
        for state in Query.__slots__:
            setattr(new, state, getattr(query, state))
        new._reader, new._stamps = reader, stamps
        return new

    def _like(self, query: Query[ChangeEntry]) -> "_RecordEntries":
        return self._of(query, self._reader, self._stamps)

    def where(self, *groups: Q, **filters: Any) -> "_RecordEntries":
        return self._like(super().where(*groups, **filters))

    def _and(self, condition: ColumnElement[bool]) -> "_RecordEntries":
        return self._like(super()._and(condition))

    def _unbounded(self) -> "_RecordEntries":
        return self._like(super()._unbounded())

    def order_by(self, *fields: str) -> "_RecordEntries":
        for name in fields:
            if name.removeprefix("-") in _HIDDEN:
                raise _refusal(f"order_by({name!r})")
        return self._like(super().order_by(*fields))

    def limit(self, n: int) -> "_RecordEntries":
        return self._like(super().limit(n))

    def offset(self, n: int) -> "_RecordEntries":
        return self._like(super().offset(n))

    def _condition(self, key: str, value: Any) -> ColumnElement[bool]:
        condition = super()._condition(key, value)
        name = key.partition("__")[0]
        if name not in _HIDDEN:
            return condition
        columns = ChangeEntry.__table__.c
        org = self._reader
        shown = false() if org is None else or_(columns.organization_id == org, columns.acting_organization_id == org)
        return condition & (or_(shown, columns.actor_type == "system") if name == "actor_id" else shown)

    async def get(self) -> list[ChangeEntry]:
        return [self._shown(entry) for entry in await super().get()]

    async def paginate(self, first: int | None = None, after: str | None = None) -> Page[ChangeEntry]:
        return (await super().paginate(first, after)).map(self._shown)

    def _shown(self, entry: ChangeEntry) -> ChangeEntry:
        org = self._reader
        if org is None or org not in (entry.organization_id, entry.acting_organization_id):
            kept = {"actor_id": entry.actor_id if entry.actor_type == "system" else None}  # a system is no person
            return _copy(entry, self._stamps, {**dict.fromkeys(_PERSON), **kept})
        own = entry.actor_id if entry.actor_type == "user" else None
        others = {
            key
            for values in entry.changes.values()
            for key in self._stamps & values.keys()
            if values[key] is not None and str(values[key]) != own
        }
        return _copy(entry, others, {}, own) if others else entry


_ANSWERED: Final = frozenset(
    {"model", "where", "order_by", "limit", "offset", "get", "first", "first_or_fail", "count", "paginate", "page"}
)
"""What `_RecordEntries` answers: its own methods, and those of `Query` built on them (`first`, `first_or_fail`, `page`)
or giving no entry (`model`, `count`)."""


def _refusal(what: str) -> ConfigurationError:
    return ConfigurationError(
        f"{what} is refused on ChangeEntry.for_record(), which hides who made a change from other organizations: "
        "use ChangeEntry.where(...), which reads every organization's entries whole"
    )


def _refused(name: str) -> Any:
    def refused(self: _RecordEntries, *args: Any, **values: Any) -> Any:
        raise _refusal(f"{name}()")

    return refused


for _name in vars(Query):
    if not _name.startswith("_") and _name not in _ANSWERED:
        setattr(_RecordEntries, _name, _refused(_name))


def _copy(
    entry: ChangeEntry, stamps: Set[str], replaced: Mapping[str, Any], own: str | None = None
) -> ChangeEntry:
    """A copy of `entry`, in no session, with the columns of `replaced`, and without the `stamps` in `changes` but the
    actor's `own` id. Left out, not masked: a stamp is recorded only when it changes, so a mask would tell which
    entries were made by the same person."""
    values = {column.key: deepcopy(getattr(entry, column.key)) for column in ChangeEntry.__table__.c}
    values["changes"] = {
        side: {key: value for key, value in columns.items() if key not in stamps or (own is not None and str(value) == own)}
        for side, columns in values["changes"].items()
    }
    return ChangeEntry(**{**values, **replaced})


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


def _json_like(value: Any) -> bool:
    """Whether `value` is plain JSON, or a value kept as its text (a date, a time, a decimal, a UUID, an enum)."""
    if value is None or isinstance(value, str | int | float | Decimal | date | time | UUID | Enum):
        return True
    if isinstance(value, Mapping):
        return all(isinstance(key, str) and _json_like(item) for key, item in cast("Mapping[Any, Any]", value).items())
    if isinstance(value, list | tuple):
        return all(_json_like(item) for item in cast("list[Any]", value))
    return False


def _plain(values: Mapping[str, Any]) -> dict[str, Any]:
    """`values` as plain JSON, nothing masked yet: a NaN or an infinity becomes its name (`"nan"`, `"inf"`), which
    every database's JSON takes."""
    return {str(key): _finite(_clean(value, names=False)) for key, value in values.items()}


def _finite(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in cast("dict[str, Any]", value).items()}
    if isinstance(value, list):
        return [_finite(item) for item in cast("list[Any]", value)]
    return value


def _masked(values: dict[str, Any], hidden: frozenset[str]) -> dict[str, Any]:
    """`values` with hidden fields and secret-named keys masked, then the app's personal-data keys
    (`Hooks.audit_privacy`), then each value capped."""
    masked = {key: REDACTED if key in hidden else _mask_names(key, value) for key, value in values.items()}
    personal: dict[str, Any] = redact_personal(masked, get_hooks().audit_privacy)
    return {key: _capped(value) for key, value in personal.items()}


def _capped(value: Any) -> Any:
    """`value`, or its length when its JSON is longer than `MAX_VALUE_LENGTH`."""
    if isinstance(value, str):
        length = len(value)
    elif isinstance(value, dict | list):
        length = len(json.dumps(value, separators=(",", ":"), default=str))
    else:
        return value
    return cast("Any", value) if length <= MAX_VALUE_LENGTH else f"[{length:,} characters]"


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


async def record_event(
    action: str,
    target: Model | None = None,
    *,
    before: Mapping[str, Any] | None = None,
    after: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    organization: int | None | Literal[_Unset.UNSET] = UNSET,
) -> ChangeEntry:
    """Record a business event (an invitation sent, an export started) in the change log, in the current context's
    transaction: it commits or rolls back with the caller's work, and a read-only context refuses it.

    `action` is 1 to 64 characters of ASCII letters, digits and `_.:-`, starting with a letter, and not one of the
    automatic names (`AUTOMATIC_ACTIONS`): `InvalidInput`. `target` is a saved record, or None for an event about no
    row. `before` and `after` are diffed and masked as an automatic entry's (the target's hidden fields included), and
    `metadata` has its secret-named keys masked at any depth, then the app's personal-data keys (`audit_redaction`).

    The entry's organization is the context's. Passing another is `PolicyDenied`; passing None records none, except for
    a tenant target, which needs the context's organization and must belong to it (`PolicyDenied` otherwise)."""
    ctx = current_context()
    if ctx.read_only:
        raise ctx.refuse_write()
    if not isinstance(action, str) or EVENT_ACTION.fullmatch(action) is None:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InvalidInput(
            "A change log action is 1 to 64 letters, digits and _.:- characters, starting with a letter"
        )
    if action in AUTOMATIC_ACTIONS:
        raise InvalidInput(f"{action!r} is an automatic change log action: record_event takes another name")
    for name, values in (("before", before), ("after", after), ("metadata", metadata)):
        if values is not None and not _json_like(values):
            raise InvalidInput(
                f"record_event's {name} holds a value that is not JSON: use strings, numbers, booleans, None, "
                "lists and dicts (dates, decimals, UUIDs and enums are kept as text)"
            )
    model = None if target is None else type(target)
    if target is not None and not is_saved(target):
        raise InvalidInput(f"This {type(target).__name__} has not been saved: record_event needs a saved record")
    organization_id = _event_organization(ctx, target, organization)
    values = diff(model, before, after) if before is not None or after is not None else {}
    row = _row(
        ctx,
        action,
        "" if model is None else model.__bast__.table_name,
        None if target is None else getattr(target, "id"),  # noqa: B009  (declared on every saved model)
        organization_id,
        values,
        _masked(_plain(metadata or {}), frozenset()),
    )
    entry = ChangeEntry(**row)
    permit_insert(entry)
    await entry.save()
    log_entry(row)
    return entry


def _event_organization(ctx: Context, target: Model | None, organization: int | None | _Unset) -> int | None:
    """The organization a `record_event` entry carries (see `record_event`)."""
    current = ctx.organization_id
    if target is not None and type(target).__bast__.tenant:
        name = type(target).__name__
        if current is None:
            refuse(ctx)
            raise PolicyDenied(f"A {name} belongs to an organization, and this context has none")
        if getattr(target, "organization_id") != current:  # noqa: B009  (declared on every tenant model)
            raise PolicyDenied(f"This {name} belongs to another organization")
        if organization is not UNSET and organization != current:
            raise PolicyDenied(f"An event about a {name} is recorded in its organization, this context's")
        return current
    if organization is UNSET:
        return current
    if organization is not None and organization != current:
        raise PolicyDenied("A change log entry is recorded in the context's organization, or in none")
    return organization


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
    """An entry's columns, the actor, door and caller being `ctx`'s, the caller's address and User-Agent as the app's
    policy keeps them (`AUDIT_CLIENT_ADDRESS`, `AUDIT_USER_AGENT`)."""
    privacy = get_hooks().audit_privacy
    address = stored_address(ctx.client_address, privacy.client_address)
    agent = stored_user_agent(ctx.user_agent, privacy.user_agent)
    return {
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "organization_id": organization_id,
        "acting_organization_id": ctx.organization_id,
        "actor_type": ctx.actor.type,
        "actor_id": ctx.actor.id,
        "via": ctx.via,
        "changes": changes,
        "metadata": metadata,
        "client_address": None if address is None else address[:CLIENT_ADDRESS_LENGTH],
        "user_agent": None if agent is None else agent[:USER_AGENT_LENGTH],
    }


set_writer(ChangeEntry, _rows)
