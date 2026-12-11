"""Declared GraphQL subscriptions: which model changes and which domain events a client may subscribe to.

A model opts in with `Meta.subscriptions` (`created`, `updated`, `deleted`); a domain event is declared with
`subscription`, in code that runs at import:

    subscription("order.approved", model=Order)             # field orderApproved: Order
    subscription("alerts.raised", policy="alerts.read")     # field alertsRaised: JSON

This module only holds the declarations (it imports no GraphQL library, so the model layer can use it); the
schema is built from them elsewhere.
"""

import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

import orjson

from bast._naming import camel
from bast.errors import ConfigurationError
from bast.events import register_builtin


if TYPE_CHECKING:
    from bast._context import Context
    from bast.models.base import Model

MODEL_EVENTS: Final = ("created", "updated", "deleted")
"""The events a model's `Meta.subscriptions` may name, in the order `True` expands to."""

PUBLISH_EVENT: Final = "bast.graphql.publish"
"""The internal event a subscription message travels as until its transaction commits."""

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


def record_change(
    obj: "Model", event: Literal["created", "updated", "deleted"], *, record_id: int | None = None
) -> None:
    """Called by `save` and `delete` once their flush succeeded: when `obj`'s model opted into `event` and the app
    has `realtime`, queue one broker message (sent after the commit) naming the record, in the record's
    organization (a tenant model's) or the context's. One message per (model, id, event) per context: a record
    saved five times in one action is one `updated`. `record_id` is the id read before a delete's flush."""
    info = type(obj).__bast__
    if event not in info.subscriptions:  # the common case: a model nobody subscribes to costs one lookup
        return
    from bast._context import current_context
    from bast.hooks import get_hooks

    if get_hooks().realtime is None:
        return
    ctx = current_context()
    identity = record_id if record_id is not None else obj.id
    seen = (info.plural, identity, event)
    if seen in ctx.published_changes:
        return
    ctx.published_changes.add(seen)
    organization = _organization(obj, ctx)
    ctx.emit(
        PUBLISH_EVENT,
        {
            "kind": "graphql",
            "organization": organization,
            "key": f"model/{info.plural}/{event}",
            "model": info.plural,
            "id": identity,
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
            data = orjson.loads(dumps(payload))
        except Exception:
            raise ConfigurationError(f"The payload of event {name!r}, a subscription, must be JSON") from None
        message = {"kind": "graphql", "organization": ctx.organization_id, "key": f"event/{name}", "data": data}
    from bast.hooks import get_hooks

    return message if get_hooks().realtime is not None else None


async def _published(payload: dict[str, Any]) -> None:
    """After the commit: hand the message to the app's broker (nothing, without the `realtime` feature)."""
    from bast.hooks import get_hooks

    runtime = get_hooks().realtime
    if runtime is not None:
        await runtime.broker.publish(payload)


register_builtin(PUBLISH_EVENT, _published)
