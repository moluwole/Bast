"""An app's own credential steps (`Bast(credential_steps=...)`): which user a request's credential stands for.

An app that signs callers in with its own tokens (opaque session tokens in a table of its own, say) gives Bast
one or more `CredentialStep`s. Each looks at the request's headers and answers a `Credential` (a user id, the
user's session generation when the credential was issued, and optionally the credential's own id), None ("not
mine"), or raises: `CredentialExpired` (`session_expired`, 401) for a session of the app's that was valid and has
run out, so clients can tell "sign in again" from "never signed in"; `Unauthenticated` for anything else it
refuses; or any `BastError` subclass of the app's with a code of its own. A step that sets
`refusal_is_anonymous = True` has its `Unauthenticated` leave the caller anonymous instead, keeping the refusal
(`Actor.credential_refusal`, `credential_refusal()`): public actions run, and a policy refusing anonymous answers the
kept refusal (`bast.policies.check`). Bast does the rest, exactly as for its
own access tokens: the account must exist, be active and still be in that session generation (so signing out
everywhere, a password change and a password reset end the app's sessions too); with `organizations`, the user
must be a member of the organization the request names, and acts with that membership's role; without it, with
their app-wide roles. A step never gives roles or an organization, so it cannot let a caller past a policy or out
of a tenant.

`BUILTIN_CREDENTIALS` at the end of the list stands for Bast's own step (access tokens and API keys); leave it
out to turn both off at every door. The steps run on every door that resolves a caller from headers (REST,
GraphQL, the MCP tool door behind personal MCP tokens, the realtime WebSocket), in order, inside the doors' one
read-only caller lookup: a step may query the database, never write to it. A credential header sent twice, or
`Authorization` and `X-API-Key` together, is refused before any step runs (`InvalidInput`), as Bast's own step
refuses them.
"""

import inspect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, final

from bast._context import Actor
from bast.doors import API_KEY_HEADER, user_check_deferred
from bast.errors import ConfigurationError, InvalidInput, Unauthenticated, bare_copy
from bast.hooks import Caller, CallerStep, get_hooks

if TYPE_CHECKING:
    from bast.actions import ActionSpec

__all__ = [
    "BUILTIN_CREDENTIALS",
    "AppCredentialSteps",
    "BuiltinCredentials",
    "Credential",
    "CredentialStep",
    "check_credential_steps",
    "credential_refusal",
]

_LOOKUP_LABEL: Final = "auth.credentials"
_GUARDED: Final = frozenset({"authorization", API_KEY_HEADER})


