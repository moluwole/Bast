"""The sign-in protections start-up check (17tnw2bv6un).

Outside `APP_ENV=local` and `APP_ENV=test`, an app with the `auth` feature must have email verification on
(`EMAIL_VERIFICATION` `optional` or `required`), the sign-in lockout on (`LOGIN_LOCKOUT_ATTEMPTS` above 0) and a
cap on how long a sign-in lasts (`SESSION_MAX_AGE` set). Each is off by default, and off it fails open: an
account registered with verification off counts as verified for good, even after verification is turned on.

`APP_ENV` defaults to `production`, so an app that never set it is held to the check. An app that means to leave
one off names its setting in `AUTH_PROTECTIONS_OFF`; start-up then logs a warning for each one left off.
"""

import logging

from bast.errors import ConfigurationError
from bast.settings import Settings

logger = logging.getLogger("bast.auth")

SKIPPED_ENVIRONMENTS = frozenset({"local", "test"})
"""The `APP_ENV` values the check skips."""


def _off(settings: Settings) -> dict[str, str]:
    """Each protection that is off, by its setting, with what it is and how to turn it on."""
    off: dict[str, str] = {}
    if settings.email_verification == "off":
        off["EMAIL_VERIFICATION"] = "EMAIL_VERIFICATION is 'off' (set it to optional or required; needs the 'mail' feature)"
    if not settings.login_lockout_attempts:
        off["LOGIN_LOCKOUT_ATTEMPTS"] = (
            "LOGIN_LOCKOUT_ATTEMPTS is 0 (set it to the password attempts allowed; needs the 'rate_limits' feature)"
        )
    if settings.session_max_age is None:
        off["SESSION_MAX_AGE"] = "SESSION_MAX_AGE is unset (set it to the seconds a sign-in may last)"
    return off


def check_protections(settings: Settings) -> None:
    """At start-up, for an app with `auth`: `ConfigurationError` naming every protection that is off and not named
    in `AUTH_PROTECTIONS_OFF`, unless `APP_ENV` is `local` or `test`."""
    if settings.app_env in SKIPPED_ENVIRONMENTS:
        return
    off = _off(settings)
    allowed = set(settings.auth_protections_off)
    refused = [reason for name, reason in off.items() if name not in allowed]
    if refused:
        raise ConfigurationError(
            f"APP_ENV is {settings.app_env!r} and the 'auth' feature is on, but sign-in protections are off: "
            f"{'; '.join(refused)}. To leave one off on purpose, name its setting in AUTH_PROTECTIONS_OFF; "
            "APP_ENV=local or APP_ENV=test skips this check"
        )
    for name in off:
        logger.warning(
            "%s is off in APP_ENV=%r: AUTH_PROTECTIONS_OFF names it, so the app starts without it",
            name,
            settings.app_env,
        )
