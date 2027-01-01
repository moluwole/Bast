"""Request context: who is acting, for which organization, in which transaction.

The active context lives in a ContextVar, so each asyncio task (each request)
sees only its own. This isolation is what keeps organizations apart.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator, Awaitable, Generator, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import count
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from anyio import CancelScope

from bast.errors import ConfigurationError, MissingContextError, Unauthenticated
from bast.events import deliveries, dispatch
from bast.subscriptions import publication, queue

# Key under which a session's owning Context is kept in `session.info`, read by the flush checks
# (bast.database.session sets it for an action's own context, `child_context` for a child).
SESSION_CONTEXT_KEY: Final = "bast_context"

# Key in `session.info` that holds the task (`asyncio.current_task()`) in which Bast's own code reads inside a savepoint it
# opened by hand on the session's connection: a statement refused to that task is rolled back to it, and does not finish
# the context (bast.database.rolled_back).
OWN_SAVEPOINT_KEY: Final = "bast_own_savepoint"

USER_AGENT_LENGTH: Final = 256
"""The most characters of a caller's `User-Agent` header kept (`Context.user_agent`, the change log's column)."""


def user_agent_of(headers: Mapping[str, str]) -> str | None:
    """The `User-Agent` header of a door's request (lower-case names), cut to `USER_AGENT_LENGTH`; None when absent
    or empty."""
    value = headers.get("user-agent")
    return value[:USER_AGENT_LENGTH] if value else None

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from bast._missing_organization import MissingOrganization
    from bast.rate_limits.limits import RateLimitResult
    from bast.search.drivers import Entry, EntryKey

_logger = logging.getLogger("bast.cache")
_finishing: "dict[asyncio.Future[Any], str]" = {}
"""Work left to finish in the background once its caller was cancelled, and what it is (kept referenced)."""


def _finished(future: "asyncio.Future[Any]") -> None:
    what = _finishing.pop(future)
    if future.cancelled():
        _logger.error("%s was cut off: the process stopped before it finished", what)
    elif (error := future.exception()) is not None:
        _logger.error("%s failed in the background, after its call was cancelled", what, exc_info=error)


ActorType = Literal["user", "api_key", "agent", "system", "anonymous"]
Via = Literal["rest", "graphql", "tool", "websocket", "internal", "job", "page"]
RequestJoin = Literal["continue", "finish", "follow_up"]
"""How a context joins the REST request's session (see `bast.hooks.SessionProvider.scope`)."""


@dataclass(frozen=True)
class Actor:
    """Who is acting: a user, an API key, an AI agent, a system task or nobody (`type`), its `id`, and
    its `roles`.

    The doors build it from the request's credentials; scripts and jobs use `bast.system(name)`.
    Policies and scopes receive it and ask `has_role`.
    """

    type: ActorType
    id: str | None
    roles: frozenset[str] = frozenset()
    credential_refusal: Unauthenticated | None = field(default=None, compare=False, hash=False, repr=False)
    """For an anonymous actor only: the refusal of the credential the request sent, kept by a credential step that
    opts in (`refusal_is_anonymous`, `bast.auth.CredentialStep`) instead of refusing the request. A policy that
    refuses this actor answers it in place of `PolicyDenied`. None for every other actor. Not compared, hashed or
    shown in reprs."""

    def has_role(self, role: str) -> bool:
        """True if the actor holds `role`. The wildcard `"*"` counts only for system actors, so a
        user or API key that somehow holds `"*"` (e.g. a legacy row) gains nothing from it."""
        return role in self.roles or (self.type == "system" and "*" in self.roles)


ANONYMOUS = Actor(type="anonymous", id=None)


def system(name: str) -> Actor:
    """An actor for system work (scripts, seeds, schedules) named `name`, holding every role.

    Use it with `bast.context(actor=bast.system("seed"), ...)`; audit entries record the name.
    """
    return Actor(type="system", id=name, roles=frozenset({"*"}))


