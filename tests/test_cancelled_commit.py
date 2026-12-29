"""A call cancelled once its COMMIT has started is recorded as what happened (17tnw2bwgrd).

The commit is waited for, for `COMMIT_GRACE` seconds at most: saved, the call is audited "succeeded" and its events go
out; refused, "failed"; not answered, "unknown". The cancellation then reaches whoever sent it, unless it was a time
limit of Bast's own, which a commit that succeeded has met.

The moment of each cancel is controlled, never timed (`tests.support.held_commit`).
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from bast import Action, Context
from bast._after_actions import AfterAction, Finished
from bast._context import context, system
from bast.actions import spec_for
from bast.audit import AuditEntry
from bast.database import Database
from bast.database import session as session_module
from bast.errors import FollowUp, PolicyDenied
from bast.events import on
from bast.hooks import AuditRecord, get_hooks, install
from bast.pipeline import run_action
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


@pytest.fixture
def end_limit() -> Iterator[Callable[["asyncio.Task[Any]"], None]]:
    with time_limits() as end:
        yield end


@pytest.fixture
def no_patience(patience: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_module, "COMMIT_GRACE", 0.05)


async def ended(work: Callable[[], Awaitable[object]], tasks: "list[asyncio.Task[Any]]") -> "asyncio.Task[Any]":
    """`work()` run to its end in a task of its own, which is in `tasks` before it starts."""

    async def run() -> object:
        return await work()

    task = asyncio.ensure_future(run())
    tasks.append(task)
    await asyncio.wait({task}, timeout=120)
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
            await act(save_and_tell, org)()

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
