"""The Bast application: the ASGI app users run.

    app = Bast(modules=["shop.models", "shop.actions", "shop.policies"])

Building it (in `__init__`, no server and no database connection needed, so the CLI can import
the app for migrations):

1. settings: the given ones, else `get_settings()` (the environment and `.env`).
2. features: the given ones, else `features` in the project's `config/app.py` (none without one:
   a kernel-only app); `config_package` names another package to read (`"myshop.config"`), and is
   where the `jobs` feature reads `config/schedule.py` from. Features given in code without a
   `config_package` read no schedule (no file is imported from the working directory). `bast.modules.resolve` checks them (known names, dependencies, installed
   packages, the settings each module needs); any problem is a `ConfigurationError`, as is
   `mcp_caller_steps` (the MCP door's own caller steps) without `mcp`, and `membership_check` (an
   `async def check(user_id, organization_id, role) -> bool` asked about every active membership a
   caller acts through) without `organizations` or not async, and `password_policy` (the rules a new
   password must meet, see `bast.auth.password_policy`) and `email_policy` (the rules a new account
   address must meet, see `bast.auth.email_policy`) without `auth` or holding a rule that is not
   callable. `middleware` and
   `action_middleware` are read the same way, each independently: the given list (`[]` is none),
   else the same name in the config package's `app.py` (nothing when features were given in code
   without a `config_package`). The settings then become the process-wide settings, and the CORS
   and CSRF settings are checked (`bast.cors`, `bast.csrf`): a bad `CORS_ALLOWED_ORIGINS` or
   `CSRF_TRUSTED_ORIGINS` entry is a `ConfigurationError` before anything is imported.
3. The enabled modules' packages are imported (`bast.auth` registers the built-in account models,
   actions and policies), then every module in `modules`; a package is imported with all its
   submodules. Importing registers models, actions, policies and event handlers.
4. With `database`: the model registry is configured for the features (each enabled model's
   table built, with an organization column only with `organizations`; relations mapped) and CRUD
   actions are generated for every model with `Meta.expose`. With `public_ids` (given, else in
   `config/app.py`) every model has that field as its public id (`bast.models.ids`), and the app needs a
   usable APP_KEY and `cryptography` to seal their list cursors. Without `database` no model may be
   declared (`ConfigurationError` naming the feature) and nothing touches a database.
5. `specs` is what the app exposes: **every imported action that is not `internal`** (ruling R15)
   and whose `requires` features are all on, each guarded by its registered policy (one
   `ConfigurationError` lists every policy missing). With `auth`, the built-in auth actions
   `auth_actions` turns off (`Bast.auth_actions_off`) and the organization actions `organization_actions`
   turns off (`Bast.organization_actions_off`; `bast.auth.switch`) are left out, and an app
   action with a built-in's name is refused while that built-in is on.
6. The doors are generated from `specs` (a name or route clash is a `ConfigurationError`), the
   enabled modules install themselves (the database engine, which connects on first use, and the
   pipeline hooks of `bast.hooks`: sessions, records, caller steps, the audit log, the mail
   handler), and the routes are mounted: REST under `/api` (see `bast.rest`), GraphQL at
   `POST /graphql` (see `bast.graphql`), `GET /health`, and the routes modules add outside the
   action pipeline (`Hooks.routes`: the storage feature's signed links, the MCP door at `/mcp`).
   `doors` (given, else in `config/app.py`, read like `middleware`; default both) says which of the
   action doors, `"rest"` and `"graphql"`, are served (`Bast.doors`, checked by
   `bast.doors.checked_doors` before anything is imported): a door turned off has none of its
   routes, only a closed door over its paths, so they are the app's plain 404 (`/api/...` a `not_found`, never a 405 or 401), and the GraphQL
   door off takes the subscriptions WebSocket at `/graphql` with it. The schema is still built (and its
   names checked). `/health` is always served; `mcp`, `storage` and `realtime` follow their features.
   `Bast.served_doors` is every door served, the names `Middleware(doors=...)` takes.
   The request middleware (see `bast.middleware`) is checked and built now, so a failing
   constructor raises here: the app's own inside Starlette's server-error handling, outside
   routing; the features' (`Hooks.middleware`) outside that, around the whole app. The first listed
   is the outermost, and the features' are outside the app's (`Bast.middleware`). With none, the
   app is served exactly as without the middleware API. The action middleware is checked before
   anything is imported; the installed hooks' `action_middleware` becomes the features' then the
   app's, run by every door around each action it runs. With CORS on (`CORS_ALLOWED_ORIGINS` set),
   `bast.cors.CorsLayer` is the first feature middleware, so the outermost of all: it answers
   preflights (which reach no other middleware) and adds the CORS headers to every response, errors
   included, on every door but `/mcp`. With it off there is no CORS entry. The cross-site guard
   (`bast.csrf.CrossSiteGuard`, on unless `CSRF_PROTECTION=false`) is the last, innermost, feature
   middleware, after the modules' own (so observability measures a refusal and gives it a request
   id) and outside the app's, scoped with `doors=` to the REST, GraphQL and storage doors the app
   serves (no guard when it serves none of them): it refuses state-changing requests a browser marks as sent from another site, before
   any action runs. `/mcp` (its own Origin check), `/health` and routes outside the doors are not
   guarded. A refusal still gets CORS headers for an allowed origin.

On startup the modules' lifespans (`Hooks.lifespans`) are entered; on shutdown they are exited (last
first), then the modules' shutdown callbacks run (last registered first), then the database
engine's connections (if any) are closed.
"""