@dataclass
class Context:
    """What an action, job or `bast.context()` block runs in: the `actor`, the organization it acts in
    (`organization_id`), and, with the `database` feature, its database `session`.

    Every `handle(self, ctx, ...)` receives one. Use it to raise events (`emit`) and, in a job, to
    report progress (`progress`) and commit its work a chunk at a time (`chunks`).
    """

    actor: Actor
    organization_id: int | None
    pending_events: list[tuple[str, Any]] = field(default_factory=lambda: [])
    via: Via = "internal"
    label: str = "context"
    features: frozenset[str] = frozenset()
    """The features (modules) the running app has on."""
    credential_id: str | None = field(default=None, repr=False)
    """The id of the credential the call came with, as the app's own credential step gave it
    (`bast.auth.Credential.id`, `Bast(credential_steps=...)`): end exactly this session in a `logout`, say.
    None for every other call (Bast's own access tokens and API keys, jobs, `bast.context()` blocks)."""
    client_address: str | None = field(default=None, repr=False)
    """The caller's address after `TRUSTED_PROXIES`: the peer, or behind a trusted proxy the client it forwarded
    (`TRUSTED_PROXY_HEADER`); the address rate limits count. None with no network caller (jobs, even ones a
    request queued; `bast.context()` blocks; system actors; reports). Personal data: left out of `repr`."""
    user_agent: str | None = field(default=None, repr=False)
    """The caller's `User-Agent` header as the door read it (the WebSocket's handshake), cut to `USER_AGENT_LENGTH`
    characters; None when it sent none or an empty one, and with no network caller, as for `client_address`. The
    change log records it (`bast.change_log`). Personal data: left out of `repr`."""
    rate_limited: "RateLimitResult | None" = field(default=None, repr=False)
    """Set when a door ran this action over a `RateLimit(refuse="pass")` limit (`bast.RateLimitResult`: the
    retry-after and the limit), for the action to answer in its own payload; None within every limit, and for any
    call that is not that door's (internal, a job, a call made from `handle`)."""
    # Framework-internal state, set by the session provider (see `bast.hooks.SessionProvider`).
    read_only: bool = field(default=False, repr=False)
    wrote: bool = field(default=False, repr=False)
    write_refused: bool = field(default=False, repr=False)
    invalidates: set[tuple[str | None, str]] = field(default_factory=lambda: set[tuple[str | None, str]](), repr=False)
    """Cache tags to invalidate once the context commits, as (organization segment, tag); segment None: across
    organizations. Filled by the `cache` feature's write listeners; cleared by each commit that invalidates them."""
    search_changes: "list[Entry | EntryKey]" = field(default_factory=list["Entry | EntryKey"], repr=False)
    """The search entries the context's flushes wrote (an `Entry`) or removed (an `EntryKey`), with an external
    search backend (`memory`): handed to it once they commit (`apply_search_changes`), forgotten by a rollback."""
    published_changes: set[tuple[str, int, str]] = field(default_factory=lambda: set[tuple[str, int, str]](), repr=False)
    """The (model plural, id, event) changes handed to GraphQL subscriptions since the context's last commit: one
    each, at most `bast.subscriptions.CHANGES_PER_COMMIT`."""
    publish_batch: dict[str, Any] | None = field(default=None, repr=False)
    """The commit's GraphQL subscription messages, queued as one event (`bast.subscriptions.queue`); None until
    the first."""
    declared_invalidates: frozenset[tuple[str | None, str]] = field(default=frozenset(), repr=False)
    """The tags the running action declares in `invalidates`, as `invalidates`: invalidated at every commit of
    the context (a job's `chunks` loop commits more than once), never cleared."""
    _session: "AsyncSession | None" = field(default=None, repr=False)
    _serial: int = field(default_factory=count(1).__next__, init=False, repr=False, compare=False)
    """Tells this context from every other of the process, later ones too (an `id` is used again)."""
    statement_timeout: float | None = field(default=None, repr=False)
    """Seconds the database may take over any one statement of the context, where the dialect can stop one
    (`open_context(statement_timeout=...)`); None: no bound."""
    ai_totals: dict[tuple[int, str], int] | None = field(default=None, repr=False)
    """The AI usage totals this context's own model calls committed, in millionths, by (organization key, month):
    kept by `bast.ai.usage_store` for the context's lifetime, so a limit check read in the context's own
    snapshot (MySQL, MariaDB) still sees them (R43). None until its first call: a plain default, so a context
    that never calls a model pays nothing for it."""
    # Framework-internal state, set by the jobs runtime's chunked loop (see `bast.jobs.chunks`).
    chunks_committed: int | None = field(default=None, repr=False)
    """Committed chunks of the running job's `chunks` loop; None if it never started one."""
    # Framework-internal state of a cancellation that arrived once the commit had started (17tnw2bwgrd).
    interrupted: "Held | None" = field(default=None, repr=False)
    """The cancellation held back while committed work is finished: whoever opened the context raises it after."""
    commit_unknown: bool = field(default=False, repr=False)
    """The database did not answer a commit in time: saved or not, nobody knows, and the session is given up."""
    has_follow_ups: bool = field(default=False, repr=False)
    """The error that ends it carries work for after the rollback (`BastError.after_rollback`), so the clean-up of its
    transaction does not wait for a cancelled statement (`bast.database.odbc.without_waiting`)."""
    missing_organization: "MissingOrganization | None" = field(default=None, repr=False)
    """The mark of a door's call that names no organization (`bast._missing_organization`); None for every other
    context."""
    parent: "Context | None" = field(default=None, repr=False)
    """For a child context (`child_context`, an override's `accepted` hook): the action's own context, whose
    transaction it shares; None for every other context."""
    audit_organization_id: int | None = field(default=None, repr=False)
    """The organization the running action's audit entry records when it is not the one the action ran in (a public
    `accept_invitation` whose `accepted` hook wrote in the invitation's organization); None: the action's own."""

    @property
    def credential_refusal(self) -> Unauthenticated | None:
        """The refusal of the credential the call came with, when a credential step that opts in
        (`refusal_is_anonymous`) kept it and the call runs as anonymous (`Actor.credential_refusal`): its `code`
        tells an expired session from one that never was. None otherwise."""
        return self.actor.credential_refusal

    @property
    def session(self) -> "AsyncSession":
        """The context's database session; ConfigurationError when the app has no database."""
        if self._session is None:
            raise ConfigurationError("this needs the 'database' feature")
        return self._session

    @property
    def has_session(self) -> bool:
        """The context has a database session (the app has the `database` feature)."""
        return self._session is not None

    @session.setter
    def session(self, value: "AsyncSession | None") -> None:
        self._session = value

    def emit(self, name: str, payload: Any) -> None:
        """Raise event `name` with `payload`. Handlers run after the action's transaction commits,
        and not at all if it rolls back.

        A handler registered with `on(name, queued=True)` gets the payload encoded now, so a payload
        it cannot carry (see `bast.events.encode_payload`) is a ConfigurationError here, which fails and
        rolls back the action. Queued handlers run as this context's actor, in its organization.

        An event declared as a GraphQL subscription also goes to the realtime broker after the commit; a payload
        that does not fit its declaration is a ConfigurationError, and nothing is queued.
        """
        queued = deliveries(name, payload, self.actor, self.organization_id)
        published = publication(self, name, payload)  # a refusal queues nothing
        self.pending_events.append((name, payload))
        if queued:
            self.pending_events.extend(queued)
        if published is not None:
            queue(self, published)

    async def progress(self, done: int, total: int | None = None, note: str | None = None) -> None:
        """Report how far the running job has got (`done` of `total`, with an optional note).

        Only a job's own context can: anywhere else it is a ConfigurationError."""
        from bast.hooks import get_hooks  # bast.hooks imports this module

        runtime = get_hooks().jobs
        if runtime is None:
            raise ConfigurationError("progress is only available inside a running job")
        await runtime.progress(done, total, note)

    def chunks[T](self, rows: Iterable[T] | AsyncIterable[T], size: int = 500) -> AsyncIterator[list[T]]:
        """Hand a job `rows` in lists of `size`, committing each chunk when the loop asks for the next.

        `async for batch in ctx.chunks(rows, size=500)`: once the job has handled a batch, its
        transaction is committed (everything it wrote so far), the events it emitted are dispatched
        (jobs it queued are queued then), and its status records the rows committed (`done`, with
        `total` = `len(rows)` when `rows` is sized). A retry resumes after the rows committed, so
        `rows` must be the same rows in the same order on every attempt; rows that keep a checkpoint of
        their own (`bast.jobs.chunks.Resumable`) resume from it instead. `rows` is any iterable or
        async iterable; `size` a positive int. Leaving with `break` leaves that batch to the job's
        own commit. If another worker has meanwhile taken the job, the loop raises
        `bast.jobs.DeliveryLost`.

        Only a running job's own context can, only while it is the current context (not inside a
        `bast.context()` the job opened), and only once per attempt; a `size` that is not a positive
        int (a bool included) is refused too: ConfigurationError, for each."""
        from bast.hooks import get_hooks  # bast.hooks imports this module

        runtime = get_hooks().jobs
        if runtime is None:
            raise ConfigurationError("chunks is only available inside a running job")
        return runtime.chunks(self, rows, size)

    def refuse_write(self) -> ConfigurationError:
        """The error for a write attempted in a read-only context (recorded on the context)."""
        self.write_refused = True
        return ConfigurationError(
            "This context is read-only (an action declared `mutates = False`): it cannot insert, update or delete"
        )


