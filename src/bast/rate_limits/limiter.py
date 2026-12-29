"""The limiter: turns one action call into store hits, and a refusal into a `RateLimited`, a log line and
(once per key per period) an audit entry.

Every counted value (an address, an email, a credential) reaches the store only as a keyed digest, and
the log names what a limit counts by, never the value, so neither Redis nor the logs hold personal data
or secrets beyond the client address the log is meant to show.
"""

import hashlib
import json
import logging
import math
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Final, cast

from bast import _json
from bast._action_chain import PASSED, ActionCall, ActionMiddleware, CallNext
from bast._client import address_bucket
from bast._context import Actor, shielded
from bast._lazy import is_model_instance
from bast.actions import ActionSpec
from bast.errors import RateLimited, RateLimitUnavailable
from bast.hooks import audit_record, get_hooks
from bast.rate_limits.limits import Fail, RateLimit, RateLimitResult
from bast.rate_limits.store import MICROS, Hit, Store, StoreUnavailable
from bast.rate_limits.table import LimiterConfig, decimal_input_keys

logger = logging.getLogger("bast.rate_limits")

OUTAGE_LOG_EVERY: Final = 60.0
"""Seconds between two warnings about an unreachable store: an outage must not flood the log."""

_CREDENTIAL_HEADERS: Final = ("authorization", "x-api-key")  # the bearer value first, as the doors read it
_INPUT_PREFIX: Final = "input:"


@dataclass(frozen=True)
class CallInfo:
    """One action call as the limiter sees it. The field names are those of `bast.ActionCall`, plus
    `audited`: the action mutates or sets `audit_reads`, so a refusal of it is audited."""

    action: str
    via: str
    actor: Actor
    organization_id: int | None
    headers: Mapping[str, str] = field(repr=False)
    """The door's headers as they are (the credential is read from them)."""
    client: str | None = field(repr=False)
    client_address: str | None = field(repr=False)
    """The client's address the door resolved through the trusted proxies: what `by="ip"` counts."""
    input: Mapping[str, Any] = field(repr=False)
    audited: bool
    decimal_inputs: frozenset[str] = frozenset()
    """The input keys of fields that take a `Decimal` (`table.decimal_input_keys`): counted by value."""


def _header(headers: Mapping[str, str], name: str) -> str | None:
    """The first non-empty value of header `name` (lower case), whatever case the mapping uses: a
    Starlette `Headers` and a plain dict alike."""
    for key, value in headers.items():
        if key.lower() == name and value.strip():
            return value
    return None


def _canonical_credential(header: str, value: str) -> str:
    """One text per credential however it is spelled, so `Bearer tok`, `bearer tok` and `BEARER  tok` count
    as one. Deliberately at least as lenient as the doors, which take the scheme in any case but split on a
    single space and refuse anything else: spellings a door would refuse may share a counter with the one it
    accepts, so canonicalizing can only merge counters, never split one credential across several."""
    if header != "authorization":
        return f"{header}:{value.strip()}"
    scheme, *rest = value.split(None, 1)
    return f"{header}:{scheme.lower()} {rest[0].strip() if rest else ''}"


def _text(value: object) -> str:
    """A value JSON has no form for: a record as its model's name and id (none before it is saved, so those count as one),
    never as its own text, which an app's extension may set; anything else as its `str`."""
    return f"{type(value).__name__}:{getattr(value, 'id', None)}" if is_model_instance(value) else str(value)


def _encode(value: object) -> str:
    """A stable text for a non-string input value: JSON with sorted keys, so key order does not matter, spelled
    as orjson spelled it (`_json.canonical`, so a counter keeps its key across versions). What that cannot write
    (an int beyond 64 bits, keys that would be written alike) goes through the stdlib `json`, and what neither
    can falls back to `repr`, so the value is still counted rather than turning the request
    into a server error. A record gives its model's name and id (`_text`), but not inside a set, a Pydantic model
    or a dict with keys JSON has no form for, which are printed whole. Bast refuses a parameter declared with a record inside
    another type, so only one declared `Any` and filled by the app's own code can hold such a value."""
    try:
        return _json.dumps(_json.canonical(value, _text, non_str_keys=True), sort_keys=True).decode()
    except TypeError:
        pass
    try:
        return json.dumps(value, sort_keys=True, default=_text)
    except (TypeError, ValueError):
        return f"repr:{value!r}"


