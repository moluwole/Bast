"""Which limits apply to which action: the built-in auth limits and the precedence rule.

The limiter (see `bast.rate_limits.limiter`) reads one flat `{action name: limits}` table built at
startup, so a request costs a dict lookup, not a walk through overrides.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from types import UnionType
from typing import Any, Final, Union, get_args, get_origin

from pydantic import AliasChoices, BaseModel

from bast.actions import ActionSpec, is_bast_spec
from bast.errors import ConfigurationError
from bast.output_types import bare
from bast.rate_limits.limits import Fail, RateLimit
from bast.rate_limits.store import Store

_INPUT_PREFIX: Final = "input:"
_REGISTER: Final = (RateLimit("10/hour", by="ip", fail="closed"),)
_LOGIN: Final = (
    RateLimit("20/minute", by="ip", fail="closed"),
    RateLimit("10/hour", by="input:email", burst=5, fail="closed"),
)

BUILT_IN: Final[Mapping[str, tuple[RateLimit, ...]]] = {
    "login": _LOGIN,
    "sign_in": _LOGIN,  # the cookie sign-in (`bast.views`): the same limits, and the same counters (`SHARED_COUNTERS`)
    "change_password": (RateLimit("10/hour", by="caller", fail="closed"),),
    "accept_invitation": (
        RateLimit("20/minute", by="ip", fail="closed"),
        RateLimit("10/hour", by="input:token", fail="closed"),
    ),
    # No password is checked, so nothing is counted by token: that would only stop someone reloading the page.
    "lookup_invitation": (RateLimit("20/minute", by="ip", fail="closed"),),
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

SHARED_COUNTERS: Final[Mapping[str, str]] = {"sign_in": "login"}
"""Actions counted under another action's name, when that action is Bast's own (or an `override=True` of it) and
served (`shared_counters`): a guess through the sign-in form and one through Bast's login API spend one budget (when
their limits match, as the built-in ones do)."""


def shared_counters(served: Iterable[ActionSpec]) -> dict[str, str]:
    """The `SHARED_COUNTERS` entries that hold for an app serving `served`: those whose other action is served and
    is Bast's own. An app's own action that took the name counts on its own, and so does an action whose other one
    is not served. Decided at start-up: the limiter reads the result (`LimiterConfig.shared`) with one dict lookup."""
    bast_served = {spec.name for spec in served if is_bast_spec(spec)}
    return {name: other for name, other in SHARED_COUNTERS.items() if other in bast_served}


def resolve_table(
    registered: Iterable[ActionSpec],
    served: Iterable[ActionSpec],
    default: tuple[RateLimit, ...],
    overrides: Mapping[str, tuple[RateLimit, ...]],
    *,
    where: str = "config/rate_limits.py",
) -> dict[str, tuple[RateLimit, ...]]:
    """The limits per served action: the `overrides` entry, else the action's own `rate_limits`, else (for an
    action in `SHARED_COUNTERS`) the override or own limits of the action it shares counters with, else its
    `BUILT_IN` entry, else `default`. Actions that end up with `()` are left out.

    An override may name any registered action, served or not (`register` is registered even in an app
    that serves `register_without_organizations`), so one config file works across apps; a name no
    action has is a typo and is refused. So is an `input:<name>` part naming no input field of the action
    it applies to (the served action of that name, when there is one): it would never have a value, and the limit
    would silently never count. `where` names
    the config file (`config/rate_limits.py` in the app's config package) in those errors.
    """
    served = tuple(served)
    if any(limit.refuse == "pass" for limit in default):
        # The default reaches Bast's built-ins and actions that never read `ctx.rate_limited`: there a passed limit
        # would let every call through, silently.
        raise ConfigurationError(
            f"{where}: a 'pass' limit cannot be the default; put refuse='pass' on the action's own rate_limits, "
            "or in its entry in limits"
        )
    if any(limit.scope is not None for limit in default):
        # `default` gives each action it reaches its own counters; a scope there would make every one of them, Bast's
        # built-ins included, draw on one budget.
        raise ConfigurationError(
            f"{where}: a scoped limit cannot be the default; put scope= on the actions' own rate_limits, "
            "or in their entries in limits"
        )
    # One spec per name for the overrides and `SHARED_COUNTERS`: the served one, else the registered one (`registered`
    # lists the displaced built-ins first, so an app action that took a name wins over Bast's it set aside).
    specs = {**{spec.name: spec for spec in registered}, **{spec.name: spec for spec in served}}
    for name, limits in overrides.items():
        spec = specs.get(name)
        if spec is None:
            raise ConfigurationError(f"{where}: no action named {name!r}")
        _check_inputs(spec, limits, where)
        _check_pass(spec, limits, where)
    table: dict[str, tuple[RateLimit, ...]] = {}
    for spec in served:
        shares = specs.get(SHARED_COUNTERS.get(spec.name, ""))
        if shares is not None and not is_bast_spec(shares):
            shares = None  # the app's own action took that name: its limits and inputs are its own, not `sign_in`'s
        if spec.name in overrides:
            limits = overrides[spec.name]
        elif spec.rate_limits is not None:
            limits = spec.rate_limits
            _check_inputs(spec, limits, f"{spec.action_cls.__qualname__}.rate_limits")
            _check_pass(spec, limits, f"{spec.action_cls.__qualname__}.rate_limits")
        elif shares is not None and (shares.name in overrides or shares.rate_limits is not None):
            # `sign_in` follows whatever `login` resolves to: an app that tightens login's limits tightens the
            # sign-in form's too, and the two keep one counter (the counter key includes the rate).
            limits = overrides.get(shares.name, shares.rate_limits or ())
            _check_inputs(spec, limits, f"{where} ({shares.name}, which {spec.name} shares)")
            _check_pass(spec, limits, f"{where} ({shares.name}, which {spec.name} shares)")
        elif spec.name in BUILT_IN:
            limits = BUILT_IN[spec.name]
            _check_inputs(spec, limits, "built-in limits", took_name=not is_bast_spec(spec))
        else:
            limits = default
            _check_inputs(spec, limits, f"{where} (default)")
        if limits:
            table[spec.name] = limits
    _check_scopes(table)
    _check_shared_scopes(table, shared_counters(served))
    return table


def _check_scopes(table: Mapping[str, tuple[RateLimit, ...]]) -> None:
    """Refuse a scope whose limits differ in rate, burst or `by` (in order: it is part of the counter): they would
    count on separate counters, silently splitting the one budget the scope names."""
    first: dict[str, tuple[str, RateLimit]] = {}
    for name, limits in table.items():
        for limit in limits:
            if limit.scope is None:
                continue
            seen = first.setdefault(limit.scope, (name, limit))
            other_name, other = seen
            if _counter(other) != _counter(limit):
                raise ConfigurationError(
                    f"Rate limits in scope {limit.scope!r} differ: {other_name} counts {_described(other)}, "
                    f"{name} counts {_described(limit)}; give every limit in one scope the same rate, burst and by"
                )


def _check_shared_scopes(table: Mapping[str, tuple[RateLimit, ...]], shared: Mapping[str, str]) -> None:
    """Refuse a limit that `shared` (`sign_in` and Bast's `login`) would count on one counter but that a scope sets
    apart: in a scope on one action, and outside it (or in another) on the other, the two count apart, and a guesser
    alternating between them gets twice the budget."""
    for name, other in shared.items():
        for limit in table.get(name, ()):
            for theirs in table.get(other, ()):
                if limit.scope != theirs.scope and _counter(limit) == _counter(theirs):
                    raise ConfigurationError(
                        f"Rate limits on {name} and {other} would count apart: {other} counts {_described(theirs)} "
                        f"{_where(theirs)}, {name} counts it {_where(limit)}. {name} shares {other}'s counters, so give "
                        f"both the same scope, or drop {name}'s own limits so it follows {other}'s"
                    )


def _counter(limit: RateLimit) -> tuple[object, ...]:
    """What a limit's counter is, scope aside: two limits with the same one count together in one key prefix."""
    return (limit.count, limit.period, limit.burst_size, limit.parts)


def _where(limit: RateLimit) -> str:
    return "outside any scope" if limit.scope is None else f"in scope {limit.scope!r}"


def _described(limit: RateLimit) -> str:
    """`limit`'s counter as an error names it: `60/10minutes by ip`, with `, burst 5` when it sets one."""
    burst = f", burst {limit.burst}" if limit.burst is not None else ""
    return f"{limit.rate} by {'+'.join(limit.parts)}{burst}"


def without_door(table: Mapping[str, tuple[RateLimit, ...]], door: str) -> list[str]:
    """The actions with a limit whose `doors` leave out `door`: written as "every door" before that door existed,
    such a limit does not count what it runs. Warned about at start-up for `"page"` when `views` is on and for
    `"websocket"` when `realtime` is on."""
    return sorted(name for name, limits in table.items() if any(door not in limit.doors for limit in limits))


def unservable(
    table: Mapping[str, tuple[RateLimit, ...]], served: Iterable[str], turned_off: Iterable[str]
) -> list[tuple[str, tuple[str, ...]]]:
    """The `(action, doors)` of each limit whose `doors` meet none of the `served` doors and name one of the
    `turned_off` action doors: it could never count, so `Bast(doors=...)` refuses it at start-up. A limit on doors
    the app never had (a feature that is off) is left as it was, and so is every limit in an app serving no
    rate-limit door at all (`doors=[]` without `mcp`, `realtime` or `views`): Bast's own limits on its built-in
    actions could not be moved anywhere, and nothing is served to count on."""
    served_set, off = set(served), set(turned_off)
    if not served_set:
        return []
    return sorted(
        (name, limit.doors)
        for name, limits in table.items()
        for limit in limits
        if not served_set.intersection(limit.doors) and off.intersection(limit.doors)
    )


def without_pages(table: Mapping[str, tuple[RateLimit, ...]]) -> list[str]:
    """`without_door(table, "page")`."""
    return without_door(table, "page")


def _check_pass(spec: ActionSpec, limits: tuple[RateLimit, ...], where: str) -> None:
    """Refuse a `refuse="pass"` limit on Bast's own action (`is_bast_spec`): its handler never reads
    `ctx.rate_limited`, so the limit would let every call through, silently. And on a `cached` action: its answer to
    a call over the limit would reach other callers, and a cache hit skips `handle`."""
    if not any(limit.refuse == "pass" for limit in limits):
        return
    if is_bast_spec(spec):
        raise ConfigurationError(
            f"{where}: {spec.name!r} is Bast's built-in, which cannot handle a limit itself; "
            "use refuse='raise' (the default) on its limits"
        )
    if spec.cached is not None:
        raise ConfigurationError(
            f"{where}: {spec.name!r} is cached, so it cannot handle a limit itself (a cached answer reaches other "
            "callers): use refuse='raise' (the default), or drop `cached`"
        )


def _check_inputs(spec: ActionSpec, limits: tuple[RateLimit, ...], where: str, *, took_name: bool = False) -> None:
    """Refuse an `input:<name>` part of `limits` that is not a key `spec`'s input is accepted under. `took_name`:
    `limits` are Bast's built-in ones, which an app's own action got by taking the built-in's name."""
    keys = _input_keys(spec.input_model)
    for limit in limits:
        for part in limit.parts:
            name = part.removeprefix(_INPUT_PREFIX)
            if part.startswith(_INPUT_PREFIX) and name not in keys:
                if took_name:
                    raise ConfigurationError(
                        f"{spec.action_cls.__qualname__} takes the name of Bast's built-in {spec.name!r}, whose "
                        f"built-in limits count by input:{name}, which it does not take: declare rate_limits on it, "
                        f"or set one for {spec.name!r} in config/rate_limits.py"
                    )
                raise ConfigurationError(f"{where}: {spec.name} has no input field named {name!r}")


def _input_keys(model: type[BaseModel], only: Callable[[Any], bool] | None = None) -> set[str]:
    """The keys `model` validates its fields under, as a client sends them: the limiter reads the raw input,
    so only these ever have a value. Each field's validation alias (every string of an `AliasChoices`), when
    the model validates by alias; its name, when it has no alias or the model also validates by name. `only`:
    just the fields whose annotation it accepts."""
    config = model.model_config
    by_alias = config.get("validate_by_alias", True) is not False
    by_name = bool(config.get("validate_by_name") or config.get("populate_by_name")) or not by_alias
    keys: set[str] = set()
    for name, info in model.model_fields.items():
        if only is not None and not only(info.annotation):
            continue
        alias = info.validation_alias if info.validation_alias is not None else info.alias
        if alias is None or by_name:
            keys.add(name)
        if not by_alias:
            continue
        if isinstance(alias, str):
            keys.add(alias)
        elif isinstance(alias, AliasChoices):
            keys.update(choice for choice in alias.choices if isinstance(choice, str))
    return keys


def decimal_input_keys(model: type[BaseModel]) -> frozenset[str]:
    """The keys of `model`'s fields that take a `Decimal` and nothing else (`Decimal`, `Decimal | None`, a
    constrained `Decimal`): a limit counting by one of them counts by its value (`limiter.decimal_key`)."""
    return frozenset(_input_keys(model, _takes_a_decimal))


def _takes_a_decimal(annotation: Any) -> bool:
    """`Decimal` or `Decimal | None`, through any `Annotated` (`condecimal`, `Field(...)`), outside or in the union."""
    annotation = bare(annotation)
    if annotation is Decimal:
        return True
    if get_origin(annotation) in (Union, UnionType):
        return {bare(arg) for arg in get_args(annotation)} == {Decimal, type(None)}
    return False


@dataclass(frozen=True)
class LimiterConfig:
    """What the limiter needs, resolved once at startup: the table, the store, the app-wide outage behaviour, the
    key that digests input values, and which actions count under another's name (`shared_counters`). (The client's
    address comes resolved with each call: `CallInfo`.)"""

    table: Mapping[str, tuple[RateLimit, ...]]
    store: Store
    fail: Fail
    digest_key: bytes | None
    shared: Mapping[str, str] = field(default_factory=lambda: dict(SHARED_COUNTERS))
