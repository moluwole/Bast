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
from typing import TYPE_CHECKING, Final

from bast._naming import camel
from bast.errors import ConfigurationError


if TYPE_CHECKING:
    from bast.models.base import Model

MODEL_EVENTS: Final = ("created", "updated", "deleted")
"""The events a model's `Meta.subscriptions` may name, in the order `True` expands to."""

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
