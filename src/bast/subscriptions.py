"""Declared GraphQL subscriptions: which model changes and which domain events a client may subscribe to.

A model opts in with `Meta.subscriptions` (`created`, `updated`, `deleted`); a domain event is declared with
`subscription`, in code that runs at import:

    subscription("order.approved", model=Order)             # field orderApproved: Order
    subscription("alerts.raised", policy="alerts.read")     # field alertsRaised: JSON

This module only holds the declarations (it imports no GraphQL library, so the model layer can use it); the
schema is built from them elsewhere.
"""

import logging
import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal


from bast import _json
from bast._naming import camel
from bast.errors import ConfigurationError
from bast.events import register_builtin


if TYPE_CHECKING:
    from bast._context import Context
    from bast.models.base import Model

MODEL_EVENTS: Final = ("created", "updated", "deleted")
"""The events a model's `Meta.subscriptions` may name, in the order `True` expands to."""

PUBLISH_EVENT: Final = "bast.graphql.publish"
"""The internal event a commit's subscription messages travel as, together, until the commit."""

BATCH: Final = "graphql.batch"
"""The `kind` of the broker message carrying one commit's subscription messages (`messages`, in order)."""

CHANGES_PER_COMMIT = 1_000
"""The most distinct (model, id, change) one commit publishes. Past it a save or delete of a subscribed model
publishes nothing: it is counted, and the commit logs one warning with the count."""

MESSAGES_PER_PUBLISH = 1_000
"""The most subscription messages one broker message carries: a commit with more (declared events are not capped)
is published in pieces, in order."""

logger = logging.getLogger("bast.subscriptions")

_EVENT_NAME: Final = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}\Z")
_FIELD_NAME: Final = re.compile(r"^[_A-Za-z][_0-9A-Za-z]*\Z")


@dataclass(frozen=True)
class Declared:
    """One declared domain-event subscription."""

    event: str
    field: str
    model: "type[Model] | None"
    policy: str | None


_declared: dict[str, Declared] = {}


def subscription(
    event: str, *, model: "type[Model] | None" = None, policy: str | None = None, field: str | None = None
) -> None:
    """Declare the domain event `event` as a GraphQL subscription field named `field` (default: the event name
    in camelCase, `.` `:` `-` read as `_`). Needs `model` (the payload is a saved record of it; subscribing is
    checked with its `list` policy) or `policy` (the payload is JSON, checked with no record); with both,
    `policy` is the subscribe check. Declaring it again the same way does nothing; differently,
    ConfigurationError."""
    if not isinstance(event, str) or not _EVENT_NAME.match(event):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(
            f"Invalid event name {event!r}: lowercase letters, digits and _ . : - , starting with a letter, "
            "at most 64 characters"
        )
    if model is None and policy is None:
        raise ConfigurationError(f"Subscription {event!r} needs model= (a record) or policy= (JSON), or both")
    name = field if field is not None else camel(re.sub(r"[.:-]", "_", event))
    if not isinstance(name, str) or not _FIELD_NAME.match(name):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(
            f"Invalid field name {name!r} for subscription {event!r}: letters, digits and _ , not starting with a digit"
        )
    entry = Declared(event, name, model, policy)
    existing = _declared.get(event)
    if existing is not None and existing != entry:
        raise ConfigurationError(f"Subscription {event!r} is already declared differently")
    _declared[event] = entry


def declared() -> dict[str, Declared]:
    """Every declared subscription, by event name (a copy)."""
    return dict(_declared)


def declared_for(event: str) -> Declared | None:
    """The subscription declared for `event`; None when there is none."""
    return _declared.get(event)


@contextmanager
def _registry_snapshot() -> Generator[None]:
    """Restore the declared subscriptions on exit (test isolation, as `bast.realtime.channels`)."""
    saved = dict(_declared)
    try:
        yield
    finally:
        _declared.clear()
        _declared.update(saved)


def _organization(record: "Model", ctx: "Context") -> int | None:
    """The organization a record's message goes to: its own for a tenant model, else the context's."""
    own: Any = getattr(record, "organization_id", None) if type(record).__bast__.tenant else None
    return own if isinstance(own, int) else ctx.organization_id


def _batch(ctx: "Context") -> dict[str, Any]:
    """`ctx`'s batch for this commit: the first call queues it as the commit's one `PUBLISH_EVENT` (sent after
    the commit, where it was queued among the context's events)."""
    batch = ctx.publish_batch
    if batch is None:
        batch = ctx.publish_batch = {"kind": BATCH, "messages": [], "dropped": 0}
        ctx.pending_events.append((PUBLISH_EVENT, batch))
    return batch


