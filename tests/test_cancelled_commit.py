"""A call cancelled once its COMMIT has started is recorded as what happened (17tnw2bwgrd).

The commit is waited for, for `COMMIT_GRACE` seconds at most: saved, the call is audited "succeeded" and its events go
out; refused, "failed"; not answered, "unknown". The cancellation then reaches whoever sent it, unless it was a time
limit of Bast's own, which a commit that succeeded has met.

The moment of each cancel is controlled, never timed (`tests.support.held_commit`).
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from bast import Action, Context
from bast._after_actions import AfterAction, Finished
from bast import _context as context_module
from bast._context import context, system
from bast.actions import spec_for
from bast.audit import AuditEntry
from bast.database import Database
from bast.database import session as session_module
from bast.errors import FollowUp, PolicyDenied, TransactionRolledBack
from bast.events import on
from bast.hooks import AuditRecord, get_hooks, install
from bast.pipeline import run_action
from bast.search.drivers import Entry
from bast.testing import assert_audited
from tests.support.held_commit import commit_gate, seen_by, time_limits
from tests.support.shop_models import Customer
from tests.test_session_commit import make_org

SYSTEM = system("test")


@pytest.fixture
def save_and_tell() -> type[Action]:
    class SaveAndTell(Action):
        """Save a customer, then tell the others."""

        policy = "public"

        async def handle(self, ctx: Context, name: str) -> None:
            await Customer(name=name, email="ada@example.com").save()
            ctx.emit("customer.saved", name)

    return SaveAndTell


@pytest.fixture(autouse=True)
def heard() -> list[str]:
    names: list[str] = []

    @on("customer.saved")
    async def hear(name: str) -> None:  # pyright: ignore[reportUnusedFunction]
        names.append(name)

    return names


@pytest.fixture(autouse=True)
def patience(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow machine never runs out of the real 5 seconds."""
    monkeypatch.setattr(session_module, "COMMIT_GRACE", 60.0)
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 60.0)


@pytest.fixture
def end_limit() -> Iterator[Callable[["asyncio.Task[Any]"], None]]:
    with time_limits() as end:
        yield end


@pytest.fixture
def no_patience(patience: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_module, "COMMIT_GRACE", 0.05)


async def ended(
    work: Callable[[], Awaitable[object]], tasks: "list[asyncio.Task[Any]]", within: float = 120
) -> "asyncio.Task[Any]":
    """`work()` run to its end in a task of its own, which is in `tasks` before it starts."""

    async def run() -> object:
        return await work()

    task = asyncio.ensure_future(run())
    tasks.append(task)
    await asyncio.wait({task}, timeout=within)
    assert task.done()
    return task


async def saved(org: int) -> list[str]:
    async with context(actor=SYSTEM, org=org):
        return [customer.name for customer in await Customer.query().get()]


async def audited(label: str) -> list[tuple[str, str | None]]:
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where(action=label).order_by("id").get()
    return [(entry.outcome, entry.error) for entry in entries]


def act(action: type[Action], org: int, *, via: Any = "internal", **options: Any) -> Callable[[], Awaitable[object]]:
    return lambda: run_action(spec_for(action), {"name": "Ada"}, actor=SYSTEM, organization_id=org, via=via, **options)


def cancelling(tasks: "list[asyncio.Task[Any]]", times: int = 1) -> Callable[[Callable[[], None]], Awaitable[None]]:
    """At the commit: cancel the call `times` times, see it take each, then send the commit."""

    async def at_commit(commit: Callable[[], None]) -> None:
        for n in range(times):
            tasks[0].cancel()
            await seen_by(tasks[0], n + 1)
        commit()

    return at_commit


@pytest.fixture
def cancel_as_audited() -> Iterator[Callable[[str, "list[asyncio.Task[Any]]"], None]]:
    """Cancel the call as its audit entry reaches the audit hook: committed, its events not out yet."""
    previous = get_hooks()
    sink = previous.audit

    def start(label: str, tasks: "list[asyncio.Task[Any]]") -> None:
        class Cancelling:
            async def record(self, entry: AuditRecord) -> None:
                if entry.action == label:
                    tasks[0].cancel()
                assert sink is not None
                await sink.record(entry)

        install(replace(get_hooks(), audit=Cancelling()))

    yield start
    install(previous)