_current: ContextVar[Context | None] = ContextVar("bast_context", default=None)


def context_facts(ctx: Context) -> dict[str, str | int]:
    """What a log line or an error event says of `ctx`: its label as `action`, `via`, and the actor's type and id and
    the organization's id where there is one. Plain values, never `ctx` or anything it holds."""
    facts: dict[str, str | int] = {}
    if ctx.label != "context":
        facts["action"] = ctx.label
    facts["via"] = ctx.via
    facts["actor_type"] = ctx.actor.type
    if ctx.actor.id is not None:
        facts["actor_id"] = ctx.actor.id
    if ctx.organization_id is not None:
        facts["organization_id"] = ctx.organization_id
    return facts


_ORIGIN: Final = "__bast_origin__"
_ORIGIN_LINKS: Final = 10
"""How far along an exception's causes `origin_of` looks."""


def _remember_origin(exc: BaseException, ctx: Context, outer: object) -> None:
    """Keep on `exc`, as it leaves `ctx`, which action, door and actor it failed in: whoever logs it does so after the
    context has closed. Only while the app reports its errors, and only the innermost context's facts.

    `outer` is what `ctx` was opened in. An exception that leaves the context it was last on its way through is the same
    failure and keeps its facts; in any other it was raised anew (an app may keep one and raise it again and again)."""
    from bast.hooks import get_hooks  # bast.hooks imports this module

    if get_hooks().error_reports is None:
        return
    known: tuple[int, Mapping[str, str | int]] | None = vars(exc).get(_ORIGIN)
    here = ctx._serial  # pyright: ignore[reportPrivateUsage]
    facts = context_facts(ctx) if known is None or known[0] != here else known[1]
    towards = outer._serial if isinstance(outer, Context) else 0  # pyright: ignore[reportPrivateUsage]
    BaseException.__setattr__(exc, _ORIGIN, (towards, facts))  # past a class's own `__setattr__` (a frozen dataclass)