def queue(ctx: "Context", message: dict[str, Any]) -> None:
    """Add a subscription message to `ctx`'s commit: it travels with the commit's others, in order."""
    _batch(ctx)["messages"].append(message)


def committed(ctx: "Context") -> None:
    """`ctx` committed and dispatched its events (a job's chunk): its next changes start a new batch and count."""
    ctx.published_changes.clear()
    ctx.publish_batch = None


def record_change(
    obj: "Model", event: Literal["created", "updated", "deleted"], *, record_id: int | None = None
) -> None:
    """Called by `save` and `delete` once their flush succeeded: when `obj`'s model opted into `event` and the app
    has `realtime`, add a message naming the record, in the record's organization (a tenant model's) or the
    context's, to the commit's batch (`queue`). One message per (model, id, event) per commit: a record saved five
    times in one action is one `updated`. Past `CHANGES_PER_COMMIT` of them, nothing more is added: the change is
    only counted. `record_id` is the id read before a delete's flush."""
    info = type(obj).__bast__
    if event not in info.subscriptions:  # the common case: a model nobody subscribes to costs one lookup
        return
    from bast._context import current_context
    from bast.hooks import get_hooks

    realtime = get_hooks().realtime
    if realtime is None or realtime.graphql_schema is None:  # no realtime, or the GraphQL door turned off
        return
    ctx = current_context()
    identity = record_id if record_id is not None else obj.id
    seen = (info.plural, identity, event)
    if seen in ctx.published_changes:
        return
    if len(ctx.published_changes) >= CHANGES_PER_COMMIT:  # bounded: a bulk write holds at most this many
        _batch(ctx)["dropped"] += 1  # per save or delete: counting distinct changes would need them all held
        return
    ctx.published_changes.add(seen)
    organization = _organization(obj, ctx)
    queue(
        ctx,
        {
            "kind": "graphql",
            "organization": organization,
            "key": f"model/{info.plural}/{event}",
            "model": info.plural,
            "id": identity,  # inside Bast only: a client is told the public id, with one
            **({} if info.public_id is None else {"named": str(getattr(obj, info.public_id))}),
        },
    )


def publication(ctx: "Context", name: str, payload: Any) -> dict[str, Any] | None:
    """Called by `Context.emit` before it queues anything: the broker message (sent after the commit) for `name`
    when it is a declared subscription and the app has `realtime`, else None. A payload that is not what the
    declaration says (a saved record of exactly its model, or JSON) is a ConfigurationError, with or without
    `realtime`, so the mistake shows wherever the code runs and the emit queues nothing."""
    entry = _declared.get(name)
    if entry is None:
        return None
    message: dict[str, Any]
    if entry.model is not None:
        info = entry.model.__bast__
        identity = getattr(payload, "id", None)
        if type(payload) is not entry.model or not isinstance(identity, int):
            raise ConfigurationError(
                f"Event {name!r} is a subscription of {entry.model.__name__}: emit a saved {entry.model.__name__} with it"
            )
        organization = _organization(payload, ctx)
        message = {
            "kind": "graphql", "organization": organization, "key": f"event/{name}", "model": info.plural, "id": identity,
        }
    else:
        from bast.serialization import dumps

        try:
            data = _json.loads(dumps(payload))
        except Exception:
            raise ConfigurationError(f"The payload of event {name!r}, a subscription, must be JSON") from None
        message = {"kind": "graphql", "organization": ctx.organization_id, "key": f"event/{name}", "data": data}
    from bast.hooks import get_hooks

    realtime = get_hooks().realtime
    return message if realtime is not None and realtime.graphql_schema is not None else None


async def _published(batch: dict[str, Any]) -> None:
    """After the commit: hand the commit's messages to the app's broker, as one broker message (or one per
    `MESSAGES_PER_PUBLISH`), and log the changes past the cap; nothing, without the `realtime` feature."""
    from bast.hooks import get_hooks

    runtime = get_hooks().realtime
    if runtime is None:
        return
    messages: list[dict[str, Any]] = batch["messages"]
    if batch["dropped"]:
        logger.warning(
            "%d more changes (saves and deletes) to models with GraphQL subscriptions were not published: one commit "
            "publishes at most %d. Commit large writes in smaller chunks.", batch["dropped"], CHANGES_PER_COMMIT,
        )
    for start in range(0, len(messages), MESSAGES_PER_PUBLISH):
        await runtime.broker.publish({"kind": BATCH, "messages": messages[start:start + MESSAGES_PER_PUBLISH]})


register_builtin(PUBLISH_EVENT, _published)
