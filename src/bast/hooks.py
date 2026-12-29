"""The points where feature modules plug into the kernel's pipeline.

The kernel (settings, `Context`, actions, policies, the pipeline and the doors) knows nothing about
databases, accounts, organizations or the audit log. Each of those is a module that installs a
hook here:

- `session`: opens a session and transaction for a context (`database`);
- `records`: loads an action's record parameters (`database`);
- `callers`: turn a request's headers into the caller, run in order by the doors (`auth`, then
  `organizations`);
- `tool_callers`: the caller steps the MCP door runs instead (`mcp`); None means `callers`;
- `tools`: the actions the MCP door offers as tools, among those the app serves (`mcp`);
- `audit`: records what actions did (`audit`);
- `jobs`: the running job's progress reporting (`jobs`);
- `actors`: looking a stored actor reference up again, for who a queued job runs as (`auth`, then
  `organizations` extends it);
- `mail`: the named mailers (`mail`);
- `storage`: the named disks (`storage`);
- `rate_limiter`: checks each action call against its limits (`rate_limits`);
- `views`: the templates, static files and cookie sign-in sessions (`views`);
- `cache`: the named cache stores, the action-result cache and tag invalidation (`cache`);
- `ai`: the named models and their drivers (`ai`);
- `search`: the search backend and language (`search`);
- `routes`: extra routes the app serves outside the action pipeline (no caller steps, no session):
  `storage` mounts its signed-link routes here;
- `lifespans`: async context managers the app's lifespan enters on startup, in order, and exits on
  shutdown, last first (`mcp` runs the MCP SDK's session manager in one);
- `shutdown`: callbacks the app's lifespan awaits on shutdown, last registered first (a module
  that holds a connection closes it there);
- `middleware`: request middleware (`bast.middleware.Middleware`) wrapping the whole app, outside
  its server-error handling and outside the app's own middleware; the first is the outermost;
- `action_middleware`: action middleware (`bast.ActionMiddleware`) around each action a
  door runs, outside the app's own (`Bast(action_middleware=...)`); the first is the outermost;
- `after_actions`: the app's after-action hooks (`Bast(after_actions=...)`, `bast.AfterAction`), run by the
  pipeline once a door's action has succeeded, in order;
- `client_addresses`: the resolver of the client's address behind trusted proxies, built by the app from
  `TRUSTED_PROXIES` and `TRUSTED_PROXY_HEADER` (the kernel's, not a module's);
- `error_reports`: where the app's logged errors are sent, built by the app from its settings (the kernel's too).

A hook left `None` (or no caller steps) means the feature is off: contexts have no session, actions
take no record parameters, every request is anonymous in no organization, nothing is audited.

The installed hooks are process-wide, like the settings: `install(hooks)` replaces them,
`get_hooks()` reads them (an empty `Hooks()` until something is installed). The one request-scoped
state here is the doors' fold's record of pending users (`track_user_checks`, `user_confirmed`).
"""

from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Generator, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import UUID

from bast._client import ClientAddresses
from bast._redaction import AuditPrivacy, audit_inputs, redact_personal, stored_address
from bast._context import ANONYMOUS, Actor, RequestJoin
from bast.errors import BastError, ConfigurationError, NotFound, PolicyDenied, Unauthenticated

if TYPE_CHECKING:
    from starlette.datastructures import Headers
    from starlette.routing import BaseRoute

    from bast._after_actions import AfterAction
    from bast._context import Context, Held
    from bast.actions import ActionSpec
    from bast.actors import ActorRef
    from bast.ai.state import AiRuntime
    from bast.cache.runtime import CacheRuntime
    from bast.error_reports.runtime import ErrorReports
    from bast.mail.mailers import Mailers
    from bast.middleware import ActionMiddleware, Middleware
    from bast.rate_limits.limiter import Limiter
    from bast.realtime.runtime import Realtime
    from bast.search._runtime import SearchRuntime
    from bast.storage.disks import Disks
    from bast.views.runtime import ViewsRuntime