import importlib
import inspect
import logging
import os
import pkgutil
import sys
from collections.abc import AsyncGenerator, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Final, cast

import strawberry
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware as StarletteMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from bast import actions, policies
from bast._client import ClientAddresses
from bast._context import finish_left_behind
from bast._redaction import DEFAULT_AUDIT_REDACTION, AuditPrivacy, RedactionMode
from bast.actions import ActionSpec, ensure_input_complete, runs_with
from bast._after_actions import AfterAction
from bast._after_actions import after_actions as _after_actions
from bast.serialization import renderer_of
from bast.body_limit import RequestBodyLimit, body_limits
from bast.config import (
    find_auth_actions,
    find_after_actions,
    find_doors,
    find_error_report_hook,
    find_features,
    find_middleware,
    find_organization_actions,
    find_public_ids,
)
from bast.cors import CorsLayer, cors_config
from bast.csrf import CrossSiteGuard, CsrfConfig, csrf_config
from bast.doors import ACTION_DOORS, checked_doors, served
from bast.errors import ConfigurationError, TooLarge
from bast.graphql import PATH as GRAPHQL_PATH
from bast.graphql import GraphQLApp, build_schema, uploads_served
from bast.hooks import CallerStep, MembershipCheck
from bast.middleware import Middleware, request_middleware, wrap
from bast.middleware import action_middleware as _action_middleware
from bast.modules import import_packages, install_modules, resolve
from bast.rest import PREFIX as REST_PREFIX
from bast.rest import build_routes, http_exception_handler, json_response, too_large_handler, unhandled_exception_handler
from bast.settings import Settings, configure_settings, get_settings

if TYPE_CHECKING:
    from bast.auth.credentials import BuiltinCredentials, CredentialStep
    from bast.auth.email_policy import EmailRule
    from bast.auth.password_policy import PasswordValidator
    from bast.database.engine import Database
    from bast.error_reports.reporter import ErrorReportHook
    from bast.models.base import Model


logger = logging.getLogger("bast")


def _configured_features(modules: Sequence[str], config_package: str = "config") -> tuple[str, ...]:
    """The features of `<config_package>/app.py`; an app with its own modules but no such file is
    warned that every feature is off (it is usually started from the wrong directory)."""
    features = find_features(config_package)
    if features is not None:
        return features
    if modules:
        logger.warning(
            "No config/app.py found (searched %s and sys.path): every feature is off. "
            "Start the app from the project directory, or pass features=[...] to Bast().",
            os.getcwd(),
        )
    return ()


def _checked_model_extensions(
    given: "Mapping[type[Model], type[Model] | Sequence[type[Model]]] | None", features: frozenset[str]
) -> "dict[type[Model], tuple[type[Model], ...]]":
    """`given` as each target's abstract models in a tuple; `ConfigurationError` for a key that is not `User`,
    `Organization`, `Membership` or `Invitation` (or one whose feature is off), a value that is not an abstract model, a
    model attached twice to one target, or an app without the `database` feature."""
    if not given:
        return {}
    if "database" not in features:
        raise ConfigurationError("model_extensions adds columns to tables: it needs the 'database' feature")
    from bast.auth.models import User
    from bast.models.base import Model, is_abstract
    from bast.organizations.models import Invitation, Membership, Organization

    targets: dict[type[Model], str] = {
        User: "auth",
        Organization: "organizations",
        Membership: "organizations",
        Invitation: "organizations",
    }
    checked: dict[type[Model], tuple[type[Model], ...]] = {}
    for key, value in given.items():
        if not any(key is target for target in targets):
            raise ConfigurationError(
                f"model_extensions: {key!r} is not a model Bast lets an app extend; "
                "extend User, Organization, Membership or Invitation"
            )
        needed = targets[key]
        if needed not in features:
            raise ConfigurationError(
                f"model_extensions: {key.__name__} needs the {needed!r} feature, which is off"
            )
        values: list[object] = list(value) if isinstance(value, Sequence) and not isinstance(value, str) else [value]
        for each in values:
            if not (isinstance(each, type) and issubclass(each, Model) and is_abstract(each)):
                raise ConfigurationError(
                    f"model_extensions[{key.__name__}]: {each!r} is not an abstract model; "
                    "declare it as class X(Model, abstract=True)"
                )
        models = cast("list[type[Model]]", values)
        for index, each in enumerate(models):
            if each in models[:index]:
                raise ConfigurationError(f"model_extensions[{key.__name__}]: {each.__name__} is attached twice")
        checked[key] = tuple(models)
    return checked


