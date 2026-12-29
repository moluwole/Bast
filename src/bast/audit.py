"""The audit log: every mutating action leaves exactly one entry, whether it succeeded, was denied or failed.

`record()` writes in its own transaction and commits at once, so a denied or failed entry survives
the rollback of the action it describes. Inside a REST request that transaction is on the
request's session, after the action's transaction has ended; elsewhere it is a session of its own. It uses the internal Database session
directly (ruling R4): this is framework-internal, not public API. A failed audit write raises;
it is never swallowed.
"""

import enum
import math
import re
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal, Self
from uuid import UUID

from bast.errors import AUDITED_NAME_LENGTH
from bast._context import Actor, current_context
from bast._missing_organization import refuse
from bast._redaction import REDACTED as REDACTED  # the one marker, defined in `bast._redaction`
from bast._redaction import SENSITIVE_NAME, redact_personal, storable_text, stored_address
from bast.database.session import write_session
from bast.hooks import AuditRecord, get_hooks
from bast.models.base import Model
from bast.models.fields import field
from bast.models.query import Query

if TYPE_CHECKING:
    from bast.organizations.models import Organization  # only with the `organizations` feature

_ERROR_CLASS: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_OUTCOMES: Final = ("succeeded", "denied", "failed")
ERROR_LENGTH: Final = 200
"""The `error` column's length; a longer exception class name is cut to it."""
CREDENTIAL_LENGTH: Final = 200
"""The `credential` column's length; a longer name is cut to it (a token's name is at most this long)."""
CLIENT_ADDRESS_LENGTH: Final = 45
"""The `client_address` column's length: the longest IPv6 text form; a longer value (only a non-IP peer can be) is cut to it."""


class AuditEntry(Model):
    """One audit log entry (the `audit` feature's table, `bast_audit_entries`).

    With `organizations` on, `organization_id` is a nullable foreign key to the organization (auth
    flows such as register have none); without it, a plain column that is always null.
    """

    organization: "Organization | None" = field(requires="organizations")
    organization_id: int | None  # the FK column, declared so readers (and apps without organizations) keep it
    actor_type: str
    actor_id: str | None
    action: str = field(max_length=AUDITED_NAME_LENGTH)
    via: str
    record_id: int | None
    inputs: dict[str, Any]
    outcome: Literal["succeeded", "denied", "failed"]
    error: str | None = field(max_length=ERROR_LENGTH)
    credential: str | None = field(max_length=CREDENTIAL_LENGTH)
    """The credential a call came through when it is not the actor itself: a personal MCP token's name."""
    chunks: int | None
    """The chunks a job's `ctx.chunks` loop committed in the attempt; null for anything else."""
    client_address: str | None = field(max_length=CLIENT_ADDRESS_LENGTH)
    """The caller's address after the trusted proxies (`ctx.client_address`); null for a job or a call with no network caller."""

    class Meta:
        table = "bast_audit_entries"
        global_model = True
        requires = ("audit",)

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


def _number(value: int | float) -> int | float | str:
    """`value`, or its text when a database's JSON refuses it: a NaN or an infinity (`"nan"`, `"inf"`), and a whole
    number past the float range (its digits), which MySQL refuses. One too long for Python to write in decimal is
    written in hexadecimal."""
    try:
        if math.isfinite(value):
            return value
    except OverflowError:  # a whole number no float can hold
        pass
    try:
        return str(value)
    except ValueError:  # over `sys.get_int_max_str_digits()` digits
        return f"{value:#x}"


def _unused(name: str, taken: Mapping[str, Any], copies: dict[str, int]) -> str:
    """`name`, or `name (2)`, `name (3)`... when another key of the same mapping is stored under it, so that none is
    lost. `copies` is how many each name has so far: a caller can send thousands that become the same text."""
    unused = name
    while unused in taken:
        copies[name] = copies.get(name, 1) + 1
        unused = f"{name} ({copies[name]})"
    return unused


