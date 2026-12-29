"""Assertions on what an app recorded: its audit log and the events it emitted.

    ada = await client.users.create(org="Acme")
    await client.as_user(ada).call("write_memo", {"text": "hi"}, via="rest")
    await assert_audited(action="write_memo", actor=ada, via="rest")

    with captured_events() as events:
        await client.as_user(ada).call("approve_order", {"order_id": 1})
    events.assert_emitted("order.approved", where=lambda p: p.id == 1)

A failed assertion is an `AssertionError` that shows what was found, so the failure explains itself.
Event payloads are shown by type only: a payload can hold what a message says (a reset token, say).
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final, Literal

from bast._context import Actor, context, system
from bast.audit import AuditEntry
from bast.errors import ConfigurationError
from bast.events import observe
from bast.hooks import get_hooks

if TYPE_CHECKING:
    from bast.auth.models import User
    from bast.organizations.models import Organization
    from bast.testing.acting import TestApiKey

__all__ = ["CapturedEvents", "assert_audited", "assert_not_audited", "captured_events"]

Outcome = Literal["succeeded", "denied", "failed", "unknown"]
_SHOWN: Final = 20
"""How many entries a failure message lists before saying how many more there are."""


# --- audit -------------------------------------------------------------------------------------------


def _actor_parts(actor: "Actor | User | TestApiKey") -> tuple[str, str | None]:
    """The `actor_type` and `actor_id` an audit entry holds for `actor`, as the doors write them: a user's
    id, an API key's row id, a system actor's name."""
    if isinstance(actor, Actor):
        return actor.type, actor.id
    from bast.testing.acting import TestApiKey

    if isinstance(actor, TestApiKey):
        return "api_key", str(_saved_id(actor.model))
    if type(actor).__name__ != "User":
        raise TypeError(f"actor must be an Actor, a User or a TestApiKey, not {type(actor).__name__}")
    return "user", str(_saved_id(actor))


def _saved_id(model: Any) -> int:
    value = getattr(model, "id", None)
    if not isinstance(value, int):
        raise ValueError(f"{type(model).__name__} is not saved: it has no id")
    return value


def _wanted(
    actor: "Actor | User | TestApiKey | None",
    outcome: Outcome | None,
    via: str | None,
    record_id: int | None,
    org: "Organization | int | None",
) -> dict[str, Any]:
    wanted: dict[str, Any] = {}
    if outcome is not None:
        wanted["outcome"] = outcome
    if actor is not None:
        wanted["actor_type"], wanted["actor_id"] = _actor_parts(actor)
    if via is not None:
        wanted["via"] = via
    if record_id is not None:
        wanted["record_id"] = record_id
    if org is not None:
        wanted["organization_id"] = org if isinstance(org, int) else _saved_id(org)
    return wanted


def _describe(entry: AuditEntry, wanted: dict[str, Any]) -> str:
    shown = (
        f"actor={entry.actor_type}:{entry.actor_id} via={entry.via} outcome={entry.outcome} "
        f"record_id={entry.record_id} organization_id={entry.organization_id}"
    )
    if entry.error:
        shown += f" error={entry.error}"
    differs = [f"{name} (wanted {wanted[name]!r})" for name in _mismatches(entry, wanted)]
    note = f"  <- differs in: {', '.join(differs)}" if differs else ""
    return f"#{entry.id} {shown}{note}"


def _listing(lines: list[str]) -> str:
    shown = [f"  {line}" for line in lines[:_SHOWN]]
    if len(lines) > _SHOWN:
        shown.append(f"  ... and {len(lines) - _SHOWN} more")
    return "\n".join(shown)


async def _entries(action: str) -> list[AuditEntry]:
    if "audit" not in get_hooks().features:
        raise ConfigurationError("This app has no audit log: add 'audit' to features in config/app.py")
    async with context(actor=system("assert"), org=None, label="testing.assert_audited"):
        return await AuditEntry.where(action=action).order_by("id").get()


def _mismatches(entry: AuditEntry, wanted: dict[str, Any]) -> list[str]:
    return [name for name, value in wanted.items() if getattr(entry, name) != value]


def _wanted_text(action: str, wanted: dict[str, Any]) -> str:
    return ", ".join([f"action={action!r}", *(f"{name}={value!r}" for name, value in wanted.items())])


async def assert_audited(
    *,
    action: str,
    outcome: Outcome = "succeeded",
    actor: "Actor | User | TestApiKey | None" = None,
    via: str | None = None,
    record_id: int | None = None,
    org: "Organization | int | None" = None,
    count: int | None = None,
) -> list[AuditEntry]:
    """The audit entries for `action` that match every filter given (`outcome` defaults to
    "succeeded"; `actor` is an `Actor`, a `User` or a `TestApiKey`), when there is at least one
    (exactly `count`, when `count` is given); AssertionError listing every entry for `action` and the
    fields that did not match otherwise."""
    wanted = _wanted(actor, outcome, via, record_id, org)
    entries = await _entries(action)
    found = [entry for entry in entries if not _mismatches(entry, wanted)]
    if (count is None and found) or (count is not None and len(found) == count):
        return found
    expected = f"exactly {count}" if count is not None else "at least one"
    lines = [_describe(entry, wanted) for entry in entries]
    listing = f"{len(entries)} entries for {action!r}:\n{_listing(lines)}" if entries else f"no entries for {action!r}"
    raise AssertionError(f"Expected {expected} audit entry ({_wanted_text(action, wanted)}), found {len(found)}; {listing}")


async def assert_not_audited(
    *,
    action: str,
    outcome: Outcome | None = None,
    actor: "Actor | User | TestApiKey | None" = None,
    via: str | None = None,
    record_id: int | None = None,
    org: "Organization | int | None" = None,
) -> None:
    """No audit entry for `action` matches the filters given (`outcome` too, but unlike
    `assert_audited` it is any outcome unless given); AssertionError listing the entries that do."""
    wanted = _wanted(actor, outcome, via, record_id, org)
    found = [entry for entry in await _entries(action) if not _mismatches(entry, wanted)]
    if found:
        lines = [_describe(entry, {}) for entry in found]
        raise AssertionError(
            f"Expected {_wanted_text(action, wanted)} not to be audited, but found {len(found)}:\n{_listing(lines)}"
        )


# --- events ------------------------------------------------------------------------------------------


class CapturedEvents:
    """The events dispatched inside a `captured_events()` block, in order, built-in events too."""

    def __init__(self) -> None:
        self._events: list[tuple[str, Any]] = []

    def _add(self, name: str, payload: Any) -> None:
        self._events.append((name, payload))

    @property
    def names(self) -> list[str]:
        """The name of each event, in the order they were dispatched."""
        return [name for name, _ in self._events]

    def payloads(self, name: str) -> list[Any]:
        """The payload of each event called `name`, in order."""
        return [payload for event, payload in self._events if event == name]

    def _seen(self) -> str:
        if not self._events:
            return "no events were emitted"
        lines = [f"{n}. {name} ({type(payload).__name__})" for n, (name, payload) in enumerate(self._events, 1)]
        return f"{len(self._events)} emitted:\n{_listing(lines)}"

    def assert_emitted(self, name: str, *, where: Callable[[Any], bool] | None = None, count: int | None = None) -> Any:
        """The payload of the last event `name` that `where` accepts (any, when not given), when there
        is one (exactly `count` of them, when `count` is given; None for `count=0`); AssertionError listing
        the events otherwise."""
        found = [payload for payload in self.payloads(name) if where is None or where(payload)]
        if (count is None and not found) or (count is not None and len(found) != count):
            expected = f"exactly {count}" if count is not None else "at least one"
            filtered = " accepted by `where`" if where is not None else ""
            raise AssertionError(
                f"Expected {expected} {name!r} event(s){filtered}, found {len(found)}; {self._seen()}"
            )
        return found[-1] if found else None

    def assert_not_emitted(self, name: str) -> None:
        """No event `name` was emitted; AssertionError otherwise."""
        if (n := len(self.payloads(name))) > 0:
            raise AssertionError(f"Expected no {name!r} event, but {n} emitted; {self._seen()}")


@contextmanager
def captured_events() -> Generator[CapturedEvents]:
    """Record every event dispatched in the block (after its transaction commits), whatever its name;
    handlers still run. Recording stops when the block ends, even by an exception."""
    captured = CapturedEvents()
    stop = observe(captured._add)  # pyright: ignore[reportPrivateUsage]
    try:
        yield captured
    finally:
        stop()