@dataclass(frozen=True)
class Caller:
    """Who a request is from, and which organization it acts in.

    `pending_user_id`: a user whose token is valid but whose account (exists, is active, still in the
    token's session generation, `pending_generation`, which must be given with it) is not checked yet; while it is set, `actor` must not be trusted. Only a step run by the doors' fold
    (`bast.doors.run_caller_steps`, while `bast.doors.user_check_deferred()` is true) may return
    such a caller, leaving the check to a later step so it is done in the same query as that
    step's own lookup (the `auth` step leaves it for the `organizations` step). The fold refuses a
    caller still pending once every step has run (ConfigurationError); everywhere else a step
    returns a checked caller (`pending_user_id` None). The fold also checks, at its end, the account of
    every pending caller built while it ran and not confirmed (`track_user_checks`), so build one only
    for the user the request is from: one built for anyone else is checked too, and can refuse the request.
    """

    actor: Actor = ANONYMOUS
    organization_id: int | None = None
    pending_user_id: int | UUID | str | None = None
    """Who the pending user is, as their access token names them (`bast.auth.access_subject`): the primary key, or
    the public id when the app's User model has one. With a public id the pending caller's `actor.id` is None until
    the account check reads the primary key: key anything read before the check on this, never on `actor.id`."""
    pending_generation: int | None = None
    """The session generation of the pending user's access token (`bast.auth.decode_access_claims`): the
    account check refuses it unless it is the user row's current one (`users.session_generation`). Required
    with `pending_user_id`: a caller step that defers the account check passes the token's generation along,
    or the check could not refuse a token issued before the user was signed out everywhere."""
    pending_session: str | None = None
    """The sign-in the pending user's access token belongs to (its `sid`, `RefreshToken.session_id`): the account
    check also refuses it unless a refresh token of that session is still unrevoked (`Logout` ended it). None: a
    token with no session (issued before the claim, by `issue_access_token` without `session`, or an app's own
    credential), which only its expiry or a sign-out everywhere ends. A caller step that defers the account check
    passes it along with `pending_generation`."""
    credential: str | None = None
    """The name of the credential the caller presented, when it has one worth recording: a personal MCP
    token's name (`bast.mcp.tokens.PersonalTokenStep`). None for every other caller."""
    credential_id: str | None = field(default=None, repr=False)
    """The id of the app's own credential the caller presented (`bast.auth.Credential.id`, from an app's
    `credential_steps`), which the action reads as `Context.credential_id`. Never audited. None otherwise."""

    def __post_init__(self) -> None:
        if self.pending_user_id is not None:
            if self.pending_generation is None:
                raise ConfigurationError(
                    "A Caller with pending_user_id needs pending_generation: the access token's session generation"
                )
            checks = _user_checks.get()
            if checks is not None:  # the doors' fold: it checks this user at its end unless confirmed
                checks.pending.add((self.pending_user_id, self.pending_generation, self.pending_session))


type PendingUser = tuple[int | UUID | str, int, str | None]
"""A pending user as the doors' fold records it: the subject, the token's generation and its session (or None)."""


@dataclass
class UserChecks:
    """The doors' fold's record of pending users (`track_user_checks`): each `(user id, token generation, token
    session)` a `Caller` was built pending for while it ran, and each one an account check passed for
    (`user_confirmed`)."""

    pending: set[PendingUser] = field(default_factory=set[PendingUser])
    confirmed: set[PendingUser] = field(default_factory=set[PendingUser])


_user_checks: ContextVar[UserChecks | None] = ContextVar("bast_user_checks", default=None)


@contextmanager
def track_user_checks() -> Generator[UserChecks]:
    """Record, while open, every pending user built (`Caller.pending_user_id`, wherever it is built: in a caller
    step or in steps a step runs itself) and every confirmation (`user_confirmed`); the doors' fold
    (`bast.doors.run_caller_steps`) checks at its end each one not confirmed. A nested use keeps its own
    record and restores the outer one on exit."""
    checks = UserChecks()
    token = _user_checks.set(checks)
    try:
        yield checks
    finally:
        _user_checks.reset(token)