# --- during the commit ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("times", [1, 2])
async def test_an_action_cancelled_as_it_commits_is_recorded_as_saved(
    database: Database, save_and_tell: type[Action], heard: list[str], times: int
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    with commit_gate(database, cancelling(tasks, times)):
        task = await ended(act(save_and_tell, org), tasks)
    await context_module.finish_left_behind()  # cancelled twice, the call does not wait for what follows

    assert await saved(org) == ["Ada"]
    assert await audited(spec_for(save_and_tell).name) == [("succeeded", None)]
    assert heard == ["Ada"]
    assert task.cancelled()


async def test_a_context_cancelled_as_it_commits_is_recorded_as_saved(database: Database, heard: list[str]) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def write() -> None:
        async with context(actor=SYSTEM, org=org, label="import") as ctx:
            await Customer(name="Ada", email="ada@example.com").save()
            ctx.emit("customer.saved", "Ada")

    with commit_gate(database, cancelling(tasks)):
        task = await ended(write, tasks)

    assert await saved(org) == ["Ada"]
    assert await audited("import") == [("succeeded", None)]
    assert heard == ["Ada"]
    assert task.cancelled()


async def test_a_commit_refused_after_a_cancel_is_recorded_as_failed(
    database: Database, save_and_tell: type[Action], heard: list[str]
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def refuse(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await seen_by(tasks[0])
        raise RuntimeError("refused")

    with commit_gate(database, refuse):
        task = await ended(act(save_and_tell, org), tasks)

    assert await saved(org) == []
    assert await audited(spec_for(save_and_tell).name) == [("failed", "CancelledError")]
    assert heard == []
    assert task.cancelled()


@pytest.mark.parametrize("in_a_request", [False, True])
async def test_a_commit_nobody_answers_is_recorded_as_unknown(
    database: Database, save_and_tell: type[Action], heard: list[str], no_patience: None, in_a_request: bool
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def silence(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await asyncio.Event().wait()

    async def in_request() -> None:
        provider = get_hooks().session
        assert provider is not None
        async with provider.request():
            await act(save_and_tell, org, via="rest")()  # on the request's session, which the entry must not use

    with commit_gate(database, silence):
        task = await ended(in_request if in_a_request else act(save_and_tell, org), tasks)

    assert await audited(spec_for(save_and_tell).name) == [("unknown", "CancelledError")]
    assert heard == []
    assert task.cancelled()
    assert await saved(org) == []  # the connection was closed, so the database undid it, and others can write
    await act(save_and_tell, org)()
    assert await saved(org) == ["Ada"]


async def test_a_context_nobody_answers_is_recorded_as_unknown(database: Database, no_patience: None) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def silence(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await asyncio.Event().wait()

    async def write() -> None:
        async with context(actor=SYSTEM, org=org, label="import"):
            await Customer(name="Ada", email="ada@example.com").save()

    with commit_gate(database, silence):
        task = await ended(write, tasks)

    assert await audited("import") == [("unknown", "CancelledError")]
    assert task.cancelled()


async def test_an_ordinary_commit_may_take_longer_than_the_grace(
    database: Database, save_and_tell: type[Action], no_patience: None
) -> None:
    org = await make_org()

    async def slow(commit: Callable[[], None]) -> None:
        await asyncio.sleep(0.2)
        commit()

    with commit_gate(database, slow):
        await act(save_and_tell, org)()
    assert await saved(org) == ["Ada"]


# --- Bast's own time limits ----------------------------------------------------------------------------------


async def test_a_time_limit_that_ends_during_a_commit_that_succeeds_is_met(
    database: Database, save_and_tell: type[Action], heard: list[str], end_limit: Any
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def past_the_limit(commit: Callable[[], None]) -> None:
        end_limit(tasks[0])
        await seen_by(tasks[0])
        commit()

    with commit_gate(database, past_the_limit):
        task = await ended(act(save_and_tell, org, via="job", timeout=60), tasks)

    assert task.exception() is None
    assert await audited(spec_for(save_and_tell).name) == [("succeeded", None)]
    assert heard == ["Ada"]


async def test_a_time_limit_with_no_answer_is_unknown_and_a_timeout(
    database: Database, save_and_tell: type[Action], no_patience: None, end_limit: Any
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def silence(commit: Callable[[], None]) -> None:
        end_limit(tasks[0])
        await asyncio.Event().wait()

    with commit_gate(database, silence):
        task = await ended(act(save_and_tell, org, via="job", timeout=60), tasks)

    assert isinstance(task.exception(), TimeoutError)
    assert await audited(spec_for(save_and_tell).name) == [("unknown", "TimeoutError")]


@pytest.fixture
def refuse_with_follow_up() -> type[Action]:
    class RefuseWithFollowUp(Action):
        """Refuse, and still write something."""

        policy = "public"

        async def handle(self, ctx: Context, name: str) -> None:
            async def note(own: Context) -> None:
                await Customer(name=name, email="ada@example.com").save()
                own.emit("customer.saved", name)

            denied = PolicyDenied("no")
            denied.follow_ups.append(
                FollowUp(actor=SYSTEM, org=ctx.organization_id, label="note.refusal", work=note)
            )
            raise denied

    return RefuseWithFollowUp


async def test_a_follow_up_cancelled_as_it_commits_is_recorded_as_saved(
    database: Database, refuse_with_follow_up: type[Action], heard: list[str]
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    with commit_gate(database, cancelling(tasks)):
        task = await ended(act(refuse_with_follow_up, org), tasks)

    assert await audited("note.refusal") == [("succeeded", None)]
    assert await audited(spec_for(refuse_with_follow_up).name) == [("denied", "PolicyDenied")]
    assert heard == ["Ada"]
    assert task.cancelled()


async def test_a_follow_up_past_its_budget_as_it_commits_is_recorded_as_saved(
    database: Database, refuse_with_follow_up: type[Action], heard: list[str], end_limit: Any
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def past_the_limit(commit: Callable[[], None]) -> None:
        end_limit(tasks[0])
        await seen_by(tasks[0])
        commit()

    with commit_gate(database, past_the_limit):
        task = await ended(act(refuse_with_follow_up, org), tasks)

    assert await audited("note.refusal") == [("succeeded", None)]
    assert heard == ["Ada"]
    assert isinstance(task.exception(), PolicyDenied)


@pytest.mark.parametrize("budget", [False, True])
async def test_a_hook_cancelled_as_it_commits_is_recorded_as_saved(
    database: Database, heard: list[str], monkeypatch: pytest.MonkeyPatch, end_limit: Any, budget: bool
) -> None:
    class Look(Action):
        """Look."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context, name: str) -> str:
            return name

    async def note(ctx: Context, finished: Finished) -> None:
        await Customer(name="Ada", email="ada@example.com").save()
        ctx.emit("customer.saved", "Ada")

    monkeypatch.setattr("bast._after_actions.AFTER_ACTIONS_TIMEOUT", 60.0)
    install(replace(get_hooks(), after_actions=(AfterAction(note, name="note.look", reads=True),)))
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def at_commit(commit: Callable[[], None]) -> None:
        if budget:
            end_limit(tasks[0])
        else:
            tasks[0].cancel()
        await seen_by(tasks[0])
        commit()

    async def look() -> object:
        # The action itself runs no statement, so the first commit handed to the driver is the hook's.
        return await act(Look, org, via="rest")()

    with commit_gate(database, at_commit):
        task = await ended(look, tasks)

    assert await audited("note.look") == [("succeeded", None)]
    assert heard == ["Ada"]
    assert task.cancelled() is not budget
    if budget:
        assert task.result() == "Ada"


# --- just after the commit -----------------------------------------------------------------------------------


async def test_an_action_cancelled_as_it_is_audited_still_sends_its_events(
    database: Database, save_and_tell: type[Action], heard: list[str], cancel_as_audited: Any
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    name = spec_for(save_and_tell).name
    cancel_as_audited(name, tasks)
    task = await ended(act(save_and_tell, org), tasks)

    assert heard == ["Ada"]
    assert await audited(name) == [("succeeded", None)]
    assert task.cancelled()


async def test_a_context_cancelled_as_it_is_audited_still_sends_its_events(
    database: Database, heard: list[str], cancel_as_audited: Any
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def write() -> None:
        async with context(actor=SYSTEM, org=org, label="import") as ctx:
            await Customer(name="Ada", email="ada@example.com").save()
            ctx.emit("customer.saved", "Ada")

    cancel_as_audited("import", tasks)
    task = await ended(write, tasks)

    assert heard == ["Ada"]
    assert await audited("import") == [("succeeded", None)]
    assert task.cancelled()


async def test_an_action_cancelled_in_a_handler_still_runs_the_handlers_after_it(
    database: Database, save_and_tell: type[Action]
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    ran: list[str] = []

    @on("customer.saved")
    async def first(name: str) -> None:  # pyright: ignore[reportUnusedFunction]
        tasks[0].cancel()
        await seen_by(tasks[0])
        ran.append("first")

    @on("customer.saved")
    async def second(name: str) -> None:  # pyright: ignore[reportUnusedFunction]
        ran.append("second")

    task = await ended(act(save_and_tell, org), tasks)

    assert ran == ["first", "second"]
    assert task.cancelled()


async def test_a_second_cancel_stops_the_wait_for_a_handler_which_then_finishes(
    database: Database, save_and_tell: type[Action]
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release, finished = asyncio.Event(), asyncio.Event()

    @on("customer.saved")
    async def slow(name: str) -> None:  # pyright: ignore[reportUnusedFunction]
        tasks[0].cancel()
        await seen_by(tasks[0])
        tasks[0].cancel()
        await release.wait()
        finished.set()

    task = await ended(act(save_and_tell, org), tasks)

    assert task.cancelled() and not finished.is_set()
    release.set()
    await asyncio.wait_for(finished.wait(), 10)


async def test_an_action_cancelled_as_its_session_closes_is_recorded_as_saved(
    database: Database, save_and_tell: type[Action], heard: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    real = AsyncSession.close

    async def cancel_first(self: AsyncSession) -> None:
        if tasks and not tasks[0].cancelling():
            tasks[0].cancel()
            await seen_by(tasks[0])
        await real(self)

    monkeypatch.setattr(AsyncSession, "close", cancel_first)
    task = await ended(act(save_and_tell, org), tasks)

    assert heard == ["Ada"]
    assert await saved(org) == ["Ada"]
    assert await audited("save_and_tell") == [("succeeded", None)]
    assert task.cancelled()


async def test_a_context_cancelled_as_the_cache_is_invalidated_sends_its_events_then_is_cancelled(
    database: Database, heard: list[str]
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    class Cancelling:
        async def invalidate_written(self, written: Any) -> None:
            tasks[0].cancel()
            await seen_by(tasks[0])

    async def write() -> None:
        async with context(actor=SYSTEM, org=org, label="import") as ctx:
            await Customer(name="Ada", email="ada@example.com").save()
            ctx.invalidates.add((None, "customers"))
            ctx.emit("customer.saved", "Ada")

    previous = get_hooks()
    install(replace(previous, cache=cast(Any, Cancelling())))
    try:
        task = await ended(write, tasks)
    finally:
        install(previous)

    assert heard == ["Ada"]
    assert await audited("import") == [("succeeded", None)]
    assert task.cancelled()


# --- a cancellation that is repeated -------------------------------------------------------------------------
# An anyio scope (Starlette's and the MCP SDK's) cancels its task again on every turn of the event loop.


async def in_a_scope(work: Callable[[], Awaitable[object]], scopes: "list[anyio.CancelScope]") -> bool:
    """`work()` run in an anyio scope, which is in `scopes` before it starts. Whether the scope cancelled it."""
    with anyio.CancelScope() as scope:
        scopes.append(scope)
        await work()
    return scope.cancelled_caught


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """One item for each `asyncio.wait` begun."""
    begun: list[int] = []
    real = asyncio.wait

    def counted(*args: Any, **options: Any) -> Any:
        begun.append(1)
        return real(*args, **options)

    monkeypatch.setattr(asyncio, "wait", counted)
    return begun


async def turns(count: int = 200) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


async def test_a_repeated_cancel_does_not_stop_the_wait_from_ending(
    database: Database, save_and_tell: type[Action], no_patience: None
) -> None:
    org = await make_org()
    scopes: list[anyio.CancelScope] = []

    async def silence(commit: Callable[[], None]) -> None:
        scopes[0].cancel()
        await asyncio.Event().wait()

    with commit_gate(database, silence):
        assert await asyncio.wait_for(in_a_scope(act(save_and_tell, org), scopes), 30)

    async def entries() -> list[tuple[str, str | None]]:
        while not (found := await audited(spec_for(save_and_tell).name)):
            await asyncio.sleep(0.01)  # a repeated cancel leaves the entry of a call that failed to finish on its own
        return found

    assert await asyncio.wait_for(entries(), 30) == [("unknown", "CancelledError")]


async def test_a_repeated_cancel_is_held_without_spinning(
    database: Database, save_and_tell: type[Action], heard: list[str], waits: list[int]
) -> None:
    org = await make_org()
    scopes: list[anyio.CancelScope] = []

    async def at_commit(commit: Callable[[], None]) -> None:
        scopes[0].cancel()
        await turns()
        commit()

    @on("customer.saved")
    async def slow(name: str) -> None:  # pyright: ignore[reportUnusedFunction]
        await turns()
        heard.append("slow")

    with commit_gate(database, at_commit):
        assert await in_a_scope(act(save_and_tell, org), scopes)

    assert len(waits) < 40  # one a turn would be over 400
    assert await audited(spec_for(save_and_tell).name) == [("succeeded", None)]
    assert heard == ["Ada", "slow"]


# --- what follows the commit hangs, or fails -----------------------------------------------------------------


async def test_a_time_limit_stops_the_wait_for_a_handler_that_hangs(
    database: Database, save_and_tell: type[Action], monkeypatch: pytest.MonkeyPatch, end_limit: Any
) -> None:
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 0.05)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release, finished = asyncio.Event(), asyncio.Event()

    @on("customer.saved")
    async def hang(name: str) -> None:  # pyright: ignore[reportUnusedFunction]
        end_limit(tasks[0])
        await release.wait()
        finished.set()

    async def limited() -> None:
        async with asyncio.timeout(60):
            await act(save_and_tell, org)()

    task = await ended(limited, tasks)

    assert isinstance(task.exception(), TimeoutError)
    assert await audited(spec_for(save_and_tell).name) == [("succeeded", None)]
    release.set()
    await asyncio.wait_for(finished.wait(), 30)


async def test_events_go_out_though_the_audit_entry_hangs(
    database: Database, save_and_tell: type[Action], heard: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 0.05)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release, written = asyncio.Event(), asyncio.Event()
    previous = get_hooks()
    sink = previous.audit
    assert sink is not None

    class Hanging:
        async def record(self, entry: AuditRecord) -> None:
            tasks[0].cancel()
            await release.wait()
            await sink.record(entry)
            written.set()

    install(replace(previous, audit=Hanging()))
    try:
        task = await ended(act(save_and_tell, org), tasks)
    finally:
        install(previous)
    await turns()

    assert task.cancelled()
    assert heard == ["Ada"]
    release.set()
    await asyncio.wait_for(written.wait(), 30)
    assert await audited(spec_for(save_and_tell).name) == [("succeeded", None)]


async def test_an_audit_entry_that_fails_while_a_cancel_is_held_is_named_in_the_log(
    database: Database, save_and_tell: type[Action], caplog: pytest.LogCaptureFixture
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    previous = get_hooks()

    class Failing:
        async def record(self, entry: AuditRecord) -> None:
            tasks[0].cancel()
            await seen_by(tasks[0])
            raise RuntimeError("no room")

    install(replace(previous, audit=Failing()))
    try:
        task = await ended(act(save_and_tell, org), tasks)
    finally:
        install(previous)

    assert task.cancelled()
    assert f"The audit entry of save_and_tell (organization {org}, record " in caplog.text


async def test_a_context_whose_commit_nobody_answers_cannot_be_used_again(
    database: Database, no_patience: None
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    errors: list[Exception] = []

    async def silence(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await asyncio.Event().wait()

    async def write() -> None:
        async with context(actor=SYSTEM, org=org, label="import") as ctx:
            await Customer(name="Ada", email="ada@example.com").save()
            provider = get_hooks().session
            assert provider is not None
            try:
                await provider.commit(ctx)
            except asyncio.CancelledError:
                await asyncio.wait(session_module._given_up)  # pyright: ignore[reportPrivateUsage]  # its connection is closed: a new one would be taken
                try:
                    await Customer(name="Bob", email="bob@example.com").save()
                except TransactionRolledBack as error:
                    errors.append(error)
                raise

    with commit_gate(database, silence):
        task = await ended(write, tasks)

    assert task.cancelled()
    assert len(errors) == 1
    assert "Bob" not in await saved(org)
    assert await audited("import") == [("unknown", "CancelledError")]


@pytest.mark.parametrize("repeated", [False, True])
async def test_a_second_cancel_reaches_a_commit_that_has_not_been_sent(
    database: Database, save_and_tell: type[Action], monkeypatch: pytest.MonkeyPatch, repeated: bool
) -> None:
    if repeated and database.engine.dialect.name == "mssql":
        pytest.skip("on SQL Server a repeated cancel cuts off the connection's close, and its locks stay (17tnw2bwgre)")
    org = await make_org()
    scopes: list[anyio.CancelScope] = []
    tasks: list[asyncio.Task[Any]] = []
    release = asyncio.Event()
    stopped: list[str] = []
    seen: list[AsyncSession] = []
    real = AsyncSession.commit

    async def blocked(self: AsyncSession) -> None:
        """A flush that waits, and whose clean-up waits too, until it is cancelled again."""
        if not tasks or seen:  # another context's, or the audit entry's
            return await real(self)
        seen.append(self)
        try:
            scopes[0].cancel() if repeated else tasks[0].cancel()
            await release.wait()
        finally:
            try:
                if not repeated:
                    asyncio.get_running_loop().call_soon(tasks[0].cancel)
                await release.wait()
            except asyncio.CancelledError:
                stopped.append("again")
                raise

    monkeypatch.setattr(AsyncSession, "commit", blocked)
    call = act(save_and_tell, org)
    work = asyncio.ensure_future(in_a_scope(call, scopes) if repeated else call())
    tasks.append(work)
    await asyncio.wait({work}, timeout=30)
    done = work.done()
    release.set()
    await asyncio.wait({work}, timeout=30)
    monkeypatch.setattr(AsyncSession, "commit", real)

    assert done and stopped == ["again"]


async def test_two_cancels_during_the_commit_leave_no_wait_after_it(
    database: Database, save_and_tell: type[Action]
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release, finished = asyncio.Event(), asyncio.Event()

    @on("customer.saved")
    async def hang(name: str) -> None:  # pyright: ignore[reportUnusedFunction]
        await release.wait()
        finished.set()

    with commit_gate(database, cancelling(tasks, 2)):
        task = await ended(act(save_and_tell, org), tasks, within=30)

    assert task.cancelled() and not finished.is_set()
    release.set()
    await asyncio.wait_for(finished.wait(), 30)


async def test_an_audit_entry_that_hangs_does_not_hold_a_request(
    database: Database, save_and_tell: type[Action], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry is written on the request's own session, which waits for it before it closes."""
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 0.05)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release = asyncio.Event()
    provider = get_hooks().session
    assert provider is not None
    real = AsyncSession.commit
    commits: list[int] = []

    async def hang_second(self: AsyncSession) -> None:
        if tasks:
            commits.append(1)
            if len(commits) == 2:  # the first is the action's own
                tasks[0].cancel()
                await release.wait()
        await real(self)

    async def in_request() -> None:
        async with provider.request():
            await act(save_and_tell, org, via="rest")()

    monkeypatch.setattr(AsyncSession, "commit", hang_second)
    task = await ended(in_request, tasks, within=30)
    release.set()
    await context_module.finish_left_behind()

    assert task.cancelled()
    assert await audited(spec_for(save_and_tell).name) == [("succeeded", None)]


async def test_a_follow_up_and_its_events_share_one_wait(
    database: Database, refuse_with_follow_up: type[Action], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 0.05)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release, finished = asyncio.Event(), asyncio.Event()

    @on("customer.saved")
    async def hang(name: str) -> None:  # pyright: ignore[reportUnusedFunction]
        await release.wait()
        finished.set()

    with commit_gate(database, cancelling(tasks)):
        task = await ended(act(refuse_with_follow_up, org), tasks, within=30)

    assert task.cancelled() and not finished.is_set()
    release.set()
    await asyncio.wait_for(finished.wait(), 30)


@pytest.mark.parametrize("limit", [False, True])
@pytest.mark.parametrize("kind", ["action", "context"])
async def test_an_entry_that_hangs_too_does_not_hold_a_call_nobody_answered(
    database: Database, save_and_tell: type[Action], no_patience: None, monkeypatch: pytest.MonkeyPatch, end_limit: Any,
    kind: str, limit: bool,
) -> None:
    if kind == "context" and limit:
        pytest.skip("a context has no time limit of its own")
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 0.05)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release = asyncio.Event()
    previous = get_hooks()
    sink = previous.audit
    assert sink is not None

    class Hanging:
        async def record(self, entry: AuditRecord) -> None:
            await release.wait()
            await sink.record(entry)

    async def silence(commit: Callable[[], None]) -> None:
        end_limit(tasks[0]) if limit else tasks[0].cancel()
        await asyncio.Event().wait()

    async def write() -> None:
        async with context(actor=SYSTEM, org=org, label="import"):
            await Customer(name="Ada", email="ada@example.com").save()

    install(replace(previous, audit=Hanging()))
    try:
        with commit_gate(database, silence):
            work = write if kind == "context" else act(save_and_tell, org, timeout=60)
            task = await ended(work, tasks, within=30)
    finally:
        install(previous)
    release.set()
    await context_module.finish_left_behind()

    name = "import" if kind == "context" else "save_and_tell"
    assert await audited(name) == [("unknown", "TimeoutError" if limit else "CancelledError")]
    assert isinstance(task.exception(), TimeoutError) if limit else task.cancelled()


async def test_an_unanswered_commit_whose_entry_cannot_be_written_is_named_in_the_log(
    database: Database, save_and_tell: type[Action], no_patience: None, caplog: pytest.LogCaptureFixture
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    class Failing:
        async def record(self, entry: AuditRecord) -> None:
            raise RuntimeError("no room")

    async def silence(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await asyncio.Event().wait()

    previous = get_hooks()
    install(replace(previous, audit=Failing()))
    try:
        with commit_gate(database, silence):
            task = await ended(act(save_and_tell, org), tasks)
    finally:
        install(previous)
    assert task.cancelled()
    assert f"The commit of save_and_tell (organization {org}, record None) was not answered" in caplog.text


# --- the other outcomes, for what runs around an action ------------------------------------------------------


@pytest.mark.parametrize(("answered", "outcome"), [(True, "failed"), (False, "unknown")])
async def test_a_follow_up_not_saved_as_it_is_cancelled(
    database: Database, refuse_with_follow_up: type[Action], heard: list[str], monkeypatch: pytest.MonkeyPatch,
    answered: bool, outcome: str,
) -> None:
    if not answered:
        monkeypatch.setattr(session_module, "COMMIT_GRACE", 0.05)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def at_commit(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await seen_by(tasks[0])
        if answered:
            raise RuntimeError("refused")
        await asyncio.Event().wait()

    with commit_gate(database, at_commit):
        task = await ended(act(refuse_with_follow_up, org), tasks)

    assert task.cancelled()
    assert await audited("note.refusal") == [(outcome, "CancelledError")]
    assert heard == []


@pytest.mark.parametrize(("answered", "outcome"), [(True, "failed"), (False, "unknown")])
async def test_a_hook_not_saved_as_it_is_cancelled(
    database: Database, heard: list[str], monkeypatch: pytest.MonkeyPatch, answered: bool, outcome: str
) -> None:
    if not answered:
        monkeypatch.setattr(session_module, "COMMIT_GRACE", 0.05)

    class Glance(Action):
        """Look."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context, name: str) -> str:
            return name

    async def note(ctx: Context, finished: Finished) -> None:
        await Customer(name="Ada", email="ada@example.com").save()
        ctx.emit("customer.saved", "Ada")

    monkeypatch.setattr("bast._after_actions.AFTER_ACTIONS_TIMEOUT", 60.0)
    install(replace(get_hooks(), after_actions=(AfterAction(note, name="note.look", reads=True),)))
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def at_commit(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await seen_by(tasks[0])
        if answered:
            raise RuntimeError("refused")
        await asyncio.Event().wait()

    with commit_gate(database, at_commit):
        task = await ended(act(Glance, org, via="rest"), tasks)

    assert task.cancelled()
    assert await audited("note.look") == [(outcome, "CancelledError")]
    assert heard == []


async def test_no_hook_runs_after_a_call_that_was_cancelled(database: Database, save_and_tell: type[Action]) -> None:
    ran: list[str] = []

    async def note(ctx: Context, finished: Finished) -> None:
        ran.append(finished.action)

    install(replace(get_hooks(), after_actions=(AfterAction(note, name="note.save"),)))
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    with commit_gate(database, cancelling(tasks)):
        assert (await ended(act(save_and_tell, org, via="rest"), tasks)).cancelled()
    assert ran == []
    await act(save_and_tell, org, via="rest")()
    assert ran == ["save_and_tell"]


async def test_a_connection_lost_as_a_cancelled_call_commits_is_unknown(
    database: Database, save_and_tell: type[Action], heard: list[str]
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def lose(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await seen_by(tasks[0])
        raise DBAPIError("COMMIT", None, Exception("gone"), connection_invalidated=True)

    with commit_gate(database, lose):
        task = await ended(act(save_and_tell, org), tasks)

    assert task.cancelled()
    async with context(actor=SYSTEM, org=None):
        [entry] = await assert_audited(action="save_and_tell", outcome="unknown", org=org)
        assert [found.id for found in await AuditEntry.where(outcome="unknown").get()] == [entry.id]
    assert heard == []


# --- what is left behind, as the process stops ---------------------------------------------------------------


async def left_behind(database: Database, action: type[Action], org: int, release: asyncio.Event) -> None:
    """Cancel a call twice while its audit entry waits for `release`: the entry is left to finish on its own."""
    tasks: list[asyncio.Task[Any]] = []
    previous = get_hooks()
    sink = previous.audit
    assert sink is not None

    class Slow:
        async def record(self, entry: AuditRecord) -> None:
            tasks[0].cancel()
            await seen_by(tasks[0])
            tasks[0].cancel()
            await release.wait()
            await sink.record(entry)

    install(replace(previous, audit=Slow()))
    try:
        task = await ended(act(action, org), tasks, within=30)
    finally:
        install(previous)
    assert task.cancelled()


async def test_an_entry_left_behind_is_written_before_the_process_stops(
    database: Database, save_and_tell: type[Action]
) -> None:
    org = await make_org()
    release = asyncio.Event()
    await left_behind(database, save_and_tell, org, release)
    assert await audited("save_and_tell") == []
    asyncio.get_running_loop().call_soon(release.set)
    await context_module.finish_left_behind()

    assert await audited("save_and_tell") == [("succeeded", None)]


async def test_an_entry_that_never_ends_does_not_hold_the_process_and_is_named_in_the_log(
    database: Database, save_and_tell: type[Action], caplog: pytest.LogCaptureFixture
) -> None:
    org = await make_org()
    release = asyncio.Event()
    await left_behind(database, save_and_tell, org, release)
    await context_module.finish_left_behind(0.05)
    assert f"The audit entry of save_and_tell (organization {org}, record " in caplog.text

    release.set()
    await context_module.finish_left_behind()


async def test_work_cut_off_as_the_loop_closes_is_named_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    work = asyncio.ensure_future(asyncio.Event().wait())
    context_module.keep_until_done(work, "The audit entry of an import")
    work.cancel()
    await asyncio.wait({work})
    await asyncio.sleep(0)
    assert "The audit entry of an import was cut off" in caplog.text


async def test_the_entry_of_a_failed_call_cancelled_as_it_is_written_is_kept(
    database: Database, refuse_with_follow_up: type[Action]
) -> None:
    """A call that failed is not held for its entry: cancelled, it leaves at once, and the entry is still written."""
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release = asyncio.Event()
    previous = get_hooks()
    sink = previous.audit
    assert sink is not None

    class Slow:
        async def record(self, entry: AuditRecord) -> None:
            if entry.action == spec_for(refuse_with_follow_up).name:
                tasks[0].cancel()
                await release.wait()
            await sink.record(entry)

    install(replace(previous, audit=Slow()))
    try:
        await ended(act(refuse_with_follow_up, org), tasks, within=30)
    finally:
        install(previous)
    asyncio.get_running_loop().call_soon(release.set)
    await context_module.finish_left_behind()

    assert await audited(spec_for(refuse_with_follow_up).name) == [("denied", "PolicyDenied")]


# --- what follows the commit, step by step -------------------------------------------------------------------


def both(tasks: "list[asyncio.Task[Any]]") -> list[str]:
    """Two handlers of "customer.saved"; the call is cancelled in the first. The names of those that ran."""
    ran: list[str] = []

    @on("customer.saved")
    async def first(name: str) -> None:  # pyright: ignore[reportUnusedFunction]
        tasks[0].cancel()
        await seen_by(tasks[0])
        ran.append("first")

    @on("customer.saved")
    async def second(name: str) -> None:  # pyright: ignore[reportUnusedFunction]
        ran.append("second")

    return ran


@pytest.fixture
def note_after_looking(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[Action]]:
    """A read that a hook writes a note after."""

    class Peek(Action):
        """Look."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context, name: str) -> str:
            return name

    async def note(ctx: Context, finished: Finished) -> None:
        await Customer(name="Ada", email="ada@example.com").save()
        ctx.emit("customer.saved", "Ada")

    monkeypatch.setattr("bast._after_actions.AFTER_ACTIONS_TIMEOUT", 60.0)
    previous = get_hooks()
    install(replace(previous, after_actions=(AfterAction(note, name="note.look", reads=True),)))
    yield Peek
    install(previous)


async def test_a_context_cancelled_in_a_handler_still_runs_the_handlers_after_it(database: Database) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    ran = both(tasks)

    async def write() -> None:
        async with context(actor=SYSTEM, org=org) as ctx:
            await Customer(name="Ada", email="ada@example.com").save()
            ctx.emit("customer.saved", "Ada")

    task = await ended(write, tasks)

    assert ran == ["first", "second"]
    assert task.cancelled()


async def test_a_call_cancelled_in_a_handler_of_its_follow_up_still_runs_the_handlers_after_it(
    database: Database, refuse_with_follow_up: type[Action]
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    ran = both(tasks)

    task = await ended(act(refuse_with_follow_up, org), tasks)

    assert ran == ["first", "second"]
    assert task.cancelled()


async def test_a_cancel_takes_the_place_of_an_audit_error_once_the_follow_ups_events_are_out(
    database: Database, refuse_with_follow_up: type[Action]
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    ran = both(tasks)
    previous = get_hooks()
    sink = previous.audit
    assert sink is not None

    class FailingOnce:
        async def record(self, entry: AuditRecord) -> None:
            if entry.action != "note.refusal":
                raise RuntimeError("no room")
            await sink.record(entry)

    install(replace(previous, audit=FailingOnce()))
    try:
        task = await ended(act(refuse_with_follow_up, org), tasks)
    finally:
        install(previous)

    assert ran == ["first", "second"]
    assert task.cancelled()


async def test_a_follow_up_cancelled_as_it_is_audited_still_sends_its_events(
    database: Database, refuse_with_follow_up: type[Action], heard: list[str], cancel_as_audited: Any
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    cancel_as_audited("note.refusal", tasks)
    task = await ended(act(refuse_with_follow_up, org), tasks)

    assert heard == ["Ada"]
    assert await audited("note.refusal") == [("succeeded", None)]
    assert task.cancelled()


async def test_a_hook_cancelled_as_it_is_audited_still_sends_its_events(
    database: Database, note_after_looking: type[Action], heard: list[str], cancel_as_audited: Any
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    cancel_as_audited("note.look", tasks)
    task = await ended(act(note_after_looking, org, via="rest"), tasks)

    assert heard == ["Ada"]
    assert await audited("note.look") == [("succeeded", None)]
    assert task.cancelled()


@pytest.mark.parametrize("refused", [False, True])
async def test_a_request_cancelled_as_its_connection_is_returned_still_sends_its_events(
    database: Database, save_and_tell: type[Action], refuse_with_follow_up: type[Action], heard: list[str],
    monkeypatch: pytest.MonkeyPatch, refused: bool,
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    provider = get_hooks().session
    assert provider is not None
    real = provider.release_request

    async def cancelled() -> None:
        tasks[0].cancel()
        await real()
        await asyncio.sleep(0)

    monkeypatch.setattr(provider, "release_request", cancelled)

    async def in_request() -> None:
        async with provider.request():
            await act(refuse_with_follow_up if refused else save_and_tell, org, via="rest")()

    task = await ended(in_request, tasks)

    assert heard == ["Ada"]
    assert await saved(org) == ["Ada"]
    assert task.cancelled()


async def test_a_search_index_update_ends_before_a_cancelled_context_does(
    database: Database, heard: list[str]
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    indexed: list[str] = []

    class External:
        """An external search backend. Its hooks on the sessions may be there already, from another test's app."""

        kind = "external"

        async def index(self, entries: list[Entry]) -> None:
            tasks[0].cancel()
            await seen_by(tasks[0])
            indexed.extend(entry.model for entry in entries)

    async def write() -> None:
        async with context(actor=SYSTEM, org=org) as ctx:
            await Customer(name="Ada", email="ada@example.com").save()
            ctx.search_changes.append(Entry("customer", 1, org, ("Ada",), {}))
            ctx.emit("customer.saved", "Ada")

    previous = get_hooks()
    install(replace(previous, search=cast(Any, SimpleNamespace(driver=External(), backend="stand-in"))))
    try:
        task = await ended(write, tasks)
    finally:
        install(previous)

    assert indexed == ["customer"] and heard == ["Ada"]
    assert task.cancelled()


async def test_the_cache_is_invalidated_before_a_context_cancelled_as_it_commits_ends(database: Database) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    invalidated: list[str] = []

    class Slow:
        async def invalidate_written(self, written: Any) -> None:
            for _ in range(20):
                await asyncio.sleep(0)
            invalidated.append("done")

    async def write() -> None:
        async with context(actor=SYSTEM, org=org) as ctx:
            await Customer(name="Ada", email="ada@example.com").save()
            ctx.invalidates.add((None, "customers"))

    previous = get_hooks()
    install(replace(previous, cache=cast(Any, Slow())))
    try:
        with commit_gate(database, cancelling(tasks)):
            tasks.append(asyncio.ensure_future(cast(Any, write())))
            await asyncio.wait({tasks[0]}, timeout=120)
            done = list(invalidated)
    finally:
        install(previous)

    assert tasks[0].cancelled() and done == ["done"]


# --- the 5 seconds -------------------------------------------------------------------------------------------


async def test_a_held_cancellation_gets_no_more_time_further_out() -> None:
    error = asyncio.CancelledError()
    held = context_module.Held(error)
    held.until = 1.0
    assert context_module.Held(held.error).until == 1.0


async def test_a_second_cancellation_of_an_anyio_scope_is_the_one_raised() -> None:
    """The scope takes back only its own, which it knows by its message."""
    held = context_module.Held(asyncio.CancelledError())
    scopes = asyncio.CancelledError("Cancelled via cancel scope")
    held.again(scopes)
    held.again(asyncio.CancelledError())
    assert held.error is scopes and not held.until


@pytest.mark.parametrize("answered", [True, False])
async def test_what_follows_a_commit_has_its_time_from_the_answer_on(
    database: Database, save_and_tell: type[Action], monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    """The wait for the commit used up what a cancellation has: the entry is still waited for."""
    if not answered:
        monkeypatch.setattr(session_module, "COMMIT_GRACE", 0.05)
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 0.0)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    written: list[str] = []
    previous = get_hooks()

    class Slow:
        async def record(self, entry: AuditRecord) -> None:
            for _ in range(20):
                await asyncio.sleep(0)
            written.append(entry.outcome)

    async def at_commit(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await seen_by(tasks[0])
        monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 60.0)
        if not answered:
            await asyncio.Event().wait()
        commit()

    install(replace(previous, audit=Slow()))
    try:
        with commit_gate(database, at_commit):
            tasks.append(asyncio.ensure_future(cast(Any, act(save_and_tell, org)())))
            await asyncio.wait({tasks[0]}, timeout=120)
            in_time = list(written)
    finally:
        install(previous)

    assert tasks[0].cancelled()
    assert in_time == ["succeeded" if answered else "unknown"]


@pytest.mark.parametrize("kind", ["action", "follow-up", "hook"])
async def test_an_entry_that_hangs_does_not_hold_a_call_cancelled_before_its_commit(
    database: Database, note_after_looking: type[Action], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 0.05)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release = asyncio.Event()

    async def stop() -> None:
        tasks[0].cancel()
        await asyncio.Event().wait()

    class Stopped(Action):
        """Never ends."""

        policy = "public"

        async def handle(self, ctx: Context, name: str) -> None:
            async def note(own: Context) -> None:
                await stop()

            if kind == "action":
                await stop()
            denied = PolicyDenied("no")
            denied.follow_ups.append(FollowUp(actor=SYSTEM, org=ctx.organization_id, label="note.refusal", work=note))
            raise denied

    async def hook(ctx: Context, finished: Finished) -> None:
        await stop()

    previous = get_hooks()
    sink = previous.audit
    assert sink is not None

    class Hanging:
        async def record(self, entry: AuditRecord) -> None:
            await release.wait()
            await sink.record(entry)

    after = (AfterAction(hook, name="note.look", reads=True),)
    install(replace(previous, audit=Hanging(), after_actions=after))
    try:
        call = act(note_after_looking, org, via="rest") if kind == "hook" else act(Stopped, org)
        task = await ended(call, tasks, within=30)
    finally:
        install(previous)
        release.set()
    await context_module.finish_left_behind()

    assert task.cancelled()
    label = {"action": "stopped", "follow-up": "note.refusal", "hook": "note.look"}[kind]
    assert await audited(label) == [("failed", "CancelledError")]


async def test_a_connection_that_cannot_be_returned_does_not_hold_a_cancelled_request(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 0.05)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release = asyncio.Event()
    provider = get_hooks().session
    assert provider is not None
    real = provider.release_request

    class Halted(Action):
        """Never ends."""

        policy = "public"

        async def handle(self, ctx: Context, name: str) -> None:
            tasks[0].cancel()
            await asyncio.Event().wait()

    async def hang() -> None:
        await release.wait()
        await real()

    monkeypatch.setattr(provider, "release_request", hang)
    task = await ended(act(Halted, org, via="rest"), tasks, within=30)
    release.set()
    await context_module.finish_left_behind()

    assert task.cancelled()


async def test_a_request_goes_on_with_another_session_after_a_commit_nobody_answers(
    database: Database, save_and_tell: type[Action], no_patience: None
) -> None:
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []

    async def silence(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await asyncio.Event().wait()

    async def in_request() -> None:
        provider = get_hooks().session
        assert provider is not None
        async with provider.request():
            with pytest.raises(asyncio.CancelledError):
                await act(save_and_tell, org, via="rest")()
            tasks[0].uncancel()
            await context_module.finish_left_behind()  # the connection given up is closed: it holds a lock on SQLite
            await act(save_and_tell, org, via="rest")()  # on the request's own session, as the first

    with commit_gate(database, silence):
        task = await ended(in_request, tasks)

    assert task.exception() is None
    assert await saved(org) == ["Ada"]


@pytest.mark.parametrize("kind", ["follow-up", "hook"])
async def test_an_entry_that_hangs_does_not_hold_a_call_cancelled_as_it_commits(
    database: Database, note_after_looking: type[Action], refuse_with_follow_up: type[Action],
    monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 0.05)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release = asyncio.Event()
    label = "note.look" if kind == "hook" else "note.refusal"
    previous = get_hooks()
    sink = previous.audit
    assert sink is not None

    class Hanging:
        async def record(self, entry: AuditRecord) -> None:
            if entry.action == label:
                await release.wait()
            await sink.record(entry)

    install(replace(previous, audit=Hanging()))
    try:
        call = act(note_after_looking, org, via="rest") if kind == "hook" else act(refuse_with_follow_up, org)
        with commit_gate(database, cancelling(tasks)):
            task = await ended(call, tasks, within=30)
    finally:
        install(previous)
        release.set()
    await context_module.finish_left_behind()

    assert task.cancelled()
    assert await audited(label) == [("succeeded", None)]


async def test_a_cache_that_hangs_does_not_hold_a_context_cancelled_as_it_commits(
    database: Database, heard: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(context_module, "AFTER_COMMIT_GRACE", 0.05)
    org = await make_org()
    tasks: list[asyncio.Task[Any]] = []
    release = asyncio.Event()

    class Hanging:
        async def invalidate_written(self, written: Any) -> None:
            await release.wait()

    async def write() -> None:
        async with context(actor=SYSTEM, org=org) as ctx:
            await Customer(name="Ada", email="ada@example.com").save()
            ctx.invalidates.add((None, "customers"))
            ctx.emit("customer.saved", "Ada")

    previous = get_hooks()
    install(replace(previous, cache=cast(Any, Hanging())))
    try:
        with commit_gate(database, cancelling(tasks)):
            task = await ended(write, tasks, within=30)
    finally:
        install(previous)
        release.set()
    await context_module.finish_left_behind()

    assert task.cancelled() and heard == ["Ada"]
