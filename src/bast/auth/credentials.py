"""An app's own credential steps (`Bast(credential_steps=...)`): which user a request's credential stands for.

An app that signs callers in with its own tokens (opaque session tokens in a table of its own, say) gives Bast
one or more `CredentialStep`s. Each looks at the request's headers and answers a `Credential` (a user id, and
optionally the credential's own id), None ("not mine"), or raises (`Unauthenticated`, or any `BastError`
subclass of the app's, such as an expired session's own code). Bast does the rest, as for its own access
tokens: the account must exist and be active; with `organizations`, the user must be a member of the
organization the request names, and acts with that membership's role; without it, with their app-wide roles.
A step never gives roles or an organization, so it cannot let a caller past a policy or out of a tenant.

`BUILTIN_CREDENTIALS` in the list stands for Bast's own step (access tokens and API keys); leave it out to
turn both off at every door. The steps run on every door that resolves a caller from headers (REST, GraphQL,
the MCP tool door behind personal MCP tokens, the realtime WebSocket), in order, inside the doors' one
read-only caller lookup: a step may query the database, never write to it.
"""

import inspect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, final

from bast.doors import API_KEY_HEADER
from bast.errors import ConfigurationError, Unauthenticated
from bast.hooks import Caller, CallerStep, get_hooks

if TYPE_CHECKING:
    from bast.actions import ActionSpec

__all__ = ["BUILTIN_CREDENTIALS", "AppCredentialSteps", "Credential", "CredentialStep", "check_credential_steps"]

_LOOKUP_LABEL: Final = "auth.credentials"


@dataclass(frozen=True)
class Credential:
    """What an app's credential step answers: the user (`user_id`, a `User` row's id) the credential stands
    for, and the credential's own id (`id`), which actions read as `ctx.credential_id` (to end exactly this
    session, say). Give an id that names the credential, never its secret: it is not audited, but it reaches
    the action and its middleware-free code."""

    user_id: int
    id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.user_id, int) or isinstance(self.user_id, bool) or self.user_id < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"Credential.user_id must be a user's id (a positive int), not {self.user_id!r}")
        if self.id is not None and not isinstance(self.id, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"Credential.id must be a str or None, not {type(self.id).__name__}")


class CredentialStep(Protocol):
    """An app's credential step (see the module docstring)."""

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        """The user `headers` (the request's, names in any letter case) stand for; None when the step does not
        recognise the credential (the next step is asked). Raise `Unauthenticated` (or a subclass with a code of
        the app's) for a credential the step recognises and refuses."""
        ...


@final
class _BuiltinCredentials:
    """`BUILTIN_CREDENTIALS`: Bast's own step (access tokens, API keys) in an app's `credential_steps`."""

    def __repr__(self) -> str:
        return "BUILTIN_CREDENTIALS"


BUILTIN_CREDENTIALS: Final = _BuiltinCredentials()
"""Bast's own credential step (`Authorization: Bearer <access token>`, `X-API-Key`), placed in an app's
`credential_steps`. It answers whenever either header is present and refuses a bearer token that is not its
own, so put it after the app's steps."""

def check_credential_steps(steps: Sequence[object]) -> tuple[object, ...]:
    """`steps` as given to `Bast(credential_steps=...)` (which has checked the `auth` feature is on), checked: at
    least one step, each an object with an async `authenticate` or `BUILTIN_CREDENTIALS`, which appears at most
    once."""
    checked = tuple(steps)
    if not checked:
        raise ConfigurationError(
            "credential_steps needs at least one step (give BUILTIN_CREDENTIALS for Bast's own, or turn 'auth' off)"
        )
    if sum(step is BUILTIN_CREDENTIALS for step in checked) > 1:
        raise ConfigurationError("BUILTIN_CREDENTIALS may appear only once in credential_steps")
    for step in checked:
        if step is BUILTIN_CREDENTIALS:
            continue
        if not inspect.iscoroutinefunction(getattr(step, "authenticate", None)):
            raise ConfigurationError(
                f"credential step {type(step).__name__} needs an `async def authenticate(self, headers)` method"
            )
    return checked


class AppCredentialSteps:
    """The `auth` feature's caller step (`bast.hooks.CallerStep`) when the app gives its own `credential_steps`.

    The steps are asked in order; the first `Credential` answers. A user answered becomes a caller in no
    organization, with the credential's id (`Caller.credential_id`): without `organizations` the account is
    checked and the user's app-wide roles loaded here, in one query; with it the organizations step after this
    one (`bast.organizations.request.OrganizationRulesStep`, which trusts no earlier check) checks the account
    and the membership, in one query. `BUILTIN_CREDENTIALS` hands the request to Bast's own step (`builtin`).
    No step answering: the caller it was given (anonymous), unless the request carries an `Authorization` or
    `X-API-Key` header no step recognised (`Unauthenticated`, as Bast's own step refuses a token it cannot read).
    """

    def __init__(self, steps: Sequence[object], builtin: CallerStep) -> None:
        self._steps = tuple(steps)
        self._builtin = builtin

    async def resolve(self, spec: "ActionSpec", headers: Mapping[str, str], caller: Caller) -> Caller:
        """The caller (see the class docstring)."""
        from bast.auth.request import lookup

        for step in self._steps:
            if step is BUILTIN_CREDENTIALS:
                if "authorization" in headers or API_KEY_HEADER in headers:
                    return await self._builtin.resolve(spec, headers, caller)  # pyright: ignore[reportArgumentType]  # the doors' Headers
                continue
            async with lookup(_LOOKUP_LABEL):
                credential = await step.authenticate(headers)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
            if credential is None:
                continue
            if not isinstance(credential, Credential):
                raise ConfigurationError(
                    f"credential step {type(step).__name__} answered {type(credential).__name__}: "  # pyright: ignore[reportUnknownArgumentType]
                    "it must answer a bast.auth.Credential or None"
                )
            return await _user_caller(credential)
        if "authorization" in headers or API_KEY_HEADER in headers:
            raise Unauthenticated("Invalid credentials")
        return caller


async def _user_caller(credential: Credential) -> Caller:
    from bast._context import Actor
    from bast.auth.request import _active_user_roles, lookup  # pyright: ignore[reportPrivateUsage]

    user_id = str(credential.user_id)
    if "organizations" in get_hooks().features:
        # Unchecked here: the organizations step (OrganizationRulesStep) checks the account and membership.
        return Caller(Actor(type="user", id=user_id), None, credential_id=credential.id)
    async with lookup(_LOOKUP_LABEL):
        roles = await _active_user_roles(credential.user_id, None)
    return Caller(Actor(type="user", id=user_id, roles=roles), None, credential_id=credential.id)
