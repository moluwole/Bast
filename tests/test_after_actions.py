"""After-action hooks (17tnw2bv7e8): `Bast(after_actions=[AfterAction(work, ...)])` runs `work(ctx, finished)` once a
door's action has succeeded, been audited and released the request's connection, in a writable context of its own
(the call's actor and organization), committed and audited as a failed action's follow-up is.

- Every door (REST, GraphQL, the MCP tool door, the `/realtime` WebSocket), never an internal call or a job.
- Mutating actions only, unless `reads=True`; succeeded actions only; signed-in callers only, unless
  `anonymous=True`.
- `every=`: once per actor and organization within the window, in this process; a run that raises uses its turn, a
  cancelled one gives it back.
- A hook that fails is logged and audited as failed; the action's answer stands. All of a call's hooks share one
  time limit. A cancelled hook is audited, and the committed events still go out.

On the test database (SQLite file, or `TEST_DATABASE_URL`).
"""

import asyncio
import logging
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

import bast
from bast import Action, AfterAction, Bast, Context, Finished, Job, Model, Settings
from bast import _after_actions
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth.models import User
from bast.database import engine as bast_db
from bast.errors import ConfigurationError, PolicyDenied
from bast.jobs import run_pending
from bast.organizations.models import Organization
from bast.pipeline import run_action
from bast.actions import registry as actions
from bast.testing import TestClient, Via
from bast.testing.database import create_tables, drop_tables, test_database_url

FEATURES = ("database", "auth", "organizations", "audit", "jobs", "mcp", "realtime")
DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "websocket")
SYSTEM = system("test")

type Work = Callable[[Context, Finished], Awaitable[None]]


class Seen:
    """What the hooks saw: `(finished, actor id, org, read_only)` per run."""

    runs: list[tuple[Finished, str | None, int | None, bool]] = []  # noqa: RUF012
    visit: type[Model] | None = None  # the test's tenant model, as `define` declared it


async def stamp(ctx: Context, finished: Finished) -> None:
    """Record the run, and write: the acting user's name becomes `active-<n>`."""
    Seen.runs.append((finished, ctx.actor.id, ctx.organization_id, ctx.read_only))
    if ctx.actor.type == "user" and ctx.actor.id is not None:
        user = await User.find(int(ctx.actor.id))
        assert user is not None
        user.name = f"active-{len(Seen.runs)}"
        await user.save()


async def look(ctx: Context, finished: Finished) -> None:
    """Record the run; write nothing."""
    Seen.runs.append((finished, ctx.actor.id, ctx.organization_id, ctx.read_only))


async def fail(ctx: Context, finished: Finished) -> None:
    Seen.runs.append((finished, ctx.actor.id, ctx.organization_id, ctx.read_only))
    raise RuntimeError("hook failed")