def _checked_membership_check(check: MembershipCheck | None, features: frozenset[str]) -> MembershipCheck | None:
    """`check`, if the app may have it: it needs `organizations` and must be async (a function or a callable
    object whose `__call__` is); `ConfigurationError` otherwise."""
    if check is None:
        return None
    if "organizations" not in features:
        raise ConfigurationError("membership_check needs the 'organizations' feature: it checks memberships")
    if not (inspect.iscoroutinefunction(check) or inspect.iscoroutinefunction(getattr(check, "__call__", None))):
        raise ConfigurationError("membership_check must be an async function: async def check(user_id, organization_id, role)")
    return check


def _checked_rules[Rule](
    name: str, rules: Iterable[Rule] | None, features: frozenset[str], checks: str, example: str, shape: str
) -> tuple[Rule, ...] | None:
    """`rules` as a tuple, if the app may have them: they need `auth`, and every rule must be a callable that is not a
    class (`example`, never the class itself); `ConfigurationError` otherwise. `[]` is a policy of no rules."""
    if rules is None:
        return None
    if "auth" not in features:
        raise ConfigurationError(f"{name} needs the 'auth' feature: it checks {checks}")
    checked = tuple(rules)
    for index, rule in enumerate(checked):
        if inspect.isclass(rule):
            raise ConfigurationError(f"{name}[{index}] is a class: pass an instance, such as {example}")
        if not callable(rule):
            raise ConfigurationError(f"{name}[{index}] is not callable: a rule is {shape}")
    return checked


def _checked_password_policy(
    policy: "Iterable[PasswordValidator] | None", features: frozenset[str]
) -> "tuple[PasswordValidator, ...] | None":
    """`policy` as a tuple, if the app may have it (see `_checked_rules`)."""
    return _checked_rules(
        "password_policy", policy, features, "the passwords accounts set", "MinimumLength(12)",
        "rule(password, user) -> entry, message or None",
    )


AUDIT_HASH_LABEL: Final = b"bast.audit.redaction"
"""The label `audit_redaction`'s `hash` key is derived from APP_KEY with (never APP_KEY itself)."""


def _checked_audit_privacy(
    redaction: "Mapping[str, RedactionMode] | None", features: frozenset[str], settings: Settings
) -> AuditPrivacy:
    """What the audit logs keep of personal data: `redaction` (None: `DEFAULT_AUDIT_REDACTION`) and the
    `AUDIT_CLIENT_ADDRESS` and `AUDIT_USER_AGENT` settings. `ConfigurationError` for a mapping without the `audit`
    feature, a bad key or mode, and a `hash` without a usable APP_KEY."""
    if redaction is not None and "audit" not in features:
        raise ConfigurationError("audit_redaction needs the 'audit' feature: it says what the audit logs keep")
    keys = DEFAULT_AUDIT_REDACTION if redaction is None else redaction
    hash_key: bytes | None = None
    if "hash" in keys.values():
        from bast.keys import key_from

        secret = None if settings.app_key is None else settings.app_key.get_secret_value()
        try:
            hash_key = None if secret is None else key_from(secret, AUDIT_HASH_LABEL)
        except ValueError:
            hash_key = None
        if hash_key is None:
            raise ConfigurationError("audit_redaction's 'hash' needs APP_KEY (at least 32 bytes): the digests are keyed by it")
    try:
        return AuditPrivacy(
            keys=keys,
            client_address=settings.audit_client_address,
            user_agent=settings.audit_user_agent,
            hash_key=hash_key,
        )
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from None


def _checked_email_policy(
    policy: "Iterable[EmailRule] | None", features: frozenset[str]
) -> "tuple[EmailRule, ...] | None":
    """`policy` as a tuple, if the app may have it (see `_checked_rules`)."""
    return _checked_rules(
        "email_policy", policy, features, "the addresses accounts are given", "DefaultAddress()",
        "rule(address) -> message or None",
    )