def _is_count(value: object, least: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= least


@dataclass(frozen=True)
class Credential:
    """What an app's credential step answers.

    - `user_id`: the `User` row the credential stands for.
    - `generation`: that user's `session_generation` when the credential was issued (store it with the
      session at sign-in: `user.session_generation or 0`). Bast refuses the credential once the user's
      generation has moved on, so signing out everywhere, changing the password and resetting it end the
      app's sessions as they end Bast's own.
    - `id`: the credential's own id, which actions read as `ctx.credential_id` (to end exactly this session,
      say). Give an id that names the credential, never its secret. It is not audited and not in reprs.
    """

    user_id: int
    generation: int
    id: str | None = None

    def __post_init__(self) -> None:
        if not _is_count(self.user_id, 1):
            raise ConfigurationError(f"Credential.user_id must be a user's id (a positive int), not {self.user_id!r}")
        if not _is_count(self.generation, 0):
            raise ConfigurationError(
                f"Credential.generation must be the user's session_generation (an int, 0 or more), not {self.generation!r}"
            )
        if self.id is not None and not isinstance(self.id, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"Credential.id must be a str or None, not {type(self.id).__name__}")


class CredentialStep(Protocol):
    """An app's credential step (see the module docstring)."""

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        """The user `headers` (the request's, names in any letter case) stand for; None when the step does not
        recognise the credential (the next step is asked). For a credential the step recognises and refuses,
        raise `CredentialExpired` (`session_expired`) when it is the app's own session, once valid, past its
        expiry (only once the credential checked out: never for one the caller may never have held), else
        `Unauthenticated` (or a subclass with a code of the app's).

        A step class may set `refusal_is_anonymous = True` (a bool; checked when the app is built): its
        `Unauthenticated` then leaves the request anonymous, carrying the refusal, instead of refusing it."""
        ...


@final
class BuiltinCredentials:
    """The type of `BUILTIN_CREDENTIALS`, Bast's own step (access tokens, API keys) in an app's
    `credential_steps`. There is one: use the constant."""

    def __repr__(self) -> str:
        return "BUILTIN_CREDENTIALS"


BUILTIN_CREDENTIALS: Final = BuiltinCredentials()
"""Bast's own credential step (`Authorization: Bearer <access token>`, `X-API-Key`), last in an app's
`credential_steps`: it answers whenever either header is present and refuses a bearer token that is not its
own, so no step after it could ever be asked."""


def check_credential_steps(steps: Sequence[object]) -> tuple["CredentialStep | BuiltinCredentials", ...]:
    """`steps` as given to `Bast(credential_steps=...)` (which has checked the `auth` feature is on), checked: at
    least one step, each an object with an async `authenticate`, or `BUILTIN_CREDENTIALS`, once and last."""
    checked = tuple(steps)
    if not checked:
        raise ConfigurationError(
            "credential_steps needs at least one step (give BUILTIN_CREDENTIALS for Bast's own, or turn 'auth' off)"
        )
    if sum(step is BUILTIN_CREDENTIALS for step in checked) > 1:
        raise ConfigurationError("BUILTIN_CREDENTIALS may appear only once in credential_steps")
    if BUILTIN_CREDENTIALS in checked[:-1]:
        raise ConfigurationError(
            "BUILTIN_CREDENTIALS must be last in credential_steps: it refuses any bearer token that is not Bast's "
            "own, so no step after it would ever be asked"
        )
    for step in checked:
        if inspect.isclass(step):
            raise ConfigurationError(
                f"credential_steps takes an instance of each step: give {step.__name__}(), not the class"
            )
        if step is not BUILTIN_CREDENTIALS and not inspect.iscoroutinefunction(getattr(step, "authenticate", None)):
            raise ConfigurationError(
                f"credential step {type(step).__name__} needs an `async def authenticate(self, headers)` method"
            )
        flag = getattr(step, "refusal_is_anonymous", False)
        if not isinstance(flag, bool):
            raise ConfigurationError(
                f"credential step {type(step).__name__}: refusal_is_anonymous must be True or False, not {flag!r}"
            )
        if flag:
            from bast.policies import track_checked_actors

            track_checked_actors()  # `credential_refusal()` in a policy names the checked actor's
    return checked  # pyright: ignore[reportReturnType]  # each one checked above


class AppCredentialSteps:
    """The `auth` feature's caller step (`bast.hooks.CallerStep`) when the app gives its own `credential_steps`.

    A credential header sent twice (in any letter case), or `Authorization` with `X-API-Key`, is `InvalidInput`
    before any step runs. Then the steps are asked in order; the first `Credential` answers. The user it names
    is checked as a Bast access token's is: with `organizations`, inside the doors' fold, it is left pending
    (`Caller.pending_user_id`, with the credential's generation) for the organizations step, which checks the
    account and the membership in one query, and the fold refuses it if nothing checks it; elsewhere it is
    checked here. Without `organizations`, the account and the user's app-wide roles are checked and loaded
    here, in one query. The caller carries the credential's id (`Caller.credential_id`).
    A step with `refusal_is_anonymous` that raises `Unauthenticated` ends the chain with an anonymous caller carrying
    the refusal (`Actor.credential_refusal`, a copy with no traceback or chain); no later step is asked.
    `BUILTIN_CREDENTIALS` (last) hands the request to Bast's own step (`builtin`). No step answering: the caller
    it was given (anonymous), unless the request carries an `Authorization` or `X-API-Key` header no step
    recognised (`Unauthenticated`, as Bast's own step refuses a token it cannot read).
    """

    def __init__(self, steps: Sequence["CredentialStep | BuiltinCredentials"], builtin: CallerStep) -> None:
        self._steps = tuple(steps)
        self._builtin = builtin
        self._anonymous = tuple(getattr(step, "refusal_is_anonymous", False) is True for step in self._steps)

    @property
    def includes_builtin(self) -> bool:
        """Bast's own step is among the app's (`BUILTIN_CREDENTIALS`)."""
        return BUILTIN_CREDENTIALS in self._steps

    async def resolve(self, spec: "ActionSpec", headers: Mapping[str, str], caller: Caller) -> Caller:
        """The caller (see the class docstring)."""
        from bast.auth.request import lookup, single_valued

        lowered = single_valued(headers, _GUARDED)
        if "authorization" in lowered and API_KEY_HEADER in lowered:
            raise InvalidInput("Send either an Authorization header or an X-API-Key header, not both")
        for step, anonymous in zip(self._steps, self._anonymous, strict=True):
            if isinstance(step, BuiltinCredentials):
                if lowered.keys() & _GUARDED:
                    return await self._builtin.resolve(spec, headers, caller)  # pyright: ignore[reportArgumentType]  # the doors' Headers
                break  # it is last
            try:
                async with lookup(_LOOKUP_LABEL):
                    credential = await step.authenticate(headers)
            except Unauthenticated as refused:
                if not anonymous:
                    raise
                # Anonymous, keeping the refusal: a policy that refuses anonymous answers it (`bast.policies.check`).
                return Caller(Actor(type="anonymous", id=None, credential_refusal=bare_copy(refused)))
            if credential is None:
                continue
            if not isinstance(credential, Credential):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise ConfigurationError(
                    f"credential step {type(step).__name__} answered {type(credential).__name__}: "
                    "it must answer a bast.auth.Credential or None"
                )
            return await _user_caller(credential)
        if lowered.keys() & _GUARDED:
            raise Unauthenticated("Invalid credentials")
        return caller


async def _user_caller(credential: Credential) -> Caller:
    """The caller `credential` names, checked as a Bast access token's user is (see `AppCredentialSteps`)."""
    from bast.auth.request import _active_user_roles, confirm_user, lookup  # pyright: ignore[reportPrivateUsage]

    actor = Actor(type="user", id=str(credential.user_id))
    if "organizations" in get_hooks().features:
        pending = Caller(
            actor, None, pending_user_id=credential.user_id, pending_generation=credential.generation,
            credential_id=credential.id,
        )
        if user_check_deferred():
            return pending  # the organizations step checks the account, with the membership when it needs one
        return await confirm_user(pending)  # it keeps the credential_id
    async with lookup(_LOOKUP_LABEL):
        roles = await _active_user_roles(credential.user_id, credential.generation)
    return Caller(Actor(type="user", id=actor.id, roles=roles), None, credential_id=credential.id)


def credential_refusal() -> Unauthenticated | None:
    """The refused credential the call runs anonymous with (`Actor.credential_refusal`, kept by a step with
    `refusal_is_anonymous`): in a policy, the checked actor's; elsewhere, the running context's
    (`ctx.credential_refusal`). None with no such refusal, and outside any policy and context."""
    from bast._context import current_context_or_none
    from bast.policies import checked_actor

    actor = checked_actor()
    if actor is None:
        ctx = current_context_or_none()
        actor = None if ctx is None else ctx.actor
    return None if actor is None else actor.credential_refusal
