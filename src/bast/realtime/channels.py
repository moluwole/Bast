"""Channels: declared topics (`channel`), record channels (`"<plural>.<id>"`), and publishing to them.

A topic is an exact name declared with a policy, checked with no record when a connection subscribes:

    realtime.channel("alerts", policy="alerts.read")

A record channel exists for every model the app serves a CRUD `get` for: `orders.42` is order 42 (with a
public id, `orders.<its public id>`: the integer names nothing), and subscribing to it needs what `get_order`
needs (the record visible in the connection's organization through the list scopes, then the `get` policy for
it).

Publishing (`publish`, `publish_record`) happens inside a context (an action, a job, `bast.context`) and
queues an event, so nothing leaves unless its transaction commits. Every channel is per organization: a
publication reaches only connections in the organization it was published in.
"""

import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, Final


from bast import _json
from bast._context import current_context
from bast.errors import ConfigurationError
from bast.events import CREDENTIALS_CHANGED, register_builtin
from bast.serialization import dumps


MEMBER_REMOVED: Final = "member.removed"
"""Emitted (by `bast.organizations`' `remove_member`) when a member leaves an organization:
`{"organization_id", "user_id", "role"}`. Code that deletes a membership another way emits it too for an
immediate close; otherwise the periodic re-check closes the connection within `REALTIME_RECHECK_INTERVAL`."""

MEMBER_SUSPENDED: Final = "member.suspended"
"""Emitted (by `bast.organizations`' `suspend_member`) when a member is suspended: `{"organization_id",
"user_id", "role"}`. Handled as `MEMBER_REMOVED` is: the member's connections in that organization are re-checked
at once, and close (4442). Code that suspends a member another way, or an app whose membership check
(`Bast(membership_check=...)`) starts refusing someone, emits it too for an immediate close; otherwise the
periodic re-check closes the connection within `REALTIME_RECHECK_INTERVAL`."""

ORGANIZATION_DELETED: Final = "organization.deleted"
"""Emitted (by `Organization._bast_soft_deleted`) when an organization is soft-deleted: `{"organization_id"}`. Every
process re-checks every connection acting in that organization at once (one broker message for the organization),
which closes them (4442): members' and API keys' alike."""

PUBLISH_EVENT: Final = "bast.realtime.publish"
"""The internal event a publication travels as until its transaction commits."""

DEFAULT_EVENT: Final = "published"
"""A topic publication's `event` when none is given."""

RECORD_CHANNEL: Final = re.compile(
    r"^([a-z][a-z0-9_]*)\.([1-9][0-9]{0,17}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z"
)
"""A record channel: `<model plural>.<id>`, the id written as `str(id)` (no leading zero; a UUID public id in its
lowercase canonical form), so one record has one channel name. A topic may not look like one."""

_TOPIC_NAME: Final = re.compile(r"^[a-z][a-z0-9_.:-]{0,199}\Z")
_EVENT_NAME: Final = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}\Z")

_topics: dict[str, str] = {}
"""Every declared topic's policy, by name."""


def channel(name: str, *, policy: str) -> None:
    """Declare the topic `name`: a connection may subscribe to it when policy `policy` allows its actor (with
    no record). Declaring it again with the same policy does nothing; with another, ConfigurationError."""
    if not isinstance(name, str) or not _TOPIC_NAME.match(name):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(
            f"Invalid channel name {name!r}: lowercase letters, digits and _ . : - , starting with a letter, "
            "at most 200 characters"
        )
    if RECORD_CHANNEL.match(name):
        raise ConfigurationError(
            f"{name!r} is a record channel (<plural>.<id>), which every served model has already: declare a "
            "topic with another name"
        )
    declared = _topics.get(name)
    if declared is not None and declared != policy:
        raise ConfigurationError(f"Channel {name!r} is already declared, with policy {declared!r}")
    _topics[name] = policy


@contextmanager
def _registry_snapshot() -> Generator[None]:
    """Restore the declared topics on exit (test isolation, as `bast.policies._registry_snapshot`)."""
    saved = dict(_topics)
    try:
        yield
    finally:
        _topics.clear()
        _topics.update(saved)


def topic_policy(name: str) -> str | None:
    """The policy of the declared topic `name`; None when there is none."""
    return _topics.get(name)


def topic_policies() -> set[str]:
    """Every declared topic's policy."""
    return set(_topics.values())


