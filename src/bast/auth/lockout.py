"""The sign-in lockout (design 17tnw2buww3, 4.1): `LOGIN_LOCKOUT_ATTEMPTS` password checks per subject in
`LOGIN_LOCKOUT_WINDOW` seconds; the attempt after them locks the subject out for `LOGIN_LOCKOUT_DURATION`.

- **Counted before the check**, for an address with no account exactly as for one with an account, so guesses sent
  together get no more checks than the limit and the lock tells no one which addresses have accounts. A locked
  subject is refused (`LoginLocked`) before its password is looked at, and is not counted again, so hammering it
  does not lengthen the lock.
- **The subject** (`LOGIN_LOCKOUT_BY`): `email_and_address`, the email and the client address together, with an
  email-only ceiling of `CEILING` times the attempts, so a stranger at one address locks only that address out; or
  `email`, the email alone. The email is matched trimmed and lower-cased.
- **Keys** are HMACs under a key derived from APP_KEY for this purpose alone: no email or address reaches the store.
- **A success** forgets the subject's counts once its action commits (a rolled-back success forgets nothing).
  `ResetPassword` forgets the counts and lifts the locks of the email, and of the email at the reset's address.
- **Fail closed:** an unreachable store refuses the check (`RateLimitUnavailable`, 503), whatever `RATE_LIMIT_FAIL`
  says: an outage must not give unlimited guesses.

Every password check counts against the same subject: `Login` and the cookie sign-in, `AcceptInvitation`'s proof
of an existing account, `ChangePassword`'s and `ChangeEmail`'s current password, and `check_password`. The plain
`verify_password` does not.
"""

import hashlib
import hmac
import logging
import math
from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Any, Final

from bast import _json
from bast.errors import ConfigurationError, RateLimited, RateLimitUnavailable
from bast.events import register_builtin
from bast.hooks import get_hooks
from bast.keys import derived_key
from bast.settings import Settings, get_settings

if TYPE_CHECKING:
    from bast._context import Context
    from bast.rate_limits.store import Lock

logger = logging.getLogger("bast.auth")

KEY_LABEL: Final = b"bast.lockout.login"
CEILING: Final = 4
"""With `LOGIN_LOCKOUT_BY=email_and_address`, the email-only count allows this many times the attempts."""
CLEAR_EVENT: Final = "bast.lockout.clear"


class LoginLocked(RateLimited):
    """Too many password attempts for this account (429, `login_locked`): nothing was checked, and the same request
    may succeed once `retry_after` seconds have passed. The same answer for an address with an account and one
    without."""

    code = "login_locked"
    default_message = "Too many sign-in attempts; try again later"


def check_lockout(features: Collection[str], settings: Settings) -> None:
    """At start-up: a lockout needs the `rate_limits` feature, whose store counts the attempts."""
    if settings.login_lockout_attempts and "rate_limits" not in features:
        raise ConfigurationError(
            "LOGIN_LOCKOUT_ATTEMPTS needs the 'rate_limits' feature, which counts the attempts: add it to features "
            "in config/app.py, or set LOGIN_LOCKOUT_ATTEMPTS=0"
        )


def _key(kind: str, *values: object) -> str:
    digest = hmac.new(derived_key(KEY_LABEL) or b"", _json.dumps(list(values)), hashlib.sha256).hexdigest()[:32]
    return f"login:{kind}:{digest}"


def subject_locks(email: str, address: str | None) -> "list[Lock]":
    """The store's subjects for a password attempt on `email` from `address` (None: no network caller), as
    `LOGIN_LOCKOUT_BY` counts them; empty with the lockout off."""
    from bast.rate_limits.store import Lock

    settings = get_settings()
    attempts = settings.login_lockout_attempts
    if not attempts:
        return []
    email = email.strip().lower()
    window, duration = float(settings.login_lockout_window), float(settings.login_lockout_duration)
    ceiling = Lock(_key("email", email), attempts, window, duration)
    if settings.login_lockout_by == "email":
        return [ceiling]
    pair = Lock(_key("pair", email, address), attempts, window, duration)
    return [pair, Lock(ceiling.key, attempts * CEILING, window, duration)]


async def charge(email: str, address: str | None) -> tuple[str, ...]:
    """Count one password attempt on `email` from `address`, before the password is checked: `LoginLocked` if the
    subject is locked (nothing counted) or this attempt locks it, `RateLimitUnavailable` if the store cannot be
    reached. The subject's keys, for `forget` after a success; empty with the lockout off."""
    locks = subject_locks(email, address)
    limiter = get_hooks().rate_limiter
    if not locks or limiter is None:  # without `rate_limits` the start-up check refused a lockout
        return ()
    from bast.rate_limits.store import StoreUnavailable

    try:
        wait = await limiter.store.lock_attempt(locks)
    except StoreUnavailable as exc:
        logger.warning("Rate-limit store unavailable (%s) for the sign-in lockout", type(exc).__name__)
        raise RateLimitUnavailable() from exc
    if wait > 0:
        raise LoginLocked(math.ceil(wait))
    return tuple(lock.key for lock in locks)


async def counted(ctx: "Context", email: str) -> tuple[str, ...]:
    """`charge` for the caller of `ctx` (its client address)."""
    return await charge(email, ctx.client_address)


def forget(ctx: "Context", keys: Sequence[str]) -> None:
    """Once `ctx` commits, forget the counts of `keys` (a success); nothing if it rolls back."""
    if keys:
        ctx.emit(CLEAR_EVENT, {"keys": list(keys), "unlock": False})


def unlock(ctx: "Context", email: str) -> None:
    """Once `ctx` commits, forget the counts and lift the locks of `email` (a password reset): the email-only
    subject, and the email at this caller's address."""
    keys = [lock.key for lock in subject_locks(email, ctx.client_address)]
    if keys:
        ctx.emit(CLEAR_EVENT, {"keys": keys, "unlock": True})


async def _cleared(payload: Any) -> None:
    limiter = get_hooks().rate_limiter
    if limiter is None:
        return
    from bast.rate_limits.store import StoreUnavailable

    try:
        await limiter.store.lock_clear(list(payload["keys"]), unlock=bool(payload["unlock"]))
    except StoreUnavailable as exc:  # the action has committed; a count left behind runs out with its window
        logger.warning("Rate-limit store unavailable (%s): sign-in lockout counts not cleared", type(exc).__name__)


register_builtin(CLEAR_EVENT, _cleared)


__all__ = ["CEILING", "LoginLocked", "charge", "check_lockout", "counted", "forget", "subject_locks", "unlock"]