def origin_of(exc: BaseException) -> Mapping[str, str | int]:
    """The `context_facts` of the context `exc`, or an error it was raised from or while handling, failed in; empty
    when none is known."""
    current: BaseException | None = exc
    for _ in range(_ORIGIN_LINKS):
        if current is None:
            break
        found: tuple[int, Mapping[str, str | int]] | None = vars(current).get(_ORIGIN)
        if found is not None:
            return found[1]
        current = current.__cause__ or current.__context__
    return {}


type SpanIds = tuple[str, str, bool]
"""A trace's id and a span's, in hex, and whether the trace is sampled."""


_SPAN: Final = "__bast_span__"


def remember_span(exc: BaseException, span: SpanIds | None) -> None:
    """Keep on `exc` the ids of the span it failed in: whoever logs it does so after the span has ended. Only while the
    app reports its errors."""
    from bast.hooks import get_hooks  # bast.hooks imports this module

    if span is not None and get_hooks().error_reports is not None:
        BaseException.__setattr__(exc, _SPAN, span)  # past a class's own `__setattr__` (a frozen dataclass)


def take_span(exc: BaseException, here: SpanIds | None) -> SpanIds | None:
    """The span kept on `exc`, or on an error it was raised from or while handling, and forget it; else `here`, the span
    it is logged in. One kept in another trace than `here` is from an earlier failure, and does not count."""
    current: BaseException | None = exc
    for _ in range(_ORIGIN_LINKS):
        if current is None:
            break
        found: SpanIds | None = vars(current).pop(_SPAN, None)
        if found is not None:
            return found if here is None or found[0] == here[0] else here
        current = current.__cause__ or current.__context__
    return here


AFTER_COMMIT_GRACE: Final[float] = 5.0
"""Seconds a cancelled call waits, once its change is saved, for its audit entry and its event handlers together."""


class Held:
    """Framework-internal: a cancellation held back while what follows a commit is finished (`finish`), for
    `AFTER_COMMIT_GRACE` seconds at most. `error` is the cancellation itself: raise that one, for an anyio scope takes
    back only its own. The time goes with it: held again further out, it gets no more."""

    __slots__ = ("error",)

    def __init__(self, error: asyncio.CancelledError) -> None:
        self.error = error.with_traceback(None)
        if not hasattr(error, "bast_until"):
            self.until = asyncio.get_running_loop().time() + AFTER_COMMIT_GRACE

    @property
    def until(self) -> float:
        return cast(Any, self.error).bast_until

    @until.setter
    def until(self, when: float) -> None:
        cast(Any, self.error).bast_until = when

    def committed(self) -> "Held":
        """The wait for the commit is over: the time for what follows starts now, unless a second one came."""
        if self.until:
            self.until = asyncio.get_running_loop().time() + AFTER_COMMIT_GRACE
        return self

    def again(self, error: asyncio.CancelledError) -> None:
        """Another cancellation came: no more waiting."""
        if error.args and not self.error.args:  # an anyio scope's, which knows it by its message
            self.error = error.with_traceback(None)
        self.until = 0.0