def define() -> None:
    """The test's model, actions and job (inside the test's registry snapshots)."""

    class AaVisit(Model):
        """An organization's row (a tenant model): what a hook writes in the call's organization."""

        note: str
        organization_id: int

    Seen.visit = AaVisit

    class AaRead(Action):
        """Read nothing in particular."""

        policy = "authenticated"
        mutates = False
        tool = True
        path = "/aa/read"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {"ok": True}

    class AaWrite(Action):
        """A mutating action that writes nothing."""

        policy = "authenticated"
        tool = True
        path = "/aa/write"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {"ok": True}

    class AaEmit(Action):
        """Emit `aa.action`."""

        policy = "authenticated"
        path = "/aa/emit"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            ctx.emit("aa.action", "action")
            return {"ok": True}

    class AaCatchesItsWrite(Action):
        """A read that tries to write, and catches the refusal: audited "failed", though it answers."""

        policy = "authenticated"
        mutates = False
        path = "/aa/catches"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            try:
                await AaVisit(note="no", organization_id=ctx.organization_id or 0).save()
            except ConfigurationError:
                pass
            return {"ok": True}

    class AaRefuse(Action):
        """Always refused."""

        policy = "authenticated"
        mutates = False
        tool = True
        path = "/aa/refuse"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            raise PolicyDenied("no")

    class AaJob(Job):
        """A job: not a door call."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            return None

    class AaQueue(Action):
        """Queue `AaJob`."""

        policy = "authenticated"
        path = "/aa/queue"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            await AaJob.dispatch()
            return {"ok": True}

    class AaInner(Action):
        """Run `aa_write` from code (`via="internal"`)."""

        policy = "authenticated"
        path = "/aa/inner"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return await run_action(actions["aa_write"], {}, actor=ctx.actor, organization_id=ctx.organization_id, via="internal")

    class AaPublic(Action):
        """A read anyone may call (in no organization: a public action ignores the organization header)."""

        policy = "public"
        mutates = False
        path = "/aa/public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {"ok": True}

    del AaCatchesItsWrite, AaRead, AaWrite, AaEmit, AaRefuse, AaQueue, AaInner, AaPublic


type Build = Callable[..., Any]


@pytest.fixture
async def build(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Build]:
    """`async with build(AfterAction(...), ...) as (client, ada, acme)`: an app with every door and the hooks,
    Ada signed in as a member of Acme."""
    Seen.runs = []
    define()

    @asynccontextmanager
    async def make(*hooks: AfterAction) -> AsyncGenerator[tuple[TestClient, User, Organization]]:
        configured = settings.model_copy(update={"database_url": test_database_url(tmp_path), "queue_driver": "memory"})
        app = Bast(features=FEATURES, settings=configured, after_actions=list(hooks))
        engine = app.database.engine
        try:
            await create_tables(engine)
            async with TestClient(app) as client:
                acme = await client.orgs.create("Acme")
                ada = await client.users.create(email="ada@example.test", name="Ada", org=acme, role="member")
                yield client.as_user(ada, acme), ada, acme
        finally:
            try:
                await drop_tables(engine)
            finally:
                await engine.dispose()
                bast_db.reset()

    yield make


async def _name(user: User) -> str:
    async with context(actor=SYSTEM, org=None):
        found = await User.find(user.id)
        assert found is not None
        return found.name


async def _entries(action: str) -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return [entry for entry in await AuditEntry.query().order_by("id").get() if entry.action == action]


# --- every door, reads opted in ------------------------------------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_a_read_on_every_door_runs_the_hook_once_and_its_write_is_committed(build: Build, via: Via) -> None:
    async with build(AfterAction(stamp, reads=True)) as (client, ada, acme):
        assert (await client.call("aa_read", via=via)).ok() == {"ok": True}
        assert [(f.action, f.via, f.actor.id, f.organization_id) for f, *_ in Seen.runs] == [
            ("aa_read", via, str(ada.id), acme.id)
        ]
        _, actor_id, org, read_only = Seen.runs[0]
        assert (actor_id, org, read_only) == (str(ada.id), acme.id, False)  # the call's actor and org, writable
        assert await _name(ada) == "active-1"


@pytest.mark.parametrize("via", DOORS)
async def test_a_mutating_action_runs_the_hook_without_reads(build: Build, via: Via) -> None:
    async with build(AfterAction(look)) as (client, _, _acme):
        (await client.call("aa_write", via=via)).ok()
        assert [f.action for f, *_ in Seen.runs] == ["aa_write"]


async def test_a_read_does_not_run_the_hook_unless_it_opts_in(build: Build) -> None:
    async with build(AfterAction(look)) as (client, _, _acme):
        (await client.call("aa_read", via="rest")).ok()
        assert Seen.runs == []


# --- only succeeded door calls, signed-in callers -------------------------------------------------------------


async def test_a_refused_action_does_not_run_the_hook(build: Build) -> None:
    async with build(AfterAction(look, reads=True)) as (client, _, _acme):
        assert (await client.call("aa_refuse", via="rest")).error == "forbidden"
        assert Seen.runs == []


async def test_an_internal_call_and_a_job_do_not_run_the_hook(build: Build) -> None:
    async with build(AfterAction(look, reads=True)) as (client, _, _acme):
        (await client.call("aa_read", via="internal")).ok()
        assert Seen.runs == []
        (await client.call("aa_inner", via="rest")).ok()  # its nested `aa_write` is internal
        assert [f.action for f, *_ in Seen.runs] == ["aa_inner"]
        (await client.call("aa_queue", via="rest")).ok()
        assert await run_pending() == 1
        assert [f.action for f, *_ in Seen.runs] == ["aa_inner", "aa_queue"]


async def test_an_anonymous_caller_is_skipped_unless_the_hook_opts_in(build: Build) -> None:
    async with build(AfterAction(look, reads=True), AfterAction(look, reads=True, anonymous=True, name="look_all")) as (
        client,
        _,
        _acme,
    ):
        (await client.anonymous().call("aa_public", via="rest")).ok()
        assert [(f.action, f.actor.type) for f, *_ in Seen.runs] == [("aa_public", "anonymous")]
        (await client.call("aa_public", via="rest")).ok()  # a signed-in caller: both run, in no organization
        assert [(f.action, f.actor.type, f.organization_id) for f, *_ in Seen.runs][1:] == [
            ("aa_public", "user", None),
            ("aa_public", "user", None),
        ]


async def test_hooks_run_in_order(build: Build) -> None:
    order: list[str] = []

    async def first(ctx: Context, finished: Finished) -> None:
        order.append("first")

    async def second(ctx: Context, finished: Finished) -> None:
        order.append("second")

    async with build(AfterAction(first), AfterAction(second)) as (client, _, _acme):
        (await client.call("aa_write", via="rest")).ok()
    assert order == ["first", "second"]


async def test_the_hooks_events_are_dispatched_after_the_actions(build: Build) -> None:
    delivered: list[str] = []

    async def record(payload: str) -> None:
        delivered.append(payload)

    async def emit(ctx: Context, finished: Finished) -> None:
        ctx.emit("aa.hook", "hook")

    bast.on("aa.action")(record)
    bast.on("aa.hook")(record)
    async with build(AfterAction(emit)) as (client, _, _acme):
        (await client.call("aa_emit", via="rest")).ok()
    assert delivered == ["action", "hook"]


# --- the debounce ---------------------------------------------------------------------------------------------


async def test_every_runs_once_per_actor_and_org_within_the_window(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(_after_actions, "_now", lambda: clock[0])
    async with build(AfterAction(look, reads=True, every=timedelta(minutes=5))) as (client, _, acme):
        for _ in range(3):
            (await client.call("aa_read", via="rest")).ok()
        (await client.call("aa_read", via="graphql")).ok()
        assert len(Seen.runs) == 1
        bob = await client.users.create(email="bob@example.test", name="Bob", org=acme, role="member")
        (await client.as_user(bob, acme).call("aa_read", via="rest")).ok()  # another actor: its own window
        assert len(Seen.runs) == 2
        clock[0] += 300.0  # the window has passed
        (await client.call("aa_read", via="rest")).ok()
        assert len(Seen.runs) == 3


async def test_a_run_that_raises_uses_its_turn(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hook failing every time is not run on every call: the window holds."""
    monkeypatch.setattr(_after_actions, "_now", lambda: 1000.0)
    async with build(AfterAction(fail, reads=True, every=timedelta(minutes=5))) as (client, _, _acme):
        (await client.call("aa_read", via="rest")).ok()
        (await client.call("aa_read", via="rest")).ok()
        assert len(Seen.runs) == 1