def user_confirmed(user_id: int | UUID | str, generation: int | None, session: str | None = None) -> None:
    """Record, during the doors' fold (`bast.doors.run_caller_steps`), that the account of `user_id` (a pending
    caller's `pending_user_id`: the primary key or the public id, as the token named the user) was checked
    and may act with an access token of session `generation` and sign-in `session` (`pending_session`, None for a
    token with none). Call it only after a real check of the account against both
    (`bast.auth.request.account_usable`): the built-in checks call it once they pass. Outside a fold it does
    nothing; a pending user the fold did not see confirmed is checked again once every step has run."""
    checks = _user_checks.get()
    if checks is not None and generation is not None:
        checks.confirmed.add((user_id, generation, session))


class CallerDenied(PolicyDenied):
    """PolicyDenied for a caller whose credentials were valid: `actor` is who they are, and `credential` the
    name of the credential they presented when it has one worth recording (`Caller.credential`), for the
    audit entry of the refusal. Neither reaches the client."""

    def __init__(self, message: str, actor: Actor, *, credential: str | None = None) -> None:
        super().__init__(message)
        self.actor = actor
        self.credential = credential


class OrganizationNotFound(NotFound):
    """The organization a caller named is not theirs: it does not exist, they are not a member, or it is not
    their API key's. One answer for all three (404 `organization_not_found`, "Organization not found"), so a client
    cannot learn which organizations exist or who belongs to them. Raised for an organization named by an action
    argument (`Action.organization_argument`), and for the organization header with `ORGANIZATION_REFUSAL=not_found`.

    `actor` and `credential` are `CallerDenied`'s, for the refusal's audit entry (recorded "denied", as a
    `CallerDenied` is); neither reaches the client."""

    code = "organization_not_found"
    default_message = "Organization not found"

    def __init__(self, actor: Actor, *, credential: str | None = None) -> None:
        super().__init__()
        self.actor = actor
        self.credential = credential


_organization_from_argument: ContextVar[bool] = ContextVar("bast_organization_from_argument", default=False)


@contextmanager
def organization_from_argument() -> Generator[None]:
    """Framework-internal (`bast.doors.resolve_caller`): while open, the organization the caller steps read
    from the organization header came from an action argument, so a refusal is `OrganizationNotFound`."""
    token = _organization_from_argument.set(True)
    try:
        yield
    finally:
        _organization_from_argument.reset(token)


def organization_refused(message: str, actor: Actor, hidden: bool, *, credential: str | None = None) -> PolicyDenied | NotFound:
    """The refusal of a caller acting in an organization that is not theirs: `CallerDenied(message)`, or
    `OrganizationNotFound` when `hidden` (`ORGANIZATION_REFUSAL=not_found`) or while the organization came from
    an action argument (`organization_from_argument`). For the caller steps."""
    if hidden or _organization_from_argument.get():
        return OrganizationNotFound(actor, credential=credential)
    return CallerDenied(message, actor, credential=credential)


class CredentialRefused(Unauthenticated):
    """Unauthenticated for a named credential that was found and whose secret matched, but that may not be
    used (its user inactive): `credential` is its name, for the audit entry of the refusal. The client sees only
    the message, the same as for an unknown credential. For one past its expiry, raise
    `bast.errors.CredentialExpired(credential=...)` instead (`session_expired`)."""

    def __init__(self, message: str, credential: str) -> None:
        super().__init__(message)
        self.credential = credential