async def finish(work: Awaitable[object], held: Held | None = None, *, what: str) -> Held | None:
    """Framework-internal: run `work`, which follows a commit, to its end though the caller is cancelled. Returns the
    cancellation held back (`held`, or one that came meanwhile), which the caller raises once all is finished.

    Past the time a held cancellation waits, or at a second one, `work` is left to finish on its own. An error of
    `work` is raised, unless a cancellation is held: it is then logged, naming `what`, since the cancellation always
    propagates. The wait is shielded from the scope that cancelled: anyio's cancels again on every turn of the loop."""
    task = asyncio.ensure_future(work)
    if held is None:
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as error:
            held = Held(error)
    if held is not None:
        await _wait_held(task, held)
        if not task.done():
            keep_until_done(task, what)
            return held
    try:
        task.result()
    except Exception:
        if held is None:
            raise
        _logger.exception("%s failed after a commit, while the call was being cancelled; the commit stands", what)
    return held


async def _wait_held(task: "asyncio.Future[Any]", held: Held) -> None:
    loop = asyncio.get_running_loop()
    while not task.done() and (left := held.until - loop.time()) > 0:
        try:
            with CancelScope(shield=True):
                await asyncio.wait({task}, timeout=left)
        except asyncio.CancelledError as error:
            held.again(error)


def keep_until_done(task: "asyncio.Future[Any]", what: str) -> None:
    """Framework-internal: hold a reference to work nobody waits for any more, so it is not collected half way, and log
    its error. An app that stops waits for it (`finish_left_behind`)."""
    _finishing[task] = what
    task.add_done_callback(_finished)


async def shielded[T](work: Awaitable[T], *, what: str) -> T:
    """Framework-internal: `asyncio.shield`, for an audit entry above all: a cancellation goes on at once, and `work` is
    left to finish on its own (`keep_until_done`)."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            keep_until_done(task, what)
        raise


async def write_entry(work: Awaitable[object], error: BaseException | None, *, unknown: bool = False, what: str) -> None:
    """Framework-internal: write the audit entry of a call `error` ended (`shielded`). A cancelled call waits for it only as
    long as it has left (`Held`), and one whose commit nobody answered (`unknown`) for `AFTER_COMMIT_GRACE` seconds: the
    database may not answer this either. The entry is then left to finish on its own. An error of `work` is raised."""
    if not unknown and not isinstance(error, asyncio.CancelledError):
        await shielded(work, what=what)
        return
    task = asyncio.ensure_future(work)
    if isinstance(error, asyncio.CancelledError):
        await _wait_held(task, Held(error))
    else:
        try:
            await asyncio.wait({task}, timeout=AFTER_COMMIT_GRACE)
        except asyncio.CancelledError:
            keep_until_done(task, what)
            raise
    if task.done():
        task.result()
    else:
        keep_until_done(task, what)


SHUTDOWN_WAIT: Final[float] = 10.0
"""Seconds an app that stops waits for the work cancelled calls left behind, before it closes what that work uses."""


async def finish_left_behind(timeout: float = SHUTDOWN_WAIT) -> None:
    """Framework-internal: wait for the audit entries, event handlers and the rest that cancelled calls left to finish on
    their own, for `timeout` seconds at most. What is still running then is named in the log: it may be lost."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while running := [task for task in _finishing if task.get_loop() is loop and not task.done()]:
        if (left := end - loop.time()) <= 0:
            for task in running:
                _logger.error("%s was still running %s s after the app began to stop: it may be lost", _finishing[task], timeout)
            return
        await asyncio.wait(running, timeout=left)


def cancelling() -> int:
    """Framework-internal: how many cancellations of the current task are pending."""
    task = asyncio.current_task()
    return 0 if task is None else task.cancelling()


def held_from_outside(ctx: Context, before: int) -> Held | None:
    """Framework-internal: the cancellation held back in `ctx`, unless it was the time limit its opener put on it.
    `asyncio.timeout` takes its own back as it exits; `before` is the task's `cancelling()` count before it."""
    return ctx.interrupted if ctx.interrupted is not None and cancelling() > before else None


_job_context: ContextVar[Context | None] = ContextVar("bast_job_context", default=None)


def job_context() -> Context | None:
    """Framework-internal: the running job's own context (the one the pipeline opened for its run), else None."""
    return _job_context.get()