async def test_a_cancelled_run_gives_its_turn_back(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_after_actions, "_now", lambda: 1000.0)
    cancel = [True]

    async def maybe_cancel(ctx: Context, finished: Finished) -> None:
        Seen.runs.append((finished, ctx.actor.id, ctx.organization_id, ctx.read_only))
        if cancel.pop():
            raise asyncio.CancelledError()

    async with build(AfterAction(maybe_cancel, reads=True, every=timedelta(minutes=5), name="maybe")) as (client, _, _acme):
        with pytest.raises(asyncio.CancelledError):
            await client.call("aa_read", via="rest")
        cancel.append(False)
        (await client.call("aa_read", via="rest")).ok()
        assert len(Seen.runs) == 2


async def test_the_debounce_is_bounded(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    """Past `DEBOUNCE_LIMIT` actors, the oldest is forgotten: it may run again inside its window, never unbounded memory."""
    monkeypatch.setattr(_after_actions, "_now", lambda: 1000.0)
    monkeypatch.setattr(_after_actions, "DEBOUNCE_LIMIT", 1)
    async with build(AfterAction(look, reads=True, every=timedelta(minutes=5))) as (client, _, acme):
        bob = await client.users.create(email="bob@example.test", name="Bob", org=acme, role="member")
        as_bob = client.as_user(bob, acme)
        (await client.call("aa_read", via="rest")).ok()
        (await as_bob.call("aa_read", via="rest")).ok()  # forgets Ada
        (await client.call("aa_read", via="rest")).ok()
        assert len(Seen.runs) == 3


# --- audit and failures ---------------------------------------------------------------------------------------


async def test_a_hook_that_wrote_is_audited_once_under_its_name(build: Build) -> None:
    async with build(AfterAction(stamp, reads=True, name="members.stamp_active")) as (client, ada, acme):
        (await client.call("aa_read", via="rest")).ok()
        [entry] = await _entries("members.stamp_active")
    assert (entry.actor_type, entry.actor_id, entry.organization_id) == ("user", str(ada.id), acme.id)
    assert (entry.via, entry.outcome, entry.error) == ("rest", "succeeded", None)


async def test_a_hook_that_wrote_nothing_is_not_audited(build: Build) -> None:
    async with build(AfterAction(look, reads=True)) as (client, _, _acme):
        (await client.call("aa_read", via="rest")).ok()
        assert await _entries("look") == []


async def test_a_failing_hook_is_logged_and_audited_and_the_answer_stands(
    build: Build, caplog: pytest.LogCaptureFixture
) -> None:
    async def after_fail(ctx: Context, finished: Finished) -> None:
        Seen.runs.append((finished, ctx.actor.id, ctx.organization_id, ctx.read_only))

    with caplog.at_level(logging.ERROR, logger="bast.after_actions"):
        async with build(AfterAction(fail, reads=True), AfterAction(after_fail, reads=True)) as (client, ada, _acme):
            assert (await client.call("aa_read", via="rest")).ok() == {"ok": True}
            assert len(Seen.runs) == 2  # the next hook still ran
            [entry] = await _entries("fail")
            assert await _name(ada) == "Ada"
    assert (entry.outcome, entry.error) == ("failed", "RuntimeError")
    assert any("After-action hook 'fail' failed" in record.getMessage() for record in caplog.records)


# --- where it runs, what it writes --------------------------------------------------------------------------------


async def test_a_page_runs_the_hook_as_the_signed_in_member(
    tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.views.support import browser, built_app, make_world, sign_in

    monkeypatch.chdir(tmp_path)  # the pages' templates and static files are written to the working directory
    Seen.runs = []
    async for app in built_app(tmp_path, options={"after_actions": [AfterAction(look, reads=True)]}):
        world = await make_world()
        async with browser(app) as client:
            await sign_in(client, "solo@x.io")
            assert (await client.get("/customers")).status_code == 200
        assert [(f.action, f.via, f.organization_id) for f, *_ in Seen.runs] == [("list_customers", "page", world.org)]


async def test_the_hook_writes_in_the_call_s_organization(build: Build) -> None:
    async def visit(ctx: Context, finished: Finished) -> None:
        assert Seen.visit is not None
        await Seen.visit(note=finished.action).save()  # pyright: ignore[reportCallIssue]  # no organization given

    async with build(AfterAction(visit, reads=True)) as (client, _, acme):
        (await client.call("aa_read", via="rest")).ok()
        async with context(actor=SYSTEM, org=None) as ctx:
            rows = (await ctx.session.execute(sa.text("SELECT note, organization_id FROM aa_visits"))).all()
    assert [tuple(row) for row in rows] == [("aa_read", acme.id)]


async def test_each_graphql_root_field_is_a_call(build: Build) -> None:
    async with build(AfterAction(look, reads=True)) as (client, _, _acme):
        body = await client.graphql("{ a: aaRead b: aaRead }")
        assert "errors" not in body, body
        assert [f.action for f, *_ in Seen.runs] == ["aa_read", "aa_read"]


async def test_an_action_audited_failed_for_a_caught_write_does_not_run_the_hook(build: Build) -> None:
    async with build(AfterAction(look, reads=True)) as (client, _, _acme):
        assert (await client.call("aa_catches_its_write", via="rest")).ok() == {"ok": True}
        assert Seen.runs == []


# --- time and cancellation ------------------------------------------------------------------------------------


async def test_the_hooks_share_one_time_limit(build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(_after_actions, "AFTER_ACTIONS_TIMEOUT", 0.2)

    async def slow(ctx: Context, finished: Finished) -> None:
        await asyncio.sleep(5)

    with caplog.at_level(logging.ERROR, logger="bast.after_actions"):
        async with build(AfterAction(slow, reads=True), AfterAction(look, reads=True)) as (client, _, _acme):
            assert (await client.call("aa_read", via="rest")).ok() == {"ok": True}
            [entry] = await _entries("slow")
            assert Seen.runs == []  # `look` came after the time ran out
    assert (entry.outcome, entry.error) == ("failed", "TimeoutError")
    assert any("After-action hook 'look' skipped" in record.getMessage() for record in caplog.records)


async def test_a_cancelled_hook_is_audited_and_the_committed_events_still_go(build: Build) -> None:
    delivered: list[str] = []

    async def record(payload: str) -> None:
        delivered.append(payload)

    async def emit(ctx: Context, finished: Finished) -> None:
        ctx.emit("aa.hook", "hook")

    async def cancelled(ctx: Context, finished: Finished) -> None:
        raise asyncio.CancelledError()

    bast.on("aa.action")(record)
    bast.on("aa.hook")(record)
    async with build(AfterAction(emit), AfterAction(cancelled)) as (client, _, _acme):
        with pytest.raises(asyncio.CancelledError):
            await client.call("aa_emit", via="rest")
        [entry] = await _entries("cancelled")
    assert (entry.outcome, entry.error) == ("failed", "CancelledError")
    assert delivered == ["action", "hook"]


# --- configuration --------------------------------------------------------------------------------------------


def test_the_work_must_be_an_async_function() -> None:
    def sync(ctx: Context, finished: Finished) -> None: ...

    with pytest.raises(ConfigurationError, match="async function"):
        AfterAction(sync)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("every", [timedelta(0), timedelta(seconds=-1)])
def test_every_must_be_a_positive_window(every: timedelta) -> None:
    with pytest.raises(ConfigurationError, match="every"):
        AfterAction(look, every=every)


def test_the_name_must_fit_the_audit_log() -> None:
    with pytest.raises(ConfigurationError, match="name"):
        AfterAction(look, name="x" * 500)


def test_after_actions_must_be_after_action_entries(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="AfterAction"):
        Bast(features=(), settings=settings.model_copy(update={"database_url": None}), after_actions=[look])  # pyright: ignore[reportArgumentType]


def test_after_actions_need_the_database(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="database"):
        Bast(features=(), settings=settings.model_copy(update={"database_url": None}), after_actions=[AfterAction(look)])


def test_after_actions_are_read_from_config_app(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    package = tmp_path / "aa_config"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text(
        "from bast import AfterAction\n"
        "from tests.test_after_actions import look\n"
        "after_actions = [AfterAction(look, reads=True)]\n"
    )
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    try:
        app = Bast(features=("database",), settings=settings, config_package="aa_config")
        assert [hook.name for hook in app.after_actions] == ["look"]
    finally:
        sys.modules.pop("aa_config.app", None)
        sys.modules.pop("aa_config", None)
        bast_db.reset()


def test_a_config_app_value_that_is_not_a_list_is_refused(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    package = tmp_path / "aa_bad_config"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text("from tests.test_after_actions import look\nafter_actions = look\n")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    try:
        with pytest.raises(ConfigurationError, match="after_actions must be a list of AfterAction"):
            Bast(features=("database",), settings=settings, config_package="aa_bad_config")
    finally:
        sys.modules.pop("aa_bad_config.app", None)
        sys.modules.pop("aa_bad_config", None)
        bast_db.reset()


def test_exported_from_bast() -> None:
    assert bast.AfterAction is AfterAction and bast.Finished is Finished