def _clean(value: Any, seen: frozenset[int] = frozenset(), *, names: bool = True) -> Any:
    """`value` as plain JSON that every database takes: sensitive keys redacted when `names`, everything else
    stringified or reduced to ids. Text is made storable (`storable_text`), keys too; a number JSON or a database has
    no form for (`_number`) is kept as text. A value refused here would cost the caller the action's answer and the log
    its entry."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return storable_text(value)
    if isinstance(value, int | float):
        return _number(value)
    if isinstance(value, Model):
        return getattr(value, "id", None) or storable_text(str(value))
    if isinstance(value, Decimal | UUID | enum.Enum):
        return storable_text(str(value.value if isinstance(value, enum.Enum) else value))
    if isinstance(value, datetime | date):
        return value.isoformat()
    if id(value) in seen:
        return "[circular]"
    seen = seen | {id(value)}
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        copies: dict[str, int] = {}
        for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
            name = _unused(storable_text(str(key)), out, copies)  # pyright: ignore[reportUnknownArgumentType]
            out[name] = REDACTED if names and SENSITIVE_NAME.search(name) else _clean(item, seen, names=names)
        return out
    if isinstance(value, list | tuple | set | frozenset):
        return [_clean(item, seen, names=names) for item in value]  # pyright: ignore[reportUnknownVariableType]
    return storable_text(str(value))


def redact(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """A JSON-safe copy of an action's inputs with sensitive values replaced by `"[redacted]"`."""
    return _clean(inputs)


async def _write(
    *,
    ctx_actor: Actor,
    organization_id: int | None,
    action: str,
    via: str,
    record_id: int | None,
    inputs: dict[str, Any],
    outcome: str,
    error: str | None,
    credential: str | None,
    chunks: int | None = None,
    client_address: str | None = None,
) -> None:
    """Validate and write one entry; `inputs` is already JSON-clean and redacted."""
    if error is not None and not _ERROR_CLASS.fullmatch(error):
        raise ValueError("Audit error must be an exception class name, not exception text")
    if outcome not in _OUTCOMES:
        raise ValueError(f"Audit outcome must be one of {', '.join(_OUTCOMES)}; got {outcome!r}")
    entry = AuditEntry(
        organization_id=organization_id,
        actor_type=ctx_actor.type,
        actor_id=ctx_actor.id,
        action=action,
        via=via,
        record_id=record_id,
        inputs=inputs,
        outcome=outcome,
        error=error if error is None else error[:ERROR_LENGTH],
        credential=credential if credential is None else credential[:CREDENTIAL_LENGTH],
        chunks=chunks,
        client_address=client_address if client_address is None else client_address[:CLIENT_ADDRESS_LENGTH],
    )
    async with write_session() as session:
        session.add(entry)
        await session.commit()


async def record(
    *,
    ctx_actor: Actor,
    organization_id: int | None,
    action: str,
    via: str,
    record_id: int | None,
    inputs: Mapping[str, Any],
    outcome: str,
    error: str | None = None,
    credential: str | None = None,
    chunks: int | None = None,
    client_address: str | None = None,
) -> None:
    """Write one audit entry in its own transaction and commit it immediately.

    `error` is the exception class name only (optionally dotted), never `str(exc)`: exception text
    can carry secrets, so anything else raises ValueError. Redaction of `inputs` is key-based;
    secrets inside free-text values are not redacted. `credential` is the name of the credential the
    call came through (never the credential itself); it is a column of its own, so key-based
    redaction does not touch it. `chunks` is the number of chunks a job's `ctx.chunks` loop committed in
    the attempt, None for anything else. `client_address` is the caller's address after the trusted proxies
    (None for a job); a value longer than the column is cut. The app's policy applies (`Hooks.audit_privacy`): its
    personal-data keys, then its address mode, as for every entry `bast.hooks.audit_record` builds.
    """
    privacy = get_hooks().audit_privacy
    await _write(
        ctx_actor=ctx_actor,
        organization_id=organization_id,
        action=action,
        via=via,
        record_id=record_id,
        inputs=redact_personal(redact(inputs), privacy),
        outcome=outcome,
        error=error,
        credential=credential,
        chunks=chunks,
        client_address=stored_address(client_address, privacy.client_address),
    )


class DatabaseAuditSink:
    """The audit hook (`bast.hooks.AuditSink`) of the `audit` feature: entries in `bast_audit_entries`.

    Every `AuditRecord` arrives already redacted (`audit_inputs`), so the sink only cleans to JSON.
    """

    async def record(self, entry: AuditRecord) -> None:
        await _write(
            ctx_actor=entry.actor,
            organization_id=entry.organization_id,
            action=entry.action,
            via=entry.via,
            record_id=entry.record_id,
            inputs=_clean(entry.inputs, names=False),
            outcome=entry.outcome,
            error=entry.error,
            credential=entry.credential,
            chunks=entry.chunks,
            client_address=entry.client_address,
        )