class _Nothing:
    """An async context manager that does nothing: stateless, so one is shared by every request."""

    __slots__ = ()

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, kind: object, error: object, traceback: object) -> None:
        return None


NOTHING: Final = _Nothing()
"""Framework-internal: the shared do-nothing async context manager (the pipeline's, for an action with no time
limit and outside a job): two plain calls, where a generator-based one costs a dozen on every request."""


class _OwnedByJob:
    __slots__ = ("ctx", "token")

    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx

    async def __aenter__(self) -> None:
        self.token = _job_context.set(self.ctx)

    async def __aexit__(self, kind: object, error: object, traceback: object) -> None:
        _job_context.reset(self.token)


def owned_by_job(ctx: Context, own: bool) -> AbstractAsyncContextManager[None]:
    """Framework-internal: inside, with `own`, `ctx` is the running job's own context (`job_context`);
    the only context a chunked loop runs in, known by identity, so nothing app code sets on another
    context makes it one. Without `own`, nothing changes (`NOTHING`)."""
    return _OwnedByJob(ctx) if own else NOTHING


@contextmanager
def outside_context() -> Generator[None]:
    """Framework-internal: inside, no context is current, as once a context has ended (a job's chunked
    loop dispatches each chunk's events in it, as the pipeline does after the job's commit)."""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


def current_context_or_none() -> Context | None:
    """Framework-internal: the current context, or None outside one."""
    return _current.get()


def current_context() -> Context:
    ctx = _current.get()
    if ctx is None:
        raise MissingContextError()
    return ctx


@asynccontextmanager
async def open_context(
    *,
    actor: Actor,
    org: int | None,
    via: Via,
    label: str,
    defer_events: bool,
    read_only: bool,
    audit_writes: bool,
    join_request: RequestJoin | None = None,
    statement_timeout: float | None = None,
    missing_organization: "MissingOrganization | None" = None,
    hold_cancel: bool = False,
) -> AsyncGenerator[Context]:
    """Framework-internal: `context()` with the switches the pipeline needs.

    With a session provider installed (the `database` feature) the context gets a session and
    transaction from it. `read_only` refuses every write (ConfigurationError). `audit_writes`
    records one audit entry when the context wrote anything; the pipeline turns it off because it
    audits the action itself. The entry is written after the transaction has ended (ruling R11),
    committed or rolled back. Without a session provider the context has no session. Without the
    `organizations` feature `org` must be None (else ConfigurationError): a context's
    `organization_id` is always None then.

    `join_request` is passed only by the pipeline (the action, "finish"; a failed action's follow-ups,
    "follow_up") and the shared caller lookup ("continue"): inside a REST request they run on the
    request's one session (see `bast.hooks.SessionProvider`). Every other context opens a session of its own.

    `statement_timeout` (seconds) asks the database to stop any one statement of the context that runs longer,
    on the dialects that can (`bast.database.dialect`: PostgreSQL, MySQL, MariaDB, SQL Server; SQLite cannot):
    the statement fails with the database's own error. GraphQL subscription delivery passes it, so a statement
    an event's bound gave up on does not keep its connection. Applied when the context's own transaction begins:
    a context that joins a request's transaction (`join_request`) cannot have one (ConfigurationError).

    `missing_organization` marks a door's call that names no organization (`bast._missing_organization`).

    A cancellation that arrives once the commit has started waits for the context's work to finish (its commit, its
    audit entry, its events) and is raised at the end. With `hold_cancel` it is not raised: `ctx.interrupted` says it
    came, and the caller, which has more to finish, raises it.
    """
    from bast.hooks import get_hooks  # bast.hooks imports this module

    hooks = get_hooks()
    if statement_timeout is not None and join_request is not None:
        raise ConfigurationError("a context that joins the request's transaction cannot bound its statements")
    if org is not None and "organizations" not in hooks.features:
        raise ConfigurationError(
            f"organizations are not enabled in this app: a context cannot act in organization {org} "
            "(add 'organizations' to features in config/app.py, or pass org=None)"
        )
    ctx = Context(
        actor=actor, organization_id=org, via=via, label=label, features=hooks.features, read_only=read_only,
        statement_timeout=statement_timeout, missing_organization=missing_organization,
    )
    token = _current.set(ctx)
    try:
        if hooks.session is None:
            yield ctx
        else:
            async with hooks.session.scope(
                ctx, read_only=read_only, audit_writes=audit_writes, join_request=join_request
            ):
                yield ctx
    except BaseException as exc:
        _remember_origin(exc, ctx, token.old_value)
        raise
    finally:
        _current.reset(token)
    if hooks.search is not None and ctx.search_changes:  # else nothing to apply
        ctx.interrupted = await finish(apply_search_changes(ctx), ctx.interrupted, what="A search index update")
    if hooks.cache is not None and (ctx.invalidates or ctx.declared_invalidates):  # else nothing to invalidate
        ctx.interrupted = await invalidate_committed(ctx, ctx.interrupted)
    if not defer_events and ctx.pending_events:
        ctx.interrupted = await finish(dispatch(ctx.pending_events), ctx.interrupted, what="Dispatching events")
    if ctx.interrupted is not None and not hold_cancel:
        raise ctx.interrupted.error


