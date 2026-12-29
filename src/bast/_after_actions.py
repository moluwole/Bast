"""After-action hooks: app work that runs once a door's action has succeeded, and may write, read-only actions included.

    async def stamp_active(ctx: Context, finished: Finished) -> None:
        if ctx.actor.type != "user":  # an API key's id is not a user's
            return
        member = await Member.query().where(user_id=int(ctx.actor.id)).first()
        if member is not None:
            member.last_active_at = datetime.now(UTC)
            await member.save()

    app = Bast(modules=["shop"], after_actions=[AfterAction(stamp_active, reads=True, every=timedelta(minutes=5))])

Given to `Bast(after_actions=...)`, or else as `after_actions` in `config/app.py` (read as `action_middleware` is);
they need the `database` feature. The pipeline (`bast.pipeline.run_action`) runs them, in the order given, after an
action called through a door (REST, GraphQL, an MCP tool, the `/realtime` WebSocket, a page) has succeeded, been
audited and given its request connection back, before its events are dispatched. Never for a refused or failed
action (one audited "failed" for a write it attempted and caught included), an internal call (`run_action` from
code, `TestClient.call(via="internal")`, an action run from another's `handle`) or a job. Once per action call:
a GraphQL request with several root fields is several calls.

They run inline: the caller's answer waits for them. All the hooks of one call share `AFTER_ACTIONS_TIMEOUT`
seconds; one still running then is cancelled, rolled back and audited "failed" (`TimeoutError`), and those after it
are skipped (logged).

Each runs in a context of its own, as a failed action's follow-up does (`BastError.after_rollback`): writable whatever
the action was, as the call's actor in the call's organization (so org-scoped models stay scoped to it), with the
call's `client_address` and `user_agent`, committed when it returns, its events dispatched after the action's. The
actor is the one resolved before the action ran: after a `Logout`, the hook still runs once as the caller who just
signed out. It is audited under its `name`, through the door the call came by: "succeeded" when it wrote, nothing
when it did not, "failed" with its error's class when it raised. As for follow-ups, the entry is written after the
hook's commit, and a failure to write it is logged, not raised. A hook that raises an `Exception` is logged and
rolled back, the next hook still runs and the action's answer stands; a cancellation is audited and propagates,
after the events of the hooks that committed are dispatched.

`reads=True` runs it after read-only actions (`mutates = False`) too; by default only after mutating ones.
`anonymous=True` runs it for anonymous callers too; by default only for an actor who is someone (a user, an API
key, an agent: check `ctx.actor.type`).

`every=`: at most one run per actor and organization within the window. The window is kept in this process's
memory, so with N worker processes a hook can run up to N times per window per actor; for an idempotent write (a
"last active" stamp) that is what it is for. Every anonymous caller is the same actor: with `anonymous=True`, one
anonymous call per window runs the hook. A run that raises uses its turn like one that succeeds (a hook failing
every time is not retried on every call); only a cancelled run gives its turn back. The memory is bounded
(`DEBOUNCE_LIMIT` actors per hook, the least recently run forgotten first), so a forgotten actor may run again
inside its window. The windows belong to the `AfterAction` object: build one per app.
"""

import asyncio
import inspect
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final, cast

from bast._annotations import signature
from bast._context import Actor, Context, Via, cancelling, finish, held_from_outside, open_context, write_entry
from bast.errors import AUDITED_NAME_LENGTH, ConfigurationError
from bast.hooks import AuditOutcome, audit_record, get_hooks

logger = logging.getLogger("bast.after_actions")

AFTER_ACTIONS_TIMEOUT: Final = 5.0
"""Seconds all the hooks of one call may take together: the one still running then is cancelled and rolled back
(logged and audited as failed), and those after it are skipped."""

DEBOUNCE_LIMIT: Final = 10_000
"""How many (actor, organization) windows one hook's `every` remembers; past it, the least recently run is forgotten."""

def _now() -> float:
    return time.monotonic()


@dataclass(frozen=True)
class Finished:
    """The action call a hook runs after."""

    action: str
    """The action's name."""
    via: Via
    """The door it came through: "rest", "graphql", "tool", "websocket" or "page"."""
    actor: Actor
    organization_id: int | None
    """Who called, in which organization (the hook's `ctx.actor` and `ctx.organization_id`)."""
    mutates: bool
    """Whether the action was a mutating one (False: a read, run with `reads=True`)."""


