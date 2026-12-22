"""The sign-in protections start-up check (17tnw2bv6un, 17tnw2bvm2x).

Outside `APP_ENV=local` and `APP_ENV=test`, an app with the `auth` feature must have on each sign-in protection
that guards something it serves:

- email verification (`EMAIL_VERIFICATION` `optional` or `required`) while Bast's `register` is served: off, an
  account registered counts as verified for good, even after verification is turned on;
- the sign-in lockout (`LOGIN_LOCKOUT_ATTEMPTS` above 0) while anything of Bast's checks a password: `login`,
  `change_password`, `change_email`, `accept_invitation`, or the `views` feature's sign-in form;
- a cap on how long a sign-in lasts (`SESSION_MAX_AGE` set) while `refresh` is served with `login` or `register`,
  which sign in with tokens that `refresh` keeps alive.

Each is off by default. An action whose class is or inherits one of these built-ins (an override, or a plain
subclass under a name of its own) serves that built-in: it runs Bast's code. An app's own action under a built-in's
name (Bast's switched off) is the app's code, and its protections are the app's to keep.

`APP_ENV` defaults to `production`, so an app that never set it is held to the check. An app that means to leave
one off names its setting in `AUTH_PROTECTIONS_OFF`; start-up then logs a warning for each one left off that guards
something served. One that guards nothing served is neither required nor logged.
"""

import logging
from collections.abc import Iterable, Set
from typing import Final

from bast.actions import ActionSpec, is_bast_action
from bast.errors import ConfigurationError
from bast.settings import Settings

logger = logging.getLogger("bast.auth")

SKIPPED_ENVIRONMENTS = frozenset({"local", "test"})
"""The `APP_ENV` values the check skips."""

PASSWORD_CHECKERS: Final = ("login", "change_password", "change_email", "accept_invitation")
"""Bast's switchable actions that check an account's password, counted against the lockout."""

_VIEWS_SIGN_IN: Final = "the views sign-in form"


def served_builtins(specs: Iterable[ActionSpec]) -> frozenset[str]:
    """The switch names of the Bast built-ins `specs` run: each spec's class and every class it inherits that is one
    of Bast's switchable actions (an override, or a plain subclass, still runs the built-in's `handle`)."""
    names: set[str] = set()
    for spec in specs:
        for base in spec.action_cls.__mro__:
            switch: object = base.__dict__.get("__bast_switch__")
            if isinstance(switch, str) and is_bast_action(base):
                names.add(switch)
    return frozenset(names)


def _guarded(settings: Settings, served: Set[str], features: Set[str]) -> dict[str, list[str]]:
    """Each protection that is off, by its setting, with the served things it guards (empty: it guards none)."""
    off: dict[str, list[str]] = {}
    if settings.email_verification == "off":
        off["EMAIL_VERIFICATION"] = [name for name in ("register",) if name in served]
    if not settings.login_lockout_attempts:
        checkers = [name for name in PASSWORD_CHECKERS if name in served]
        off["LOGIN_LOCKOUT_ATTEMPTS"] = checkers + ([_VIEWS_SIGN_IN] if "views" in features else [])
    if settings.session_max_age is None:
        signs_in = [name for name in ("login", "register") if name in served]
        off["SESSION_MAX_AGE"] = [*signs_in, "refresh"] if signs_in and "refresh" in served else []
    return off


def _reason(name: str) -> str:
    """What the protection `name`'s setting is, and how to turn it on."""
    if name == "EMAIL_VERIFICATION":
        return "EMAIL_VERIFICATION is 'off' (set it to optional or required; needs the 'mail' feature)"
    if name == "LOGIN_LOCKOUT_ATTEMPTS":
        return "LOGIN_LOCKOUT_ATTEMPTS is 0 (set it to the password attempts allowed; needs the 'rate_limits' feature)"
    return "SESSION_MAX_AGE is unset (set it to the seconds a sign-in may last)"


def check_protections(settings: Settings, served: Set[str], features: Set[str]) -> None:
    """At start-up, for an app with `auth`: `ConfigurationError` naming every protection that is off, guards one of
    `served` (`served_builtins` of the actions the app serves) or a feature in `features`, and is not named in
    `AUTH_PROTECTIONS_OFF`, unless `APP_ENV` is `local` or `test`."""
    if settings.app_env in SKIPPED_ENVIRONMENTS:
        return
    needed = {name: guards for name, guards in _guarded(settings, served, features).items() if guards}
    allowed = set(settings.auth_protections_off)
    refused = [
        f"{_reason(name)}, which guards {', '.join(guards)}"
        for name, guards in needed.items()
        if name not in allowed
    ]
    if refused:
        raise ConfigurationError(
            f"APP_ENV is {settings.app_env!r} and the 'auth' feature is on, but sign-in protections are off: "
            f"{'; '.join(refused)}. To leave one off on purpose, name its setting in AUTH_PROTECTIONS_OFF, or switch "
            "off what it guards (auth_actions, organization_actions); APP_ENV=local or APP_ENV=test skips this check"
        )
    for name in needed:
        logger.warning(
            "%s is off in APP_ENV=%r: AUTH_PROTECTIONS_OFF names it, so the app starts without it",
            name,
            settings.app_env,
        )