async def apply_search_changes(ctx: Context) -> None:
    """Hand the search changes `ctx` committed to the external search backend and forget them (feature `search`):
    called once the context commits, and by a job's `chunks` loop as each chunk commits, so each is applied once
    and one a later chunk rolls back never is. A backend that fails is logged; the commit stands.

    Changes committed by app code calling `ctx.session.commit()` itself, mid-context, are applied only when the
    context ends cleanly, as the cache invalidation of those writes is (`invalidate_committed`): if the context then
    fails, they are never applied, and the index misses them until `panther search:reindex`."""
    from bast.hooks import get_hooks  # bast.hooks imports this module

    if get_hooks().search is None or not ctx.search_changes:
        return
    from bast.search.indexing import apply_committed  # only with search on: off, bast.search is never imported

    await apply_committed(ctx)


async def invalidate_committed(ctx: Context, held: Held | None = None) -> Held | None:
    """Invalidate the cache tags `ctx`'s committed writes touched and its action declares (feature `cache`), and
    forget the written ones: called once the context commits, and by a job's `chunks` loop as each chunk
    commits, so a later chunk that fails does not leave a committed chunk's entries to live until their TTL.

    Committed: whoever wrote reads their own write once this returns. Nothing the cache does may fail what
    already committed, nor keep its events from going out: an error is logged, and a deadline or cancellation
    arriving meanwhile (a slow store) is absorbed while the invalidation finishes in the background. That
    one is returned: the end of a context raises it once its events are out (`Context.interrupted`), a chunk once the
    chunk is counted. With one `held` already, the invalidation is waited for as the rest is (`finish`)."""
    from bast.hooks import get_hooks  # bast.hooks imports this module

    cache = get_hooks().cache
    if cache is None or not (ctx.invalidates or ctx.declared_invalidates):
        return held
    written, ctx.invalidates = ctx.invalidates | ctx.declared_invalidates, set()
    invalidating = asyncio.ensure_future(cache.invalidate_written(written))
    if held is not None:
        return await finish(invalidating, held, what="Invalidating the cache")
    try:
        await asyncio.shield(invalidating)
    except asyncio.CancelledError as error:
        keep_until_done(invalidating, "Invalidating the cache")
        _logger.warning("The cache was still being invalidated when the caller's deadline passed; the commit stands")
        return Held(error)
    except Exception:
        _logger.exception("Invalidating the cache after a commit failed; the commit stands")
    return None


@asynccontextmanager
async def child_context(parent: Context, *, actor: Actor, organization_id: int) -> AsyncGenerator[Context]:
    """Framework-internal: a context in `organization_id`, acting as `actor`, inside `parent`'s transaction (an
    override's `accepted` hook). It shares the parent's session and every per-commit collection (events, cache tags,
    search changes, subscription changes), so what it writes commits, invalidates and publishes with the parent, in
    its own organization. While it is open it is the current context and the session's owner, so the models scope
    and check writes by it; its pending writes are flushed before it closes, under its own checks. On the way out,
    whatever happened, the parent is restored as both. No action may run inside it (`run_action` refuses)."""
    ctx = Context(
        actor=actor,
        organization_id=organization_id,
        pending_events=parent.pending_events,
        via=parent.via,
        label=parent.label,
        features=parent.features,
        credential_id=None,
        client_address=parent.client_address,
        user_agent=parent.user_agent,
        read_only=parent.read_only,
        invalidates=parent.invalidates,
        search_changes=parent.search_changes,
        published_changes=parent.published_changes,
        publish_batch=parent.publish_batch,
        declared_invalidates=parent.declared_invalidates,
        _session=parent._session,  # pyright: ignore[reportPrivateUsage]
        statement_timeout=parent.statement_timeout,
        ai_totals=parent.ai_totals,
        parent=parent,
    )
    session = parent._session  # pyright: ignore[reportPrivateUsage]
    owner_key: str | None = None
    if session is not None:
        owner_key = SESSION_CONTEXT_KEY
        previous_owner = session.info.get(owner_key)
        session.info[owner_key] = ctx
    token = _current.set(ctx)
    try:
        yield ctx
        if session is not None:
            await session.flush()  # under the child's checks: what it wrote is its organization's
    except BaseException as exc:
        _remember_origin(exc, ctx, token.old_value)
        raise
    finally:
        _current.reset(token)
        if session is not None and owner_key is not None:
            session.info[owner_key] = previous_owner  # pyright: ignore[reportPossiblyUnboundVariable]
        parent.wrote = parent.wrote or ctx.wrote
        parent.write_refused = parent.write_refused or ctx.write_refused
        parent.publish_batch = ctx.publish_batch
        parent.ai_totals = ctx.ai_totals
        if ctx.invalidates is not parent.invalidates:  # a commit inside replaced the set
            parent.invalidates |= ctx.invalidates