type AfterWork = Callable[[Context, Finished], Awaitable[None]]
"""`async def work(ctx, finished) -> None`."""

type _Key = tuple[str, str | None, int | None]


class AfterAction:
    """One after-action hook, for `Bast(after_actions=[...])`: `await work(ctx, finished)` after each call a door
    served (REST, GraphQL, an MCP tool, the `/realtime` WebSocket, a page) once the action has succeeded, in a
    writable context of its own as the call's actor in the call's organization, committed when `work` returns.
    Never after a refused or failed action, a call from code or a job.

    - `reads`: also after read-only actions (`mutates = False`); by default only after mutating ones.
    - `anonymous`: also for anonymous callers; by default only for an actor who is someone.
    - `every`: at most one run per actor and organization within this window, in this process (N worker
      processes: up to N runs per window); a run that raises uses its turn, a cancelled one gives it back. Every
      anonymous caller shares one window. Bounded to `DEBOUNCE_LIMIT` actors, the least recently run forgotten
      first. The windows belong to this object: build one per app.
    - `name`: what its runs are audited under (default: `work`'s `__name__`): "succeeded" when it wrote,
      nothing when it did not, "failed" with the error's class when it raised.

    A hook that raises is rolled back and logged (`bast.after_actions`); the next one runs and the action's
    answer stands. All the hooks of one call share `AFTER_ACTIONS_TIMEOUT` seconds. `ConfigurationError` for `work` that
    is not an async function taking `(ctx, finished)`, an `every` that is not a positive `timedelta`, or a
    name longer than the audit log's."""

    __slots__ = ("anonymous", "every", "name", "reads", "work", "_windows")

    def __init__(
        self,
        work: AfterWork,
        *,
        reads: bool = False,
        anonymous: bool = False,
        every: timedelta | None = None,
        name: str | None = None,
    ) -> None:
        _check_work(work)
        if every is not None and (not isinstance(every, timedelta) or every <= timedelta(0)):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"AfterAction every= must be a positive timedelta, got {every!r}")
        label = name if name is not None else getattr(work, "__name__", None)
        if not isinstance(label, str) or not label:
            raise ConfigurationError(f"AfterAction needs name= for {work!r}: the name its runs are audited under")
        if len(label) > AUDITED_NAME_LENGTH:
            raise ConfigurationError(
                f"An AfterAction name is at most {AUDITED_NAME_LENGTH} characters (the audit log's), got {len(label)}"
            )
        self.work = work
        self.reads = reads
        self.anonymous = anonymous
        self.every = every
        self.name = label
        self._windows: OrderedDict[_Key, float] = OrderedDict()

    def __repr__(self) -> str:
        return f"AfterAction({self.name!r}, reads={self.reads}, anonymous={self.anonymous}, every={self.every!r})"

    def follows(self, finished: Finished) -> bool:
        """Framework-internal (`run_after_actions`): whether this hook runs after `finished`, its window aside."""
        if not finished.mutates and not self.reads:
            return False
        return self.anonymous or finished.actor.type != "anonymous"

    def claim(self, key: _Key) -> float | None:
        """Framework-internal (`run_after_actions`): take this run's turn for `key`, the time it was taken, or None while
        its window is still open."""
        now = _now()
        if self.every is None:
            return now
        last = self._windows.get(key)
        if last is not None and now - last < self.every.total_seconds():
            return None
        self._windows[key] = now
        self._windows.move_to_end(key)
        while len(self._windows) > DEBOUNCE_LIMIT:
            self._windows.popitem(last=False)
        return now

    def give_back(self, key: _Key, taken: float) -> None:
        """Framework-internal (`run_after_actions`): give a cancelled run's turn back, unless a later run has taken it since."""
        if self._windows.get(key) == taken:
            del self._windows[key]