def decimal_key(value: Decimal) -> str:
    """One text for each value however it is written (the owner's ruling, G39 round 5: a limit keyed on an input
    groups requests, so `12.5`, `12.50` and `1.25E+1` must not count apart, nor `0`, `-0` and `0E+5`): the
    digits with trailing zeros dropped, in `str`'s form, which keeps an exponent rather than writing it out
    (`1E+999`), so the text is never longer than the value's own digits and exponent. No context is used:
    nothing is rounded, however many digits."""
    if value.is_zero():
        return "0"
    sign, digits, exponent = value.as_tuple()
    end = len(digits)
    while digits[end - 1] == 0:
        end -= 1
    return str(Decimal((sign, digits[:end], cast(int, exponent) + len(digits) - end)))


def _as_decimal(raw: object) -> Decimal | None:
    """`raw`, an input sent for a field that takes a `Decimal`, as the finite `Decimal` validation reads it
    from (the exact `Decimal` a door read from a JSON number, a decimal string, an integer, a float); None for
    anything else, which is then counted as any value is."""
    try:
        if isinstance(raw, Decimal):
            value = raw
        elif isinstance(raw, str):
            value = Decimal(raw.strip())
        elif isinstance(raw, int) and not isinstance(raw, bool):
            value = Decimal(raw)
        elif isinstance(raw, float):
            value = Decimal(str(raw))
        else:
            return None
    except (ArithmeticError, ValueError):
        return None
    return value if value.is_finite() else None


def limit_timings(limit: RateLimit) -> tuple[float, float]:
    """`limit`'s GCRA interval and tolerance in seconds, both whole microseconds, with the tolerance exactly
    `burst_size - 1` intervals. Both stores count in integer microseconds; rounding the two apart (1/6 s is
    166,667 µs, but 5/6 s is 833,333 µs, not 5 x 166,667) would refuse the last call of a full burst."""
    interval = max(1, round(limit.interval * MICROS))  # at least 1 µs: a 0 interval would never refuse
    return interval / MICROS, interval * (limit.burst_size - 1) / MICROS


class _Parts:
    """The values one call is counted by, each worked out once however many limits use it."""

    def __init__(self, call: CallInfo, config: LimiterConfig) -> None:
        self._call = call
        self._config = config
        self.address = call.client_address
        self._ip = ("ip", address_bucket(self.address))
        self._credential = self._find_credential()

    def _find_credential(self) -> tuple[str, str] | None:
        """The digest of the credential the caller presented, in the form the doors read it. None for an
        anonymous actor: it holds no verified credential, and counting whatever it sent would hand it a
        fresh counter per made-up key."""
        if self._call.actor.type == "anonymous":
            return None
        for name in _CREDENTIAL_HEADERS:
            value = _header(self._call.headers, name)
            if value is not None:
                material = _canonical_credential(name, value).encode()
                digest = hashlib.blake2b(material, key=self._config.digest_key or b"", digest_size=16)
                return ("credential", digest.hexdigest())
        return None

    def _actor(self) -> tuple[str, str]:
        actor = self._call.actor
        if actor.type == "anonymous":
            return self._ip
        return ("actor", f"{actor.type}:{actor.id}")

    def value(self, part: str) -> tuple[str, str] | None:
        """`part` as (kind, text), the kind being what was actually counted; None when it has no value
        for this call, which leaves the limit out."""
        if part == "ip":
            return self._ip
        if part == "actor":
            return self._actor()
        if part == "credential":
            return self._credential or self._actor()
        if part == "caller":
            # The actor, not the credential: refreshing mints a new access token, and a per-token count would
            # let a signed-in user reset theirs. An API key is its own actor, so each key still counts apart.
            return self._actor()
        if part == "organization":
            org = self._call.organization_id
            return None if org is None else ("organization", str(org))
        name = part.removeprefix(_INPUT_PREFIX)
        raw = self._call.input.get(name)
        if raw is None:
            return None
        if name in self._call.decimal_inputs:
            value = _as_decimal(raw)
            if value is not None:
                return (part, decimal_key(value))
        if isinstance(raw, str):
            return (part, raw.strip().casefold())
        return (part, _encode(raw))