def publish(
    channel: str, data: Any, *, event: str = DEFAULT_EVENT, organization_id: int | None = None
) -> None:
    """Send `data` (JSON) to the subscribers of the declared topic `channel` once the current transaction
    commits, as `event`. It reaches connections in the context's organization, or `organization_id` (for
    system code acting in none). Needs a context (MissingContextError); without the `realtime` feature it is
    sent nowhere."""
    ctx = current_context()
    if channel not in _topics:
        raise ConfigurationError(
            f"Channel {channel!r} is not declared: declare it with realtime.channel({channel!r}, policy=...), "
            "or publish a record with realtime.publish_record"
        )
    _check_event(event)
    try:  # taken now, as JSON: a change to `data` after this call is not sent
        data = _json.loads(dumps(data))
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"Data published to {channel!r} must be JSON: {exc}") from None
    organization = organization_id if organization_id is not None else ctx.organization_id
    ctx.emit(
        PUBLISH_EVENT,
        {"kind": "topic", "organization": organization, "channel": channel, "event": event, "data": data},
    )


def publish_record(record: object, *, event: str = "updated", organization_id: int | None = None) -> None:
    """Tell the subscribers of `record`'s channel (`"<plural>.<id>"`, with a public id `"<plural>.<public id>"`)
    about it once the current transaction commits, as `event`. The record itself is not sent through the
    broker: each receiver reads it again, as themselves, and gets it only when their `get` policy and list
    scopes allow. `event="deleted"` sends only `{"id": ...}` (the public id, with one), to whoever is subscribed. The organization is the record's (a tenant model's), else the
    context's, or `organization_id`."""
    ctx = current_context()
    info: Any = getattr(type(record), "__bast__", None)
    record_id = getattr(record, "id", None)
    if info is None or not isinstance(record_id, int):
        raise ConfigurationError("publish_record needs a saved record of a model (one with an id)")
    _check_event(event)
    organization = organization_id
    if organization is None:
        own = getattr(record, "organization_id", None) if info.tenant else None
        organization = own if isinstance(own, int) else ctx.organization_id
    public = getattr(info, "public_id", None)
    named = record_id if public is None else str(getattr(record, public))  # what a client names it by
    ctx.emit(
        PUBLISH_EVENT,
        {
            "kind": "record",
            "organization": organization,
            "channel": f"{info.plural}.{named}",
            "event": event,
            "model": info.plural,
            "id": record_id,  # read again by it, inside Bast: never sent to a client
            "named": named,
        },
    )


def _check_event(event: str) -> None:
    if not isinstance(event, str) or not _EVENT_NAME.match(event):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(
            f"Invalid event name {event!r}: lowercase letters, digits and _ . : - , starting with a letter, "
            "at most 64 characters"
        )


async def _published(payload: dict[str, Any]) -> None:
    """After the commit: hand the publication to the app's broker (nothing, without the `realtime` feature)."""
    from bast.hooks import get_hooks

    runtime = get_hooks().realtime
    if runtime is not None:
        await runtime.broker.publish(payload)


async def _credentials_changed(payload: dict[str, Any]) -> None:
    """After the commit: every process re-checks the actor's connections now."""
    await _publish_recheck(payload.get("actor_type"), payload.get("actor_id"), None)


async def _member_removed(payload: dict[str, Any]) -> None:
    """After the commit: every process re-checks the removed (or suspended) member's connections in that
    organization now."""
    user_id, organization = payload.get("user_id"), payload.get("organization_id")
    if user_id is not None and isinstance(organization, int):
        await _publish_recheck("user", str(user_id), organization)


async def _organization_deleted(payload: dict[str, Any]) -> None:
    """After the commit: every process re-checks every connection acting in the organization now (no actor)."""
    from bast.hooks import get_hooks

    organization = payload.get("organization_id")
    runtime = get_hooks().realtime
    if runtime is not None and isinstance(organization, int) and not isinstance(organization, bool):
        await runtime.broker.publish({"kind": "recheck", "organization": organization})


async def _publish_recheck(actor_type: object, actor_id: object, organization: int | None) -> None:
    from bast.hooks import get_hooks

    runtime = get_hooks().realtime
    if runtime is not None and isinstance(actor_type, str) and isinstance(actor_id, str):
        await runtime.broker.publish(
            {"kind": "recheck", "actor_type": actor_type, "actor_id": actor_id, "organization": organization}
        )


register_builtin(PUBLISH_EVENT, _published)
# First: a commit's re-checks reach the broker before its data, so every process starts them before it delivers
# what the same commit changed (and `Realtime` holds that data for a connection until its re-check ends).
register_builtin(CREDENTIALS_CHANGED, _credentials_changed, first=True)
register_builtin(MEMBER_REMOVED, _member_removed, first=True)
register_builtin(MEMBER_SUSPENDED, _member_removed, first=True)
register_builtin(ORGANIZATION_DELETED, _organization_deleted, first=True)