class Bast:
    """The ASGI application serving every registered action (see the module docstring)."""

    settings: Settings
    features: frozenset[str]
    """The feature modules this app has on."""
    specs: tuple[ActionSpec, ...]
    """Every action this app serves, collected once at build; each door is generated from these."""
    graphql_schema: strawberry.Schema
    """The GraphQL schema built from `specs`, served at `POST /graphql` (read it; never replace it:
    the route keeps the one built here)."""
    mcp_caller_steps: tuple[CallerStep, ...] | None
    """The caller steps the MCP door runs instead of its own (the personal token step, then the REST steps);
    None: its own. With `organizations`, REST's organization rules still run after them."""
    public_ids: str | None
    """The field every model has as its public id (`config/app.py`'s `public_ids`, or `Bast(public_ids=...)`):
    clients see it as `id` and never a primary key (`bast.models.ids`). None: each model's own `Meta.public_id`."""
    model_extensions: "dict[type[Model], tuple[type[Model], ...]]"
    """The abstract models the app attached to Bast's own `User`, `Organization`, `Membership` and `Invitation`
    (`Bast(model_extensions=...)`), as checked: each target's models as a tuple, in order. Empty when none."""
    membership_check: MembershipCheck | None
    """The app's membership check (`Bast(membership_check=...)`, see `bast.organizations.request.allowed_role`);
    None: a member acts while their membership is active."""
    password_policy: "tuple[PasswordValidator, ...] | None"
    """The app's password rules (`Bast(password_policy=...)`, see `bast.auth.password_policy`); None: the default,
    `[MinimumLength(12)]`."""
    email_policy: "tuple[EmailRule, ...] | None"
    """The app's address rules (`Bast(email_policy=...)`, see `bast.auth.email_policy`); None: the default,
    `[DefaultAddress()]`."""
    audit_privacy: AuditPrivacy
    """What the audit logs keep of personal data (`Bast(audit_redaction=...)`, `AUDIT_CLIENT_ADDRESS`,
    `AUDIT_USER_AGENT`), as checked; installed as `Hooks.audit_privacy`."""
    credential_steps: "tuple[CredentialStep | BuiltinCredentials, ...] | None"
    """The app's own credential steps (`bast.auth.CredentialStep`, and `BUILTIN_CREDENTIALS` where Bast's own
    step runs), as given and checked; None: Bast's own step alone."""
    csrf_config: CsrfConfig | None
    """The cross-site guard's rules (`bast.csrf`); None with `CSRF_PROTECTION=false`. The page door (`views`)
    applies them to page posts too."""
    page_specs: tuple[ActionSpec, ...] = ()
    """The actions only the page door runs (the `views` feature's cookie sign-in: `sign_in`, `sign_out`, ...),
    which no other door serves; set by the `views` feature, read by `rate_limits`."""
    config_package: str | None
    """The package `config/schedule.py` is read from (with the `jobs` feature): the one the features
    came from, or the one given; None when the features were given in code without one, and then
    no schedule is read."""
    doors: frozenset[str]
    """The action doors this app serves (`bast.doors.ACTION_DOORS`: "rest", "graphql"): `Bast(doors=...)`, else `doors`
    in `config/app.py`, else both. A door turned off has none of its routes, only a closed door over its paths: the app's plain 404."""
    auth_actions_off: frozenset[str]
    """Bast's built-in auth actions this app turns off (`bast.auth.switch.AUTH_ACTIONS` names): `Bast(auth_actions=...)`,
    else `auth_actions` in `config/app.py`, else none. A turned-off action is in no door; users, sessions and token
    verification stay, and the app may serve its own action under the name."""
    organization_actions_off: frozenset[str]
    """Bast's built-in organization actions this app turns off (`bast.auth.switch.ORGANIZATION_ACTIONS` names):
    `Bast(organization_actions=...)`, else `organization_actions` in `config/app.py`, else none. Like `auth_actions_off`."""
    register_user_only: bool
    """`REGISTER_ORGANIZATION=off` with `organizations` on: `register` is the user-only `RegisterWithoutOrganizations`
    (decided when the app is built; the pipeline reads it from the app's hooks, never the process settings)."""
    served_doors: frozenset[str]
    """Every door this app serves (`bast.middleware.DOORS`, the names `Middleware(doors=...)` takes): its action doors,
    `health` always, and `mcp`, `storage` and `realtime` with their features."""
    middleware: tuple[Middleware, ...]
    """The request middleware, outermost first: the features' (`Hooks.middleware`: CORS first when on, then the
    modules' own, then the cross-site guard unless `CSRF_PROTECTION=false`), then the app's."""

    def __init__(
        self,
        *,
        modules: Sequence[str] = (),
        features: Iterable[str] | None = None,
        settings: Settings | None = None,
        config_package: str | None = None,
        middleware: Iterable[object] | None = None,
        action_middleware: Iterable[object] | None = None,
        after_actions: Iterable[AfterAction] | None = None,
        mcp_caller_steps: Sequence[CallerStep] | None = None,
        credential_steps: "Sequence[CredentialStep | BuiltinCredentials] | None" = None,
        public_ids: str | None = None,
        model_extensions: "Mapping[type[Model], type[Model] | Sequence[type[Model]]] | None" = None,
        membership_check: MembershipCheck | None = None,
        doors: Sequence[str] | AbstractSet[str] | None = None,
        auth_actions: bool | Mapping[str, bool] | None = None,
        organization_actions: bool | Mapping[str, bool] | None = None,
        password_policy: "Iterable[PasswordValidator] | None" = None,
        email_policy: "Iterable[EmailRule] | None" = None,
        audit_redaction: "Mapping[str, RedactionMode] | None" = None,
        error_report_hook: "ErrorReportHook | None" = None,
    ) -> None:
        self.settings = settings if settings is not None else get_settings()
        self.modules = tuple(modules)
        if features is None:
            self.config_package = config_package or "config"
            features = _configured_features(modules, self.config_package)
        else:
            self.config_package = config_package
        self.features = resolve(features, self.settings)
        if mcp_caller_steps is not None and "mcp" not in self.features:
            raise ConfigurationError("mcp_caller_steps needs the 'mcp' feature")
        self.mcp_caller_steps = None if mcp_caller_steps is None else tuple(mcp_caller_steps)
        if credential_steps is None:
            self.credential_steps = None
        elif "auth" not in self.features:  # checked first: without `auth` its package's extras may be missing
            raise ConfigurationError("credential_steps needs the 'auth' feature: its users are who a step signs in")
        else:
            from bast.auth.credentials import check_credential_steps

            self.credential_steps = check_credential_steps(credential_steps)
        # `credential_refusal()` in a policy names the checked actor's mark: tracked only when a step can keep one.
        policies.track_checked_actors(any(getattr(step, "refusal_is_anonymous", False) is True for step in self.credential_steps or ()))
        self.membership_check = _checked_membership_check(membership_check, self.features)
        self.password_policy = _checked_password_policy(password_policy, self.features)
        self.email_policy = _checked_email_policy(email_policy, self.features)
        self.audit_privacy = _checked_audit_privacy(audit_redaction, self.features, self.settings)
        if (middleware is None or action_middleware is None) and self.config_package is not None:
            configured, configured_action = find_middleware(self.config_package)
            middleware = configured if middleware is None else middleware
            action_middleware = configured_action if action_middleware is None else action_middleware
        # Read like `middleware`: the argument, else the config package's `app.py`, else both action doors.
        if doors is not None:
            self.doors = checked_doors(doors, "Bast(doors=...)")
        elif self.config_package is not None and (configured_doors := find_doors(self.config_package)) is not None:
            self.doors = checked_doors(configured_doors, f"{self.config_package.replace('.', '/')}/app.py")
        else:
            self.doors = frozenset(ACTION_DOORS)
        served_doors = self.served_doors = _served_doors(self.features, self.doors)
        # Read like `doors`; checked (`bast.auth.switch`) once the packages are imported, as it needs `auth`'s.
        switch: object = auth_actions
        switch_where = "Bast(auth_actions=...)"
        if switch is None and self.config_package is not None:
            switch = find_auth_actions(self.config_package)
            switch_where = f"{self.config_package.replace('.', '/')}/app.py"
        if switch is not None and "auth" not in self.features:  # checked first: without `auth` its extras may be missing
            raise ConfigurationError("auth_actions turns Bast's built-in auth actions on or off: it needs the 'auth' feature")
        org_switch: object = organization_actions
        org_switch_where = "Bast(organization_actions=...)"
        if org_switch is None and self.config_package is not None:
            org_switch = find_organization_actions(self.config_package)
            org_switch_where = f"{self.config_package.replace('.', '/')}/app.py"
        if org_switch is not None and "organizations" not in self.features:
            raise ConfigurationError(
                "organization_actions turns Bast's built-in organization actions on or off: it needs the "
                "'organizations' feature"
            )
        app_middleware = request_middleware(middleware or (), served_doors)
        self._action_entries = _action_middleware(action_middleware or ())
        # Read like `middleware`: the argument, else the config package's `app.py`, else none.
        configured_after: object = after_actions
        if configured_after is None and self.config_package is not None:
            configured_after = find_after_actions(self.config_package)
        self.after_actions = _after_actions(configured_after or (), self.features)
        from bast.error_reports.handler import attach, build_error_reports, checked_hook, close_on_shutdown

        # Read like `middleware` too, and checked even with no reporter on (a developer's machine has no DSN).
        report_hook: object = error_report_hook
        if report_hook is None and self.config_package is not None:
            report_hook = find_error_report_hook(self.config_package)
        checked_report_hook = checked_hook(report_hook)
        configure_settings(self.settings)
        cors = cors_config(self.settings)  # a bad CORS_ALLOWED_ORIGINS entry fails here, before any import
        csrf = csrf_config(self.settings, cors)  # and a bad CSRF_TRUSTED_ORIGINS entry
        self.csrf_config = csrf
        body_default, body_ceiling = body_limits(self.settings, self.features)  # and a bad REQUEST_*_MAX_BYTES
        self._database: Database | None = None

        import_packages(self.features)
        for name in modules:
            _import_tree(name)
        if public_ids is None and self.config_package is not None:
            public_ids = find_public_ids(self.config_package)
        self.public_ids = public_ids
        self.model_extensions = _checked_model_extensions(model_extensions, self.features)
        if "database" in self.features:
            _configure_models(
                self.features,
                public_ids,
                self.model_extensions,
                self.settings.organization_owners if "organizations" in self.features else "many",
            )
        elif public_ids is not None:
            raise ConfigurationError("public_ids names a field of every model: it needs the 'database' feature")
        else:
            _refuse_models()

        if "auth" in self.features:
            from bast.auth.switch import checked_auth_actions, checked_organization_actions, chosen_specs

            self.auth_actions_off = checked_auth_actions(switch, switch_where)
            self.organization_actions_off = checked_organization_actions(org_switch, org_switch_where)
            self.register_user_only = (
                "organizations" in self.features and self.settings.register_organization == "off"
            )
            runnable = chosen_specs(
                actions.candidates(),
                self.features,
                self.auth_actions_off | self.organization_actions_off,
                register_user_only=self.register_user_only,
            )
        else:  # no built-in auth action runs, so an app action that took one's name is simply the app's
            self.register_user_only = False
            self.auth_actions_off = frozenset()
            self.organization_actions_off = frozenset()
            runnable = [spec for spec in actions.candidates() if runs_with(spec, self.features)]
        if "auth" in self.features:
            from bast.auth.lockout import check_lockout

            check_lockout(self.features, self.settings)
        if "organizations" in self.features:
            from bast.organizations.mail_cap import check_caps

            check_caps(self.features, self.settings)
        for spec in runnable:  # a forward reference that never resolves: refused now, not a 500 on every call
            ensure_input_complete(spec)
            renderer_of(spec)  # a return type Pydantic cannot serialize: refused now, naming the action
        if "organizations" in self.features:
            from bast.organizations.across import check_across_organizations

            check_across_organizations(runnable)
        policies.ensure_registered(spec.policy for spec in runnable)
        self.specs = served(runnable)  # `runnable` is chosen for the features (and `REGISTER_ORGANIZATION`) already
        if "auth" in self.features:  # after `specs`: a protection is required only for what the app serves
            from bast.auth.protections import check_protections, served_builtins

            check_protections(self.settings, served_builtins(self.specs), self.features)
        if self.auth_actions_off or self.organization_actions_off:  # only with `auth`
            from bast.auth.credentials import BUILTIN_CREDENTIALS
            from bast.auth.switch import check_switched_off

            check_switched_off(
                self.specs,
                self.auth_actions_off | self.organization_actions_off,
                features=self.features,
                settings=self.settings,
                app_credential_steps=any(step is not BUILTIN_CREDENTIALS for step in self.credential_steps or ()),
                where=switch_where,
                organization_where=org_switch_where,
            )
        # Route and name clashes are configuration errors too, raised before any side effect.
        self.graphql_schema = build_schema(
            self.specs,
            max_depth=self.settings.graphql_max_depth,
            max_root_fields=self.settings.graphql_max_root_fields,
            max_tokens=self.settings.graphql_max_tokens,
            max_selections=self.settings.graphql_max_selections,
            max_overlaps=self.settings.graphql_max_overlaps,
            suggestions=self.settings.debug,
            subscriptions="realtime" in self.features,
            warn_int="graphql" in self.doors,
        )
        routes = self._routes()
        error_reports = build_error_reports(self.settings, checked_report_hook)

        self._hooks = install_modules(self.features, self)
        self._hooks.membership_check = self.membership_check
        self._hooks.register_user_only = self.register_user_only
        self._hooks.password_policy = self.password_policy
        self._hooks.email_policy = self.email_policy
        self._hooks.audit_privacy = self.audit_privacy
        self._hooks.client_addresses = ClientAddresses.from_settings(self.settings)
        if csrf is not None:
            # The cross-site guard covers the doors a browser page could spend ambient trust on (REST, GraphQL,
            # storage's signed links); /mcp has its own Origin check, and /health and routes outside the doors
            # (an OAuth token endpoint, say) are left alone. It is the innermost feature middleware, so the modules'
            # own (observability's request id, span and duration) see a refusal; CORS, outermost, still puts its
            # headers on it. The app's own middleware sits inside it and never sees a refused request.
            # A credential header carries a request past the guard only when a caller step checks it: in an app
            # with none (the kernel alone), a junk bearer token after an approved preflight would otherwise do.
            # Known only now, once the features have installed their caller steps.
            csrf = replace(csrf, exempt_credentials=bool(self._hooks.callers))
            # With none of its doors served (an MCP-only app) there is nothing to guard, and no guard at all.
            guarded = served_doors & _GUARDED_DOORS
            if guarded:
                self._hooks.middleware = (*self._hooks.middleware, Middleware(CrossSiteGuard, doors=guarded, config=csrf))
        if cors is not None:
            # CORS goes first, outermost, so a preflight is answered before any other middleware sees it
            # and every response gets its headers. Observability's request middleware sits inside it, so a
            # preflight gets no request id or span; to count preflights too, this line would have to put
            # CORS after it. No `doors=`: CorsLayer skips /mcp itself, below any root_path, and passes
            # the lifespan through.
            self._hooks.middleware = (Middleware(CorsLayer, config=cors), *self._hooks.middleware)
        feature_middleware = request_middleware(self._hooks.middleware, served_doors)
        self._hooks.action_middleware = (*_action_middleware(self._hooks.action_middleware), *self._action_entries)
        self._hooks.after_actions = self.after_actions
        self.middleware = (*feature_middleware, *app_middleware)
        self._starlette = Starlette(
            routes=[*routes, *self._hooks.routes],
            middleware=[_starlette_middleware(m) for m in app_middleware],
            exception_handlers={
                HTTPException: http_exception_handler,
                TooLarge: too_large_handler,
                Exception: unhandled_exception_handler,
            },
            lifespan=self._lifespan,
        )
        self._starlette.router.redirect_slashes = False
        # Built now, not on the first request, so a middleware constructor that fails raises here.
        self._starlette.middleware_stack = self._starlette.build_middleware_stack()
        asgi: ASGIApp = self._starlette
        for entry in reversed(feature_middleware):  # the last innermost, so the first is the outermost
            asgi = wrap(asgi, entry)
        self._asgi: ASGIApp = asgi
        self._served = False
        # The body cap is outermost, below no middleware at all, so nothing reads a body uncapped: a door
        # (or a door added later) that does nothing gets REQUEST_MAX_BYTES; upload routes allow more.
        self._capped: ASGIApp = RequestBodyLimit(asgi, default=body_default, ceiling=body_ceiling)
        if error_reports is not None:
            self._hooks.error_reports = error_reports
            # Shutdown callbacks run last registered first: this one last, to report what the others log.
            self._hooks.shutdown = (close_on_shutdown, *self._hooks.shutdown)
            attach(root=False)

    @property
    def database(self) -> "Database":
        """The database (the `database` feature); ConfigurationError for an app without it."""
        if self._database is None:
            raise ConfigurationError("This app has no database: add 'database' to features in config/app.py")
        return self._database

    @database.setter
    def database(self, database: "Database") -> None:
        self._database = database

    @property
    def routes(self) -> list[BaseRoute]:
        """Every route the app serves."""
        return self._starlette.routes

    def _routes(self) -> list[BaseRoute]:
        """`/health`, then each action door the app serves (`doors`). A door turned off gets none of its routes (its
        REST routes are not even planned, so a REST-only route clash does not refuse a GraphQL-only app), only a
        closed door over its paths (`_ClosedDoor`, every method): the app's plain 404, so no route a feature adds
        later (a page with path parameters, `/{name}`) can catch `/api/...` or `/graphql`."""
        routes: list[BaseRoute] = [Route("/health", _health, methods=["GET"])]
        if "rest" in self.doors:
            routes.extend(build_routes(self.specs, self.settings))
        else:
            routes.extend(Route(path, _closed_door) for path in (REST_PREFIX, f"{REST_PREFIX}/{{path:path}}"))
        if "graphql" in self.doors:
            graphql_methods = ["GET", "POST"] if self.settings.graphql_ide_enabled else ["POST"]
            uploads = uploads_served(self.specs, self.features)
            routes.append(
                Route(GRAPHQL_PATH, GraphQLApp(self.graphql_schema, self.settings, uploads=uploads), methods=graphql_methods)
            )
        else:
            routes.append(Route(GRAPHQL_PATH, _closed_door))
        return routes

    @asynccontextmanager
    async def _lifespan(self, app: Starlette) -> AsyncGenerator[None]:
        if self._hooks.error_reports is not None:
            from bast.error_reports.handler import serving

            serving()  # the app may have set its logging up since it was built
        if self._database is not None:
            try:
                # SQL Server without RCSI, or its TLS refused: stop here, not per request (`panther run` has
                # already checked, so this is for other servers). An unreachable database does not stop it.
                await self._database.check_server()
            except ConfigurationError:
                await self._database.engine.dispose()
                raise
        try:
            # The modules' lifespans (`Hooks.lifespans`), entered in order and exited last first, before
            # the shutdown callbacks: the MCP door's session manager runs in one.
            async with AsyncExitStack() as lifespans:
                for lifespan in self._hooks.lifespans:
                    await lifespans.enter_async_context(lifespan())
                yield
        finally:
            # Before the callbacks: an entry or a handler a cancelled call left may need the queue or the disks.
            await finish_left_behind()
            for callback in reversed(self._hooks.shutdown):
                try:
                    await callback()
                except Exception:
                    logger.exception("A shutdown callback failed: %s", getattr(callback, "__qualname__", callback))
            if self._database is not None:
                await self._database.engine.dispose()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._served:
            self._served = True
            if self._hooks.error_reports is not None and scope["type"] != "lifespan":
                from bast.error_reports.handler import serving

                serving(refuse=False)  # mounted in another app, or its server runs no lifespan
        try:
            await self._capped(scope, receive, send)
        except Exception as exc:
            if self._hooks.error_reports is not None:
                self._hooks.error_reports.escaped(exc)
            raise