class Limiter:
    """Checks an action call against its limits. Installed once at startup with the resolved config."""

    def __init__(self, config: LimiterConfig, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._clock = clock
        self._outage_logged_at: float | None = None
        self.passes: bool = any(limit.refuse == "pass" for limits in config.table.values() for limit in limits)
        """Whether any limit hands being over it to the action: only then does `run_action` look for a result
        (a plain attribute, so an app with no "pass" limit pays no call per request)."""

    @property
    def store(self) -> Store:
        """The store the limits count in, for a counter of Bast's own outside the table (the invitation mail caps)."""
        return self._config.store

    @property
    def fail(self) -> Fail:
        """The app's store-outage behaviour (`RATE_LIMIT_FAIL`)."""
        return self._config.fail

    async def check(self, call: CallInfo) -> RateLimitResult | None:
        """Return None if the call may run; raise `RateLimited` if it is over a limit, or `RateLimitUnavailable`
        (a `Busy`) if the store is unreachable or answers nonsense and an applicable limit fails closed. Over only
        `refuse="pass"` limits, return the `RateLimitResult` for the action, which runs anyway (nothing charged)."""
        limits = [limit for limit in self._config.table.get(call.action, ()) if call.via in limit.doors]
        if not limits:
            return None
        parts = _Parts(call, self._config)
        charged: list[RateLimit] = []
        hits: list[Hit] = []
        seen: dict[str, int] = {}  # key -> its index in `hits`
        sharing: list[list[RateLimit]] = []  # per index in `hits`: every limit that resolved to that counter
        for limit in limits:
            values = [parts.value(part) for part in limit.parts]
            if any(v is None for v in values):
                continue
            # The key names the limit by what it is, not where it sits in the table: reordering limits or
            # changing a rate must never judge a call by a TAT another limit left. JSON keeps the pairs
            # apart: no value can be crafted to read as another part.
            identity: tuple[object, ...] = (limit.count, limit.period, limit.burst_size, values)
            if limit.scope is not None:
                # In the digest as well as the prefix: an action may be named anything, even "scope:<name>".
                identity = (*identity, limit.scope)
            digest = hashlib.blake2b(
                _json.dumps(identity), key=self._config.digest_key or b"", digest_size=16
            ).hexdigest()
            # A scoped limit counts under its scope, with every action that names it; any other under its action's
            # name (or the one it shares, `LimiterConfig.shared`).
            if limit.scope is not None:
                prefix = f"scope:{limit.scope}"
            else:
                prefix = self._config.shared.get(call.action, call.action)
            key = f"{prefix}:{digest}"
            # Two limits that count the same thing at the same rate (`ip` and `credential` for an anonymous
            # caller) are one counter: charge it once, or it would allow half its count. It passes only if every
            # limit sharing it does: a "raise" one listed after a "pass" one takes the counter over, so it refuses.
            if key in seen:
                index = seen[key]
                sharing[index].append(limit)
                if limit.refuse == "raise" and hits[index].passes:
                    charged[index], hits[index] = limit, replace(hits[index], passes=False)
                continue
            seen[key] = len(hits)
            sharing.append([limit])
            charged.append(limit)
            hits.append(Hit(key, *limit_timings(limit), passes=limit.refuse == "pass"))
        if not hits:
            return None

        try:
            decision = await self._config.store.hit(hits)
            refused = decision.refused if decision.refused is not None else 0  # a refusal is never let through
            if not decision.allowed and not 0 <= refused < len(hits):
                raise StoreUnavailable(f"refusal names hit {refused} of {len(hits)}")
        except StoreUnavailable as exc:
            self._log_outage(exc)
            if any(self._closed(limit) for limit in charged) or any(
                # A counter a "pass" limit shares fails closed if any limit on it does, whichever was kept. Counters
                # of "raise" limits alone keep the kept limit's `fail`, as they always have.
                any(limit.refuse == "pass" for limit in group) and any(self._closed(limit) for limit in group)
                for group in sharing
            ):
                raise RateLimitUnavailable() from exc
            return None
        if decision.allowed:
            return None

        limit, key = charged[refused], hits[refused].key
        error = RateLimited(math.ceil(decision.retry_after))
        logger.warning(
            "Rate limited %s via %s: %s by %s from %s; retry after %ss",
            call.action,
            call.via,
            limit.rate,
            "+".join(limit.parts),
            parts.address or "unknown",
            error.retry_after,
        )
        # The store sets `raised` when any refusing limit is not a "pass" one: then the call is refused as ever.
        passed = not decision.raised
        if call.audited:
            await self._audit(call, key, limit, passed=passed)
        if passed:
            return RateLimitResult(error.retry_after, limit)
        raise error

    def _closed(self, limit: RateLimit) -> bool:
        """Whether `limit` refuses when the store is down: its own `fail`, else the app's `RATE_LIMIT_FAIL`."""
        return (limit.fail or self._config.fail) == "closed"

    async def _audit(self, call: CallInfo, key: str, limit: RateLimit, *, passed: bool) -> None:
        """One audit entry for the first refusal per key per period (per key and action, for a scoped limit); a
        failure here is logged, never raised (the refusal stands either way)."""
        sink = get_hooks().audit
        if sink is None:
            return
        try:
            # A shared (scoped) counter is audited once per action that hits it: each action's first refusal shows.
            marker = key if limit.scope is None else f"{key}:{call.action}"
            if not await self._config.store.first_refusal(marker, limit.period):
                return
            # No inputs: they may hold the very values (an email) the limiter keeps only as digests; only the marker
            # of a limit passed to the action. No credential name either: an action call does not carry the MCP
            # token's name.
            entry = audit_record(
                actor=call.actor,
                organization_id=None,
                action=call.action,
                via=call.via,
                inputs={"rate_limit": "passed"} if passed else {},
                outcome="denied",
                error="RateLimited",
                client_address=call.client_address,
            )
            # Cancelling the request must not lose the entry.
            await shielded(sink.record(entry), what=f"The audit entry of a rate-limit refusal of {call.action}")
        except Exception:
            logger.warning("Could not audit a rate-limit refusal of %s", call.action, exc_info=True)

    def _log_outage(self, exc: StoreUnavailable) -> None:
        now = self._clock()
        if self._outage_logged_at is not None and now - self._outage_logged_at < OUTAGE_LOG_EVERY:
            return
        self._outage_logged_at = now
        logger.warning(
            "Rate-limit store unavailable (%s); limits fail open or closed as configured", type(exc).__name__
        )


def rate_limit_middleware(limiter: Limiter, specs: Iterable[ActionSpec]) -> ActionMiddleware:
    """The feature's action middleware: checks each call before it runs, then runs it.

    It refuses only before `call_next()`: a refusal raised after it would not be answered for an action that
    mutates (it has committed). Whether a refusal is audited is read from the served specs once, here, so a
    call costs a dict lookup; so are the input keys of each action's `Decimal` fields, counted by value."""
    served = tuple(specs)
    audited = {spec.name: spec.mutates or spec.audit_reads for spec in served}
    decimals = {spec.name: keys for spec in served if (keys := decimal_input_keys(spec.input_model))}
    none: frozenset[str] = frozenset()

    async def rate_limit(call: ActionCall, call_next: CallNext) -> Any:
        result = await limiter.check(
            CallInfo(
                action=call.action,
                via=call.via,
                actor=call.actor,
                organization_id=call.organization_id,
                headers=call.headers,
                client=call.client,
                client_address=call.client_address,
                input=call.input,
                audited=audited.get(call.action, True),  # doors run served specs only; unknown: audit
                decimal_inputs=decimals.get(call.action, none),
            )
        )
        token = PASSED.set(None if result is None else (call.action, call.via, result))
        try:
            return await call_next()
        finally:
            PASSED.reset(token)

    return rate_limit