def context(
    *,
    actor: Actor,
    org: int | None,
    via: Via = "internal",
    label: str = "context",
    defer_events: bool = False,
) -> AbstractAsyncContextManager[Context]:
    """Open a context for `actor` in organization `org`: with the `database` feature, a session and
    transaction that commits on clean exit and rolls back on error. Use it outside actions (scripts, seeds, event handlers, tests):

        async with bast.context(org=1, actor=bast.system("seed"), label="seed"):
            await Customer(name="Ada", email="ada@example.com").save()

    If anything was written, one audit entry is recorded once the transaction has ended: action
    `label`, the context's actor and organization, outcome "succeeded" (committed) or "failed" with
    the error's class name (rolled back), or "unknown" (cancelled while committing, with no answer from the
    database). A context that only reads records nothing.

    Events emitted inside are dispatched after the commit. With `defer_events=True` they are not:
    they stay in `ctx.pending_events` for the caller to dispatch.
    """
    return open_context(
        actor=actor, org=org, via=via, label=label, defer_events=defer_events, read_only=False, audit_writes=True
    )


CALLER_LOOKUP_LABEL: Final = "caller.resolve"


class _SharedLookup:
    """The one read-only lookup every caller step of a request joins (see `caller_lookup`).

    Opened on first use, so a request whose steps read nothing (no credentials) costs nothing,
    and kept open until `caller_lookup` exits. It is the active context only inside a step's
    `async with` on it; between steps no context is active, as between two lookups of their own.
    """

    def __init__(self, stack: AsyncExitStack, outer: Context | None) -> None:
        self.stack = stack
        self.outer = outer  # the context active when `caller_lookup` was entered (usually none)
        self.ctx: Context | None = None

    @asynccontextmanager
    async def join(self) -> AsyncGenerator[Context]:
        if self.ctx is None:
            previous = _current.get()
            self.ctx = await self.stack.enter_async_context(
                open_context(
                    actor=system("auth"), org=None, via="internal", label=CALLER_LOOKUP_LABEL,
                    defer_events=False, read_only=True, audit_writes=True, join_request="continue",
                )
            )
            _current.set(previous)  # `open_context` restores it again when the stack closes
        token = _current.set(self.ctx)
        try:
            yield self.ctx
        finally:
            _current.reset(token)


_shared_lookup: ContextVar[_SharedLookup | None] = ContextVar("bast_caller_lookup", default=None)


@asynccontextmanager
async def caller_lookup() -> AsyncGenerator[None]:
    """Framework-internal: run a request's caller steps in one shared read-only lookup.

    With a session provider installed (the `database` feature), the steps' lookups (see
    `shared_caller_lookup`) all join one context labelled "caller.resolve" (actor `system("auth")`,
    no organization, read-only, writes audited): one session, one transaction, opened by the
    first step that reads. Inside a REST request that is the request's session, and the
    transaction is left open for the action (rolled back if a step fails). Without a session
    provider it does nothing.
    """
    from bast.hooks import get_hooks  # bast.hooks imports this module

    if get_hooks().session is None:
        yield
        return
    async with AsyncExitStack() as stack:
        token = _shared_lookup.set(_SharedLookup(stack, _current.get()))
        try:
            yield
        finally:
            _shared_lookup.reset(token)


def shared_caller_lookup() -> AbstractAsyncContextManager[Context] | None:
    """The shared caller lookup to join (an `async with` makes it the active context), when a
    `caller_lookup` is open and no other context was opened inside it; else None."""
    shared = _shared_lookup.get()
    if shared is None:
        return None
    active = _current.get()
    if active is not shared.outer and (shared.ctx is None or active is not shared.ctx):
        return None  # a step opened a context of its own: its lookups stay separate, as before
    return shared.join()
