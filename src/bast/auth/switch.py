"""`auth_actions` and `organization_actions`: which of Bast's built-in auth and organization actions an app serves
(`Bast(auth_actions=...)`, `Bast(organization_actions=...)`, or the same names in `config/app.py`).

`None` or `True` (the default) serves them all; `False` none; a dict of action names to `True`/`False` turns the
names mapped to `False` off and leaves the rest on. A turned-off action is not in `Bast.specs`, so no door serves
it (REST, GraphQL, MCP, realtime, the test client). Users, refresh tokens, API keys and token verification
(`AuthStep`) stay: an app may serve its own actions under the same names (`class Login(Action)`), which
`bast.actions` sets Bast's aside for (`actions.displaced`) until the app is built.

At build:
- `checked_auth_actions` and `checked_organization_actions` read the switches;
- `chosen_specs` picks the specs the app serves, and refuses an app action with a built-in's name (or its switch
  name) while that built-in is on;
- `check_switched_off` refuses a switch that leaves no way to sign in, or leaves a Bast action mailing a link to an
  action the app does not serve.

Both switches work alike; the organization one leaves the auth actions alone and the other way round.
"""

import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Final, cast

from bast.actions import ActionSpec, runs_with
from bast.errors import ConfigurationError
from bast.settings import Settings

logger = logging.getLogger("bast")

AUTH_ACTIONS: Final[tuple[str, ...]] = (
    "register",
    "login",
    "refresh",
    "logout",
    "request_password_reset",
    "reset_password",
    "change_password",
    "sign_out_everywhere",
    "create_api_key",
    "list_api_keys",
    "revoke_api_key",
    "rotate_api_key",
    "assign_role",
    "confirm_email",
    "request_email_verification",
    "change_email",
)
"""The names `auth_actions` takes: Bast's switchable built-ins (`register` is both `Register` and
`RegisterWithoutOrganizations`)."""

ORGANIZATION_ACTIONS: Final[tuple[str, ...]] = (
    "invite_member",
    "accept_invitation",
    "lookup_invitation",
    "list_members",
    "remove_member",
    "suspend_member",
    "reinstate_member",
    "list_invitations",
    "resend_invitation",
    "cancel_invitation",
    "edit_invitation",
)
"""The names `organization_actions` takes: Bast's eleven organization built-ins (`bast.organizations.actions`,
`bast.organizations.lookup`)."""

SWITCHES: Final[Mapping[str, tuple[str, ...]]] = {
    "auth_actions": AUTH_ACTIONS,
    "organization_actions": ORGANIZATION_ACTIONS,
}
"""Each switch's argument name and the action names it takes."""

_FOLLOWS: Final[Mapping[str, str]] = {
    "resend_invitation": "invite_member",
    "edit_invitation": "invite_member",
    "lookup_invitation": "accept_invitation",
}
"""Organization built-ins that are off when another is, unless the switch names them."""

_VERIFICATION_MAILERS: Final = ("register", "request_email_verification", "change_email")
"""Bast's actions that mail a link to `confirm_email` when `EMAIL_VERIFICATION` is on."""


def switch_argument(name: str) -> str:
    """The argument (`auth_actions` or `organization_actions`) that owns the switch name `name`."""
    for argument, names in SWITCHES.items():
        if name in names:
            return argument
    raise KeyError(name)


def checked_switch(value: object, where: str, argument: str) -> frozenset[str]:
    """The names `value` (the `argument` switch, given at `where`) turns off; `ConfigurationError` for anything
    but `None`, `True`, `False` or a dict of the switch's names to `True`/`False`."""
    allowed = SWITCHES[argument]
    if value is None or value is True:
        return frozenset()
    if value is False:
        return frozenset(allowed)
    if not isinstance(value, Mapping):
        raise ConfigurationError(
            f"{where}: {argument} must be True, False or a dict of action names to True/False, got {value!r}"
        )
    off: set[str] = set()
    for name, on in cast(Mapping[object, object], value).items():
        if not isinstance(name, str):
            raise ConfigurationError(f"{where}: {argument} keys must be action names (strings), got {name!r}")
        if name not in allowed:
            other = next((arg for arg, names in SWITCHES.items() if arg != argument and name in names), None)
            hint = "" if other is None else f"; {name!r} is an {other} name"
            raise ConfigurationError(
                f"{where}: {argument} has no action {name!r}; the names are {', '.join(allowed)}{hint}"
            )
        if not isinstance(on, bool):  # 1 and 0 are refused too: a bool says on or off, nothing else does
            raise ConfigurationError(f"{where}: {argument}[{name!r}] must be True or False, got {on!r}")
        if not on:
            off.add(name)
    return frozenset(off)


def checked_auth_actions(value: object, where: str) -> frozenset[str]:
    """The names `value` (an `auth_actions` switch, given at `where`) turns off (see `checked_switch`)."""
    return checked_switch(value, where, "auth_actions")


def checked_organization_actions(value: object, where: str) -> frozenset[str]:
    """The names `value` (an `organization_actions` switch, given at `where`) turns off (see `checked_switch`).
    `resend_invitation` and `edit_invitation` follow `invite_member` unless `value` names them. A resend delivers through
    `InviteMember`'s delivery, and an app that drops Bast's invitations with `{"invite_member": False,
    "accept_invitation": False}` must not be refused for a resend it never asked for. An edit goes by the rules of Bast's
    `InviteMember`, so an app with rules of its own must not serve it without asking for it. `lookup_invitation` follows
    `accept_invitation` the same way: an app that no longer accepts Bast's invitations does not keep a public reader of
    them (one whose own accept takes Bast's tokens names it `True`)."""
    off = checked_switch(value, where, "organization_actions")
    if not isinstance(value, Mapping):
        return off
    named = cast(Mapping[object, object], value)
    follows = {follower for follower, leader in _FOLLOWS.items() if leader in off and follower not in named}
    return off | follows