_GUARDED_DOORS: Final = frozenset({"rest", "graphql", "storage"})
"""The doors the cross-site guard (`bast.csrf`) covers, when the app serves them. Not `/mcp` or `/realtime`:
each checks the Origin itself."""


def _served_doors(features: frozenset[str], doors: frozenset[str] = frozenset(ACTION_DOORS)) -> frozenset[str]:
    """The doors (`bast.middleware.DOORS`) an app with `features` and the action `doors` on serves."""
    return frozenset({"health"} | doors | {door for door in ("mcp", "storage", "realtime") if door in features})


def _starlette_middleware(middleware: Middleware) -> StarletteMiddleware:
    """`middleware` as an entry of Starlette's own stack."""
    return StarletteMiddleware(wrap, middleware=middleware)


class _ClosedDoor:
    """The paths of a door the app turns off (`Bast(doors=...)`), with any method: exactly the app's 404 for a path
    it does not serve (an ASGI app, not a function endpoint, so Starlette matches every method, not only GET)."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Reported like any unknown path: no route template for observability's span name and `http.route`.
        scope.pop("route", None)
        raise HTTPException(status_code=404)


_closed_door: Final = _ClosedDoor()


async def _health(request: Request) -> Response:
    return json_response({"status": "ok"})


def _import_tree(name: str) -> None:
    """Import module `name`; for a package, every module in it too (recursively)."""
    module = importlib.import_module(name)
    path: list[str] | None = getattr(module, "__path__", None)
    if path is None:
        return
    for info in pkgutil.walk_packages(path, prefix=f"{name}."):
        importlib.import_module(info.name)


def _configure_models(
    features: frozenset[str],
    public_ids: str | None = None,
    extensions: "Mapping[type[Model], tuple[type[Model], ...]] | None" = None,
    organization_owners: str = "many",
) -> None:
    from bast.crud import generate_crud
    from bast.models import registry

    registry.configure(
        features=features, public_ids=public_ids, extensions=extensions, organization_owners=organization_owners
    )
    if any(model.__bast__.public_id is not None for model in registry.models.values() if model.__bast__.enabled(features)):
        from bast.models.ids import check_cursor_sealing

        check_cursor_sealing()  # their list cursors are sealed: refused now, not at the first page
    for model in list(registry.models.values()):
        if model.__bast__.expose and model.__bast__.enabled(features):
            generate_crud(model)


def _refuse_models() -> None:
    """Without `database`, an app may declare no model (Bast's own aside, which only load with
    their modules): it would fail at its first query instead of now."""
    registry = sys.modules.get("bast.models.registry")
    if registry is None:  # nothing has loaded the model layer, so nothing declared a model
        return
    declared = cast("dict[str, type[Model]]", registry.models)
    for model in declared.values():
        if not _is_framework(model.__module__):
            raise ConfigurationError(
                f"{model.__name__} needs the 'database' feature: add it to features in config/app.py"
            )


def _is_framework(module: str) -> bool:
    return module == "bast" or module.startswith("bast.")