def _check_work(work: object) -> None:
    function: object = work
    if not inspect.iscoroutinefunction(work) and not isinstance(work, type):
        function = getattr(work, "__call__", None)  # an object whose __call__ is async
    if not inspect.iscoroutinefunction(function):
        raise ConfigurationError(f"AfterAction work {work!r} is not an async function (or an object with an async __call__)")
    assert callable(function)
    try:
        signature(function).bind(None, None)
    except (TypeError, ValueError):
        raise ConfigurationError(f"AfterAction work {work!r} must accept two positional arguments: (ctx, finished)") from None


def after_actions(entries: object, features: frozenset[str]) -> tuple[AfterAction, ...]:
    """`entries` checked for `Bast(after_actions=...)`: a list of `AfterAction`, and the `database` feature on."""
    if isinstance(entries, (str, bytes)) or not hasattr(entries, "__iter__"):
        raise ConfigurationError(f"after_actions must be a list of AfterAction, got {entries!r}")
    checked = tuple(cast("Iterable[object]", entries))
    for entry in checked:
        if not isinstance(entry, AfterAction):
            raise ConfigurationError(f"after_actions must be a list of AfterAction, got {entry!r}: wrap it, AfterAction(work)")
    if checked and "database" not in features:
        raise ConfigurationError("after_actions needs the 'database' feature: each hook runs in a context with a session")
    return checked  # pyright: ignore[reportReturnType]  # each checked above


async def run_after_actions(
    hooks: Sequence[AfterAction],
    finished: Finished,
    emitted: list[tuple[str, Any]],
    *,
    credential: str | None,
    credential_id: str | None,
    client_address: str | None,
    user_agent: str | None,
) -> None:
    """Run each hook that follows `finished` (a call a door served: the pipeline checks the door), in order (see the
    module's docstring). The events of each that committed go into `emitted`, before a later one can raise, for the
    pipeline to dispatch after the action's."""
    key: _Key = (finished.actor.type, finished.actor.id, finished.organization_id)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + AFTER_ACTIONS_TIMEOUT
    for hook in hooks:
        if not hook.follows(finished):
            continue
        if loop.time() >= deadline:
            logger.error("After-action hook %r skipped after %r: the hooks' time ran out", hook.name, finished.action)
            continue
        taken = hook.claim(key)
        if taken is None:
            continue
        pending = cancelling()
        own: Context | None = None
        try:
            async with asyncio.timeout_at(deadline):
                async with open_context(
                    actor=finished.actor,
                    org=finished.organization_id,
                    via=finished.via,
                    label=hook.name,
                    defer_events=True,
                    read_only=False,
                    audit_writes=False,
                    hold_cancel=True,
                ) as own:
                    own.credential_id = credential_id
                    own.client_address = client_address
                    own.user_agent = user_agent
                    await hook.work(own, finished)
        except BaseException as failure:
            cancelled = not isinstance(failure, Exception)
            if cancelled:
                hook.give_back(key, taken)  # a raise uses its turn: a hook failing every time is not run every call
            outcome = "unknown" if own is not None and own.commit_unknown else "failed"
            await _audit(hook, finished, outcome, failure, credential, client_address)
            if cancelled:
                raise
            logger.exception("After-action hook %r failed after %r; the action's answer stands", hook.name, finished.action)
            continue
        emitted.extend(own.pending_events)
        held = held_from_outside(own, pending)
        if own.wrote:
            held = await finish(
                _audit(hook, finished, "succeeded", None, credential, client_address),
                held,
                what=f"The audit entry of {hook.name!r} (organization {finished.organization_id})",
            )
        if held is not None:
            raise held.error


async def _audit(
    hook: AfterAction,
    finished: Finished,
    outcome: AuditOutcome,
    error: BaseException | None,
    credential: str | None,
    client_address: str | None,
) -> None:
    sink = get_hooks().audit
    if sink is None:
        return
    entry = audit_record(
        actor=finished.actor,
        organization_id=finished.organization_id,
        action=hook.name,
        via=finished.via,
        outcome=outcome,
        error=None if error is None else type(error).__name__,
        credential=credential,
        client_address=client_address,
    )
    try:
        # A cancellation must not lose the entry.
        await write_entry(
            sink.record(entry),
            error,
            unknown=outcome == "unknown",
            what=f"The audit entry of {hook.name!r} (organization {finished.organization_id})",
        )
    except Exception:
        logger.exception("Could not audit after-action hook %r", hook.name)