def chosen_specs(
    candidates: Iterable[ActionSpec], features: frozenset[str], off: frozenset[str], *, register_user_only: bool = False
) -> list[ActionSpec]:
    """The specs an app with `features` runs, in `candidates` order, without the built-ins `off` (both switches'
    names together) turns off; `register_user_only` (`REGISTER_ORGANIZATION=off` with `organizations` on) serves the
    user-only `register`.
    `ConfigurationError` when an app action and a built-in that is on both run, and the app's action has the
    built-in's action name or its switch name (`register` is also `register_without_organizations`'s), and when an
    override of a `register` built-in is one `REGISTER_ORGANIZATION` sets aside (its hooks would never run)."""
    candidates = list(candidates)
    chosen = [
        spec
        for spec in candidates
        if runs_with(spec, features, register_user_only=register_user_only)
        and (spec.switch is None or spec.switch not in off)
    ]
    if "organizations" in features and "register" not in off:
        _refuse_unserved_register_override(candidates, chosen, register_user_only)
    apps = {spec.name: spec for spec in chosen if spec.switch is None}
    for spec in chosen:
        if spec.switch is None:
            continue
        if (mine := apps.get(spec.name) or apps.get(spec.switch)) is not None:
            raise ConfigurationError(
                f"Action {mine.name!r} ({mine.action_cls.__module__}.{mine.action_cls.__qualname__}) has the name of Bast's built-in "
                f"{spec.switch!r} action, which this app serves: turn Bast's off with "
                f"{(argument := switch_argument(spec.switch))}={{{spec.switch!r}: False}} "
                f"(Bast({argument}=...) or {argument} in config/app.py), "
                "or give yours another name"
            )
    return chosen


def _refuse_unserved_register_override(
    candidates: Sequence[ActionSpec], chosen: Sequence[ActionSpec], register_user_only: bool
) -> None:
    """`ConfigurationError` for an override of the `register` built-in that `REGISTER_ORGANIZATION` does not serve
    (an override of `Register` under `off`, of `RegisterWithoutOrganizations` under `required`): served silently
    in its place, the built-in would run none of the app's hooks and take none of its `Extra`."""
    for spec in candidates:
        if spec.overrides is None or spec.switch != "register" or spec in chosen:
            continue
        builtin = spec.overrides.action_cls.__name__
        served = "RegisterWithoutOrganizations" if register_user_only else "Register"
        setting = "off" if register_user_only else "required"
        cls = spec.action_cls
        raise ConfigurationError(
            f"Action {cls.__module__}.{cls.__qualname__} overrides {builtin}, which this app does not serve: "
            f"REGISTER_ORGANIZATION is {setting!r}, so register is {served}: override {served} instead, or change "
            "REGISTER_ORGANIZATION"
        )


def check_switched_off(
    specs: Sequence[ActionSpec],
    off: frozenset[str],
    *,
    features: frozenset[str],
    settings: Settings,
    app_credential_steps: bool,
    where: str,
    organization_where: str | None = None,
) -> None:
    """`ConfigurationError` when the served `specs`, with `off` turned off, leave nothing that signs anyone in, or
    serve a Bast action whose mail links to an action the app does not serve (a reset link, a verification link, an
    invitation). `where` names the `auth_actions` switch's location; `organization_where` the `organization_actions`
    one's (`where` when not given)."""
    names = {spec.name for spec in specs}
    builtins = {spec.switch for spec in specs if spec.switch is not None}
    if "login" in off and "login" not in names and not app_credential_steps and "views" not in features:
        raise ConfigurationError(
            f"{where}: turns Bast's login off, and nothing else signs anyone in: define your own `login` action, "
            "give Bast(credential_steps=[...]) a step of your own, turn on 'views' (its sign-in form), or keep login on"
        )
    if "reset_password" in off and "request_password_reset" in builtins and "reset_password" not in names:
        raise ConfigurationError(
            f"{where}: turns Bast's reset_password off but serves Bast's request_password_reset, whose mails link to "
            "it: turn request_password_reset off too, or define your own `reset_password` action"
        )
    mailers = [name for name in _VERIFICATION_MAILERS if name in builtins]
    if "confirm_email" in off and settings.email_verification != "off" and "confirm_email" not in names and mailers:
        shown = ", ".join(mailers)
        raise ConfigurationError(
            f"{where}: turns Bast's confirm_email off, but EMAIL_VERIFICATION is {settings.email_verification!r} and "
            f"Bast's {shown} mail links to it, an action this app does not serve: turn {shown} off too, define your "
            "own `confirm_email` action, or set EMAIL_VERIFICATION=off"
        )
    mailing = [name for name in ("invite_member", "resend_invitation") if name in builtins]
    if "accept_invitation" in off and mailing and "accept_invitation" not in names:
        shown = " and ".join(mailing)
        raise ConfigurationError(
            f"{organization_where or where}: turns Bast's accept_invitation off but serves Bast's {shown}, whose mails link to it: "
            f"turn {shown} off too, or define your own `accept_invitation` action"
        )
    if "invite_member" in off and "accept_invitation" in builtins:
        logger.warning(
            "%s: organization_actions turns Bast's invite_member off but Bast's accept_invitation is still served, so "
            "invitations already issued can still be accepted until they expire: turn accept_invitation off too to "
            "drop Bast's invitation flow",
            organization_where or where,
        )