class CallerStep(Protocol):
    async def resolve(self, spec: "ActionSpec", headers: "Headers", caller: Caller) -> Caller:
        """The caller after this step (steps run in order, each given the previous one's result).

        May raise `Unauthenticated`, `PolicyDenied` (`CallerDenied` when the credentials were
        valid) or `InvalidInput`.

        Pending users (`Caller.pending_user_id`): a step given a pending caller checks the account
        (or passes it on unchanged, if it does not look at users); a step returns a new pending
        caller only while `bast.doors.user_check_deferred()` is true, and otherwise a checked one. A
        pending caller carries the access token's session generation (`pending_generation`; a Caller
        refuses `pending_user_id` without it) and its session (`pending_session`, None for a token without
        `sid`), and the step that checks the account refuses the token unless it is the user's current
        generation and, with a session, that sign-in still has an unrevoked refresh token
        (`bast.auth.request.account_usable`). A step that rebuilds a pending caller passes both along: one
        that drops `pending_session` leaves that token's session unchecked. The doors' fold
        remembers every pending caller built while it runs (`track_user_checks`) and, once every step has
        run, checks the account of any it did not see confirmed (`bast.hooks.user_confirmed`), so a step that drops
        `pending_user_id` cannot skip the check; a step that checks the account itself without calling
        `user_confirmed` costs that one extra account query, and is never skipped.
        """
        ...


class SessionProvider(Protocol):
    def scope(
        self, ctx: "Context", *, read_only: bool, audit_writes: bool, join_request: RequestJoin | None = None
    ) -> AbstractAsyncContextManager[None]:
        """Open a session and transaction for `ctx` and set `ctx.session`; commit on a clean exit,
        roll back on error. `read_only` refuses every write; `audit_writes` records one audit
        entry (through the audit hook) once the transaction has ended, if anything was written.

        With `join_request`, while a `request()` is open and its session is free (no other
        context running on it, and no action has finished on it yet), `ctx` runs on that session
        instead: it begins the transaction if none is open, and on error rolls it back.
        "continue" (the caller lookup) leaves it open on a clean exit; "finish" (the action)
        commits it and ends the request session's joining. "follow_up" (a failed action's follow-up)
        runs on it only while it is between transactions (the action's has just been rolled back),
        in a transaction of its own that it commits: no second connection while the request holds
        one. Otherwise, as without it."""
        ...

    def request(self, *, read_only: bool = False) -> AbstractAsyncContextManager[None]:
        """One session for a REST request: the contexts that join it (`scope`'s `join_request`)
        and the audit entries written after them share its one connection. Closed, its
        connection returned, on exit. `read_only`: the request's action does not mutate, so the
        transaction the caller lookup begins for it may be read-only from its start."""
        ...

    async def release_request(self) -> None:
        """Close the open `request()` session now, returning its connection, if an action has
        finished on it and nothing is running on it (else do nothing). The pipeline calls it once
        the action is audited, before dispatching its events, so an event handler never holds the
        request's connection. The close completes even if the caller is cancelled (the provider
        shields it). A failure to close is logged, not raised."""
        ...

    async def commit(self, ctx: "Context") -> "Held | None":
        """Commit `ctx`'s transaction now (on its own session or the joined request session alike);
        its next statement begins the next transaction, which the context's exit commits or rolls
        back as before. What this committed stays committed if the context later fails. A job's
        chunked loop commits each chunk with it. Returns the cancellation that arrived once the commit had started, if any:
        it was held back until the database answered, and the caller raises it once what follows the commit is done."""
        ...

    async def cancel_safely[T](self, work: Callable[[], Awaitable[T]], *, deadline: float | None = None) -> T:
        """`work()`'s result, with `work` (a write in a context of its own) never cancelled inside the
        database driver: cancelled, it stops at its next safe point, its connection invalidated and its
        transaction rolled back, before the cancel goes on. With `deadline` (event-loop time), none of its
        statements waits on a lock past it: one that would gives up, and none starts after it
        (`TimeoutError`). For the AI usage store's writes (17tnw2btr75)."""
        ...

    def translate_error(self, exc: BaseException) -> BastError | None:
        """The client error `exc` (escaping an action's context) stands for, if it is a database
        error the caller caused (a constraint violation, a rejected value); else None. The
        pipeline raises the result outside its `except` block, chained to nothing: `exc` can hold
        the statement's bound values. Put what operators need on the result instead (`database`).
        The GraphQL door asks it too, of a relation load's error, and keeps only a `Busy`. A result's
        message reaches the client and its `database` the log, so neither may carry a value. It
        should not raise; a door that asks it treats a raise as no translation."""
        ...


