"""Which limits apply to which action: the built-in auth limits and the precedence rule.

The limiter (see `bast.rate_limits.limiter`) reads one flat `{action name: limits}` table built at
startup, so a request costs a dict lookup, not a walk through overrides.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from bast._client import Network
from bast.actions import ActionSpec
from bast.errors import ConfigurationError
from bast.rate_limits.limits import Fail, RateLimit
from bast.rate_limits.store import Store

_REGISTER: Final = (RateLimit("10/hour", by="ip", fail="closed"),)

BUILT_IN: Final[Mapping[str, tuple[RateLimit, ...]]] = {
    "login": (
        RateLimit("20/minute", by="ip", fail="closed"),
        RateLimit("10/hour", by="input:email", burst=5, fail="closed"),
    ),
    "refresh": (RateLimit("30/minute", by="ip", fail="closed"),),
    "register": _REGISTER,
    "register_without_organizations": _REGISTER,
    "request_password_reset": (
        RateLimit("5/hour", by="ip", fail="closed"),
        RateLimit("3/hour", by="input:email", fail="closed"),
    ),
    "reset_password": (RateLimit("10/hour", by="ip", fail="closed"),),
}
"""Credential-guessing and mail-sending entry points are limited out of the box, and fail closed:
when the store is down an attacker must not get unlimited tries. Keyed by action name."""


def resolve_table(
    registered: Iterable[ActionSpec],
    served: Iterable[ActionSpec],
    default: tuple[RateLimit, ...],
    overrides: Mapping[str, tuple[RateLimit, ...]],
) -> dict[str, tuple[RateLimit, ...]]:
    """The limits per served action: the `overrides` entry, else the action's own `rate_limits`, else
    its `BUILT_IN` entry, else `default`. Actions that end up with `()` are left out.

    An override may name any registered action, served or not (`register` is registered even in an app
    that serves `register_without_organizations`), so one config file works across apps; a name no
    action has is a typo and is refused.
    """
    known = {spec.name for spec in registered}
    for name in overrides:
        if name not in known:
            raise ConfigurationError(f"config/rate_limits.py: no action named {name!r}")
    table: dict[str, tuple[RateLimit, ...]] = {}
    for spec in served:
        if spec.name in overrides:
            limits = overrides[spec.name]
        elif spec.rate_limits is not None:
            limits = spec.rate_limits
        else:
            limits = BUILT_IN.get(spec.name, default)
        if limits:
            table[spec.name] = limits
    return table


@dataclass(frozen=True)
class LimiterConfig:
    """What the limiter needs, resolved once at startup: the table, the store, the proxies whose
    `X-Forwarded-For` is trusted, the app-wide outage behaviour, and the key that digests input values."""

    table: Mapping[str, tuple[RateLimit, ...]]
    store: Store
    trusted: tuple[Network, ...]
    fail: Fail
    digest_key: bytes | None
