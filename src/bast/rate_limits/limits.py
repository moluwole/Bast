"""The `RateLimit` value an action declares, and the arithmetic derived from its rate string."""

import re
from dataclasses import dataclass, field
from typing import Final, Literal, get_args

from bast.errors import ConfigurationError

type Door = Literal["rest", "graphql", "tool", "websocket", "page"]
type Fail = Literal["open", "closed"]
type Refuse = Literal["raise", "pass"]

_DOORS: Final[tuple[str, ...]] = get_args(Door.__value__)
_FAILS: Final[tuple[str, ...]] = get_args(Fail.__value__)
_REFUSES: Final[tuple[str, ...]] = get_args(Refuse.__value__)
_UNIT_SECONDS: Final[dict[str, int]] = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
_RATE: Final = re.compile(r"(\d{1,9})/(\d{0,9})(second|minute|hour|day)s?", re.ASCII)
_PLAIN_PARTS: Final[tuple[str, ...]] = ("caller", "ip", "actor", "credential", "organization")
_INPUT_PREFIX: Final = "input:"
_SCOPE: Final = re.compile(r"[A-Za-z0-9_.-]{1,64}", re.ASCII)


@dataclass(frozen=True)
class RateLimit:
    """One limit on an action: `rate` is `"<count>/<n?><unit>"` (`"10/minute"`, `"5/15minutes"`).

    `by` names what is counted separately: `caller`, `ip`, `actor`, `credential`, `organization`, or
    `input:<name>` for one of the action's input fields (named so it cannot be read as `bast.field`, the
    model-field helper); a tuple counts per combination. `burst` is how many requests may arrive at once
    (default: the whole `count`). `doors` limits which doors enforce it; `fail` overrides the app's
    store-outage behaviour for this limit. `refuse` is what being over it does: `"raise"` (the default) refuses
    the call before it runs; `"pass"` runs it with `ctx.rate_limited` set, for the action to answer in its own
    payload (an app's own action only: start-up refuses it in `default`, on Bast's built-ins and on cached actions).
    `scope` names a counter several actions share: limits with the same scope count together, whichever action they
    are on (start-up refuses a scope whose limits differ in rate, burst or `by`, and one in `default`); without it
    each action counts on its own.
    Everything is validated on construction, so a typo fails at import time, not on the first request.
    """

    rate: str
    by: str | tuple[str, ...] = "caller"
    burst: int | None = None
    doors: tuple[Door, ...] = ("rest", "graphql", "tool", "websocket", "page")
    fail: Fail | None = None
    refuse: Refuse = "raise"
    scope: str | None = None
    _count: int = field(default=0, init=False, repr=False, compare=False)
    _period: float = field(default=0.0, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        match = _RATE.fullmatch(self.rate) if isinstance(self.rate, str) else None  # pyright: ignore[reportUnnecessaryIsInstance]
        if match is None or int(match[1]) < 1 or (match[2] != "" and int(match[2]) < 1):
            raise ConfigurationError(
                f"RateLimit rate {self.rate!r} is not '<count>/<n?><unit>' with positive numbers "
                "and a unit of second, minute, hour or day (for example '10/minute' or '5/15minutes')"
            )
        object.__setattr__(self, "_count", int(match[1]))
        object.__setattr__(self, "_period", float(int(match[2] or 1) * _UNIT_SECONDS[match[3]]))
        self._check_parts()
        if self.burst is not None and (isinstance(self.burst, bool) or not isinstance(self.burst, int) or self.burst < 1):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"RateLimit burst must be a positive integer, got {self.burst!r}")
        if not isinstance(self.doors, tuple) or not self.doors or not all(door in _DOORS for door in self.doors):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"RateLimit doors must be a non-empty tuple drawn from {_DOORS}, got {self.doors!r}")
        if self.fail is not None and self.fail not in _FAILS:
            raise ConfigurationError(f"RateLimit fail must be one of {_FAILS} or None, got {self.fail!r}")
        if self.refuse not in _REFUSES:
            raise ConfigurationError(f"RateLimit refuse must be one of {_REFUSES}, got {self.refuse!r}")
        if self.scope is not None and not (isinstance(self.scope, str) and _SCOPE.fullmatch(self.scope)):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(
                f"RateLimit scope must be 1 to 64 ASCII letters, digits, '_', '-' or '.', got {self.scope!r}"
            )

    def _check_parts(self) -> None:
        if not isinstance(self.by, (str, tuple)):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"RateLimit `by` must be a string or a tuple of strings, got {self.by!r}")
        parts = self.parts
        if not parts:
            raise ConfigurationError("RateLimit `by` must name at least one part")
        for part in parts:
            if part in _PLAIN_PARTS:
                continue
            name = part.removeprefix(_INPUT_PREFIX) if isinstance(part, str) and part.startswith(_INPUT_PREFIX) else ""  # pyright: ignore[reportUnnecessaryIsInstance]
            if not (name.isidentifier() and name.isascii()):
                raise ConfigurationError(
                    f"RateLimit `by` part {part!r} is not one of {', '.join(_PLAIN_PARTS)} or 'input:<field name>'"
                )
        if len(set(parts)) != len(parts):
            raise ConfigurationError(f"RateLimit `by` repeats a part: {parts!r}")

    @property
    def parts(self) -> tuple[str, ...]:
        """`by` as a tuple, whichever way it was written."""
        return (self.by,) if isinstance(self.by, str) else tuple(self.by)

    @property
    def count(self) -> int:
        """Requests allowed per period."""
        return self._count

    @property
    def period(self) -> float:
        """The period in seconds."""
        return self._period

    @property
    def interval(self) -> float:
        """Seconds between requests at the steady rate (`period / count`)."""
        return self.period / self.count

    @property
    def burst_size(self) -> int:
        """How many requests may arrive back to back: `burst`, else the whole `count`."""
        return self.burst if self.burst is not None else self.count

    @property
    def tolerance(self) -> float:
        """The slack the limiter allows ahead of the steady rate: `interval * (burst_size - 1)`."""
        return self.interval * (self.burst_size - 1)


@dataclass(frozen=True)
class RateLimitResult:
    """Being over a `refuse="pass"` limit, as the action reads it from `ctx.rate_limited`: the call ran, nothing
    was charged, and the action answers it in its own payload."""

    retry_after: int
    """Whole seconds before the same call would be within its limits; never below 1 (what `RateLimited` says)."""
    limit: RateLimit
    """The limit that is over (the one with the longest wait, when several are)."""