class RecordLoader(Protocol):
    async def load(self, spec: "ActionSpec", ids: Mapping[str, Any]) -> dict[str, Any]:
        """The record of each record parameter in `ids` (parameter name -> id: the primary key, or the
        model's public id when it has one), loaded in the current context; one that is not there is NotFound."""
        ...


class OrganizationClaims(Protocol):
    async def primary_key(self, claim: Any) -> int | None:
        """The primary key of the organization a validated organization argument names (`OrganizationRef`'s
        value: a primary key, or a public id), or None when none has it. Read in a lookup of its own."""
        ...


AuditOutcome = Literal["succeeded", "denied", "failed", "unknown"]
"""What became of an audited call. "unknown": it was cancelled while its transaction was being committed and the
database did not answer in time, so its change may be saved or not."""


@dataclass(frozen=True)
class AuditRecord:
    """One audit entry, as the pipeline, the doors and contexts hand it to the audit hook."""

    actor: Actor
    organization_id: int | None
    action: str
    via: str
    record_id: int | None
    inputs: Mapping[str, Any]
    outcome: AuditOutcome
    error: str | None = None
    credential: str | None = None
    """The credential the call came through when it is not the actor itself: a personal MCP token's name."""
    chunks: int | None = None
    """The chunks a job's `ctx.chunks` loop committed in this attempt; None if it never started one."""
    client_address: str | None = field(default=None, repr=False)
    """The caller's address after the trusted proxies (`ctx.client_address`); None for a job or a call with no network caller."""


def audit_record(
    *,
    actor: Actor,
    organization_id: int | None,
    action: str,
    via: str,
    outcome: AuditOutcome,
    inputs: Mapping[str, Any] | None = None,
    record_id: int | None = None,
    error: str | None = None,
    credential: str | None = None,
    chunks: int | None = None,
    client_address: str | None = None,
    spec: "ActionSpec | None" = None,
) -> AuditRecord:
    """One audit entry as every audit sink may see it, following the app's policy (`Hooks.audit_privacy`): secrets
    redacted from `inputs` (secret-like key names; with `spec`, the action's hidden fields and secret-typed inputs),
    then the app's personal-data keys (`Bast(audit_redaction=...)`) removed, masked or hashed, and `client_address`
    kept, shortened to its network or dropped (`AUDIT_CLIENT_ADDRESS`). Every entry Bast builds comes from here; build
    an entry of your own with it too, so it follows the same policy, then hand it to your sink. Pass `inputs` as plain
    JSON (dicts, lists, strings, numbers, booleans, None): the policy reads mappings and lists, so a model or a
    dataclass inside them is not looked into (`model_dump()` it first). The database sink limits the size of each input,
    not how many there are: pass a mapping whose keys a caller chooses under one name (`inputs={"payload": data}`)."""
    privacy = get_hooks().audit_privacy
    return AuditRecord(
        actor=actor,
        organization_id=organization_id,
        action=action,
        via=via,
        record_id=record_id,
        inputs=redact_personal(audit_inputs(inputs or {}, spec), privacy),
        outcome=outcome,
        error=error,
        credential=credential,
        chunks=chunks,
        client_address=stored_address(client_address, privacy.client_address),
    )


class AuditSink(Protocol):
    async def record(self, entry: AuditRecord) -> None:
        """Write `entry` durably (independently of any action's transaction)."""
        ...


class JobRuntime(Protocol):
    """What a running job's context reaches (`Context.progress`, `Context.chunks`); the `jobs`
    feature provides it."""

    async def progress(self, done: int, total: int | None, note: str | None) -> None:
        """Record how far the running job has got."""
        ...

    def chunks[T](self, ctx: "Context", rows: Iterable[T] | AsyncIterable[T], size: int) -> AsyncIterator[list[T]]:
        """`ctx`'s chunked loop over `rows`, `size` rows a batch, each batch committed when the next is
        asked for (see `bast.jobs.chunks`). ConfigurationError outside the running job's own context."""
        ...


class ActorResolver(Protocol):
    """Looks a stored actor reference up again (see `bast.actors`): installed by `auth`, extended by
    `organizations`; a queued job runs as what it returns."""

    async def resolve(self, ref: "ActorRef") -> Actor:
        """The actor `ref` stands for now, with its roles as they are now. Raises `Unauthenticated`
        (the account is gone or inactive, the key is gone) or `PolicyDenied` (no longer a member of
        the organization, or the key belongs to another one)."""
        ...


type MembershipCheck = Callable[[int, int, str], Awaitable[bool]]
"""An app's membership check (`Bast(membership_check=...)`): `await check(user_id, organization_id, role)` for an
active membership, wherever one is resolved; only `True` lets the member act (see
`bast.organizations.request.allowed_role`)."""


@dataclass
class Hooks:
    features: frozenset[str] = frozenset()
    register_user_only: bool = False
    """`REGISTER_ORGANIZATION=off` with `organizations` on, as the app was built: `register` is the user-only one."""
    session: SessionProvider | None = None
    records: RecordLoader | None = None
    organization_claims: OrganizationClaims | None = None
    """Installed by `organizations`: what an organization argument names (`Action.organization_argument`)."""
    callers: tuple[CallerStep, ...] = ()
    tool_callers: tuple[CallerStep, ...] | None = None
    tools: "Mapping[str, ActionSpec]" = field(default_factory=lambda: {})
    """Installed by `mcp`: the marked actions the app serves (`Bast.specs`, so none `auth_actions` or
    `organization_actions` turns off), by tool name."""
    audit: AuditSink | None = None
    jobs: JobRuntime | None = None
    actors: ActorResolver | None = None
    mail: "Mailers | None" = None
    storage: "Disks | None" = None
    rate_limiter: "Limiter | None" = None
    realtime: "Realtime | None" = None
    views: "ViewsRuntime | None" = None
    cache: "CacheRuntime | None" = None
    ai: "AiRuntime | None" = None
    search: "SearchRuntime | None" = None
    routes: tuple["BaseRoute", ...] = ()
    lifespans: tuple[Callable[[], AbstractAsyncContextManager[None]], ...] = ()
    shutdown: tuple[Callable[[], Awaitable[None]], ...] = ()
    middleware: tuple["Middleware", ...] = ()
    action_middleware: tuple["ActionMiddleware", ...] = ()
    after_actions: tuple["AfterAction", ...] = ()
    """The app's after-action hooks (`Bast(after_actions=...)`, see `bast._after_actions`), in order."""
    membership_check: MembershipCheck | None = None
    password_policy: tuple[Callable[[str, object | None], Any], ...] | None = None
    """The app's password rules (`Bast(password_policy=...)`, see `bast.auth.password_policy`); None means the default
    `[MinimumLength(12)]`."""
    email_policy: tuple[Callable[[str], Any], ...] | None = None
    """The app's address rules (`Bast(email_policy=...)`, see `bast.auth.email_policy`); None means the default
    `[DefaultAddress()]`."""
    audit_privacy: AuditPrivacy = field(default_factory=AuditPrivacy)
    """What the audit logs keep of personal data (`Bast(audit_redaction=...)`, `AUDIT_CLIENT_ADDRESS`,
    `AUDIT_USER_AGENT`), set by the app; the default is Bast's (`DEFAULT_AUDIT_REDACTION`, the address's network)."""
    client_addresses: ClientAddresses = field(default_factory=ClientAddresses)
    """Who the client is behind the trusted proxies (`TRUSTED_PROXIES`, `TRUSTED_PROXY_HEADER`), set by the app
    from its settings: the doors, follow-ups and `bast.middleware.client_address` read this one resolver. The
    default trusts no proxy (the peer is the client)."""
    error_reports: "ErrorReports | None" = None
    """Where the app's logged errors go (`bast.error_reports`), set by the app from its settings; None: nowhere."""


_hooks: Hooks = Hooks()


def install(hooks: Hooks) -> None:
    """Make `hooks` the process-wide hooks (replacing whatever was installed)."""
    global _hooks
    _hooks = hooks


def get_hooks() -> Hooks:
    return _hooks
