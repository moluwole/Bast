"""Work a refusal carries (`BastError.after_rollback`): the pipeline runs it after it has rolled the
action's context back, in a context of its own (committed, audited under its own label), before it
audits the action. Nothing the action wrote survives, on the REST door or the internal one: an action
cannot end its transaction itself and keep writing. Refresh revokes a reused token's family this way.
"""

import asyncio
import math
import os
import time
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import event as sa_event, text
from sqlalchemy.ext.asyncio import AsyncSession

from bast import Action, Bast, Context, Settings, events
from bast import pipeline
from bast._context import AFTER_COMMIT_GRACE, ANONYMOUS, context, system
from bast.actions import registry as actions, spec_for
from bast.audit import AuditEntry
from bast.auth import RefreshToken, User, decode_access_token
from bast.database import engine as bast_db, odbc
from bast.database.odbc import STOP_GRACE
from bast.database.session import COMMIT_GRACE
from bast.errors import BastError, ConfigurationError, NotFound, PolicyDenied, Unauthenticated
from bast.models import registry
from bast.pipeline import run_action
from tests.conftest import ALL_FEATURES

SYSTEM = system("test")
APP_MODULE = "tests.apps.minishop"
PASSWORD = "correct horse battery staple"
FOLLOW_UPS: list[str] = []
SEEN: list[Any] = []


async def _raise(error: BaseException) -> None:
    raise error


async def _write_user(name: str) -> None:
    await User(email=f"{name}@example.com", password_hash="x", name=name).save()


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(APP_MODULE, None)

    class RefuseAfterWriting(Action):
        """Write a user, then refuse, carrying work that writes another."""

        policy = "public"
        path = "/refuse-after-writing"

        async def handle(self, ctx: Context, label: str) -> dict[str, Any]:
            await _write_user(f"{label}-in-action")

            async def follow_up(own: Context) -> None:
                await _write_user(f"{label}-follow-up")

            raise Unauthenticated("refused").after_rollback(follow_up, actor=system("test-follow-up"), label="test.follow_up")

    class SlowFollowUp(Action):
        """Refuse with a follow-up that writes, then takes `seconds`."""

        policy = "public"

        async def handle(self, ctx: Context, seconds: float) -> dict[str, Any]:
            async def follow_up(own: Context) -> None:
                await _write_user("slow-follow-up")
                FOLLOW_UPS.append("started")
                await asyncio.sleep(seconds)

            raise Unauthenticated("refused").after_rollback(follow_up, actor=system("test-follow-up"), label="test.slow")

    class Interrupted(BaseException):
        """Not an Exception: what a follow-up must not let skip the action's audit entry."""

    class InterruptingFollowUp(Action):
        """Refuse with a follow-up that raises a BaseException."""

        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            async def follow_up(own: Context) -> None:
                raise Interrupted()

            raise Unauthenticated("refused").after_rollback(follow_up, actor=system("test-follow-up"), label="test.interrupting")

    class FailingFollowUp(Action):
        """Refuse with a follow-up that fails before writing anything."""

        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            async def follow_up(own: Context) -> None:
                raise RuntimeError("boom")

            raise Unauthenticated("refused").after_rollback(follow_up, actor=system("test-follow-up"), label="test.failing")

    class Inner(Action):
        """Refuse with a follow-up that counts its runs."""

        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            async def follow_up(own: Context) -> None:
                FOLLOW_UPS.append("inner")

            raise Unauthenticated("refused").after_rollback(follow_up, actor=system("test-follow-up"), label="test.inner")

    class Outer(Action):
        """Run Inner through the pipeline: its refusal passes through this action's pipeline too."""

        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return await run_action(actions["inner"], {}, actor=SYSTEM, organization_id=None, via="internal")

    class EmittingFollowUp(Action):
        """Refuse with a follow-up that writes and emits an event."""

        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            async def follow_up(own: Context) -> None:
                await _write_user("emitting")
                own.emit("test.followed_up", "payload")

            raise Unauthenticated("refused").after_rollback(follow_up, actor=system("test-follow-up"), label="test.emitting")

    class TwoFollowUps(Action):
        """Refuse with two follow-ups, each writing and emitting; `mode` slows or stalls them."""

        policy = "public"

        async def handle(self, ctx: Context, mode: str) -> dict[str, Any]:
            async def first(own: Context) -> None:
                FOLLOW_UPS.append("first")
                await _write_user("first")
                own.emit("test.followed_up", "first")
                if mode == "slow":
                    await asyncio.sleep(0.25)

            async def second(own: Context) -> None:
                FOLLOW_UPS.append("second")
                await _write_user("second")
                if mode == "slow":
                    await asyncio.sleep(0.25)
                if mode == "stall":
                    await asyncio.sleep(30)

            async def third(own: Context) -> None:
                FOLLOW_UPS.append("third")

            raise (
                Unauthenticated("refused")
                .after_rollback(first, actor=system("test-follow-up"), label="test.first")
                .after_rollback(second, actor=system("test-follow-up"), label="test.second")
                .after_rollback(third, actor=system("test-follow-up"), label="test.third")
            )

    class LateRefusal(Action):
        """Refuse with almost all of its time limit spent; the follow-up is quick."""

        policy = "public"

        async def handle(self, ctx: Context, spend: float, pause: float = 0.0) -> dict[str, Any]:
            await asyncio.sleep(spend)

            async def follow_up(own: Context) -> None:
                await asyncio.sleep(pause)
                await _write_user("late")

            raise Unauthenticated("refused").after_rollback(follow_up, actor=system("test-follow-up"), label="test.late")

    def _counting(name: str) -> Any:
        async def follow_up(own: Context) -> None:
            FOLLOW_UPS.append(name)
            await _write_user(name)

        return follow_up

    class RecoversThenTimesOut(Action):
        """Probe A: catches its own refusal and recovers; its time limit then ends in the fallback."""

        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            try:
                raise Unauthenticated("refused").after_rollback(
                    _counting("caught"), actor=system("test-follow-up"), label="test.caught"
                )
            except Unauthenticated:
                await asyncio.sleep(30)  # the fallback, cut short by the time limit
            return {}

    class ConvertsTheRefusal(Action):
        """Probe C: turns a refusal into another error inside the except block."""

        policy = "public"

        async def handle(self, ctx: Context, carry: bool) -> dict[str, Any]:
            try:
                raise Unauthenticated("refused").after_rollback(
                    _counting("original"), actor=system("test-follow-up"), label="test.original"
                )
            except Unauthenticated:
                converted = NotFound("gone")
                if carry:
                    converted.after_rollback(_counting("converted"), actor=system("test-follow-up"), label="test.converted")
                raise converted from None

    class RefusesInATaskGroup(Action):
        """Probe F: the refusal leaves the action inside an ExceptionGroup."""

        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            async def child() -> None:
                raise Unauthenticated("refused").after_rollback(
                    _counting("grouped"), actor=system("test-follow-up"), label="test.grouped"
                )

            async with asyncio.TaskGroup() as group:
                group.create_task(child())
            return {}

    class RefusesInGroups(Action):
        """What leaves the action is an exception group, shaped by `shape`: one refusal from a TaskGroup
        child (`not_found`, `denied`), one through nested TaskGroups (`nested`), two refusals (`several`),
        or one error that is not a refusal (`plain`). Each refusal carries a follow-up of its own."""

        policy = "public"
        path = "/refuses-in-groups"

        async def handle(self, ctx: Context, shape: str) -> dict[str, Any]:
            def refusal(kind: type[BastError], name: str) -> BastError:
                return kind("refused").after_rollback(_counting(name), actor=system("test-follow-up"), label=f"test.{name}")

            async def child() -> None:
                if shape == "not_found":
                    raise refusal(NotFound, "grouped-not-found")
                if shape == "denied":
                    raise refusal(PolicyDenied, "grouped-denied")
                if shape == "nested":
                    async with asyncio.TaskGroup() as inner:
                        inner.create_task(_raise(refusal(Unauthenticated, "grouped-nested")))
                if shape == "several":
                    raise ExceptionGroup(
                        "several", [refusal(NotFound, "grouped-first"), refusal(Unauthenticated, "grouped-second")]
                    )
                if shape == "plain":
                    raise RuntimeError("not a refusal")
                if shape == "caused":
                    try:
                        raise LookupError("the refusal's own cause")
                    except LookupError as cause:
                        raise refusal(NotFound, "grouped-caused") from cause

            async with asyncio.TaskGroup() as group:
                group.create_task(child())
            return {}

    class RefusesWhenItsStatementIsCutOff(Action):
        """SQL Server: a slow statement locks a user's row and is cancelled; the refusal's follow-up needs that row."""

        policy = "public"

        async def handle(self, ctx: Context, user: int) -> dict[str, Any]:
            async def rename(own: Context) -> None:
                found = await User.find_or_fail(user)
                found.name = "renamed"
                await found.save()

            try:
                async with asyncio.timeout(0.5):
                    await ctx.session.execute(
                        text("UPDATE users SET name = 'cut off' WHERE id = :id; WAITFOR DELAY '00:00:08'"), {"id": user}
                    )
            except TimeoutError:
                raise Unauthenticated("refused").after_rollback(
                    rename, actor=system("test-follow-up"), label="test.rename"
                ) from None
            return {}

    class Hangs(Action):
        """Never finishes on its own: cancelled by the test."""

        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            await _write_user("hanging")
            FOLLOW_UPS.append("hanging")
            await asyncio.sleep(30)
            return {}

    class RefusesWithoutFollowUp(Action):
        """Write a user, then refuse without a follow-up."""

        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            await _write_user("no-follow-up")
            raise Unauthenticated("refused")

    class RefusesAtCommit(Action):
        """The refusal comes from a flush listener while the action's context commits, after it left."""

        policy = "public"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            def refuse(session: Any, flush_context: Any, instances: Any) -> None:
                raise Unauthenticated("refused").after_rollback(
                    _counting("at-commit"), actor=system("test-follow-up"), label="test.at_commit"
                )

            await ctx.session.execute(text("SELECT 1"))  # its transaction has begun
            sa_event.listen(ctx.session.sync_session, "before_flush", refuse, once=True)
            ctx.session.add(User(email="pending@example.com", password_hash="x", name="pending"))
            return {}

    @events.on("test.followed_up")
    async def seen(payload: Any) -> None:  # pyright: ignore[reportUnusedFunction]
        SEEN.append(await _audit())

    globals()["Interrupted"] = Interrupted
    FOLLOW_UPS.clear()
    SEEN.clear()

    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/follow_up.db"
    settings = Settings(database_url=url, app_key=SecretStr("follow-up-tests-secret-key-32-bytes"))
    built = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=settings)
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def registry_spec(name: str) -> Any:
    return actions[name]


async def _names() -> set[str]:
    async with context(actor=SYSTEM, org=None):
        return {user.name for user in await User.query().get()}


async def _audit() -> list[tuple[str, str, str | None]]:
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.query().order_by("id").get()
    return [(e.action, e.outcome, e.error) for e in entries]


async def test_follow_up_runs_after_the_rollback_on_the_internal_door(app: Bast) -> None:
    with pytest.raises(Unauthenticated):
        await run_action(
            registry_spec("refuse_after_writing"), {"label": "internal"}, actor=SYSTEM, organization_id=None, via="internal"
        )
    assert await _names() == {"internal-follow-up"}
    assert await _audit() == [
        ("test.follow_up", "succeeded", None),
        ("refuse_after_writing", "failed", "Unauthenticated"),
    ]


async def test_follow_up_runs_after_the_rollback_on_the_rest_door(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/refuse-after-writing", json={"label": "rest"})
    assert response.status_code == 401
    assert await _names() == {"rest-follow-up"}
    assert await _audit() == [
        ("test.follow_up", "succeeded", None),
        ("refuse_after_writing", "failed", "Unauthenticated"),
    ]


@pytest.mark.parametrize("door", ["rest", "internal"])
async def test_refresh_reuse_revokes_the_family_on_every_door(client: httpx.AsyncClient, door: str) -> None:
    registered = await client.post(
        "/api/auth/register",
        json={"email": "ada@example.com", "password": PASSWORD, "name": "Ada", "organization_name": "Acme"},
    )
    assert registered.status_code in (200, 201), registered.text
    first = registered.json()
    user_id = decode_access_token(first["access_token"])
    rotated = await client.post("/api/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert rotated.status_code == 200

    if door == "rest":
        reused = await client.post("/api/auth/refresh", json={"refresh_token": first["refresh_token"]})
        assert reused.status_code == 401
    else:
        from bast.auth.actions import Refresh

        with pytest.raises(Unauthenticated):
            await run_action(
                spec_for(Refresh), {"refresh_token": first["refresh_token"]}, actor=ANONYMOUS, organization_id=None, via="internal"
            )

    async with context(actor=SYSTEM, org=None):
        tokens = await RefreshToken.where(user_id=user_id).get()
    assert len(tokens) == 2 and all(t.revoked_at is not None for t in tokens)
    assert (await _audit())[-2:] == [
        ("auth.revoke_refresh_tokens", "succeeded", None),
        ("refresh", "failed", "Unauthenticated"),
    ]



def _internal(name: str, payload: dict[str, Any] | None = None, **options: Any) -> Any:
    return run_action(actions[name], payload or {}, actor=SYSTEM, organization_id=None, via="internal", **options)


async def test_a_cancelled_follow_up_still_audits_the_action(app: Bast) -> None:
    task = asyncio.create_task(_internal("slow_follow_up", {"seconds": 30}))
    while "started" not in FOLLOW_UPS:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    audit = await _audit()
    assert ("slow_follow_up", "failed", "Unauthenticated") in audit
    assert ("test.slow", "failed", "CancelledError") in audit


async def test_a_base_exception_in_a_follow_up_still_audits_the_action(app: Bast) -> None:
    with pytest.raises(globals()["Interrupted"]):
        await _internal("interrupting_follow_up")
    audit = await _audit()
    assert audit[-1] == ("interrupting_follow_up", "failed", "Unauthenticated")
    assert ("test.interrupting", "failed", "Interrupted") in audit


async def test_a_failed_follow_up_is_audited_even_without_writes(app: Bast) -> None:
    with pytest.raises(Unauthenticated):
        await run_action(actions["failing_follow_up"], {}, actor=SYSTEM, organization_id=None, via="rest")
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.query().order_by("id").get()
    follow_up = [(e.action, e.outcome, e.error, e.actor_type, e.actor_id, e.via) for e in entries]
    assert follow_up == [
        ("test.failing", "failed", "RuntimeError", "system", "test-follow-up", "rest"),
        ("failing_follow_up", "failed", "Unauthenticated", "system", "test", "rest"),
    ]


async def test_each_follow_up_runs_once_however_many_pipelines_the_error_passes(app: Bast) -> None:
    with pytest.raises(Unauthenticated):
        await _internal("outer")
    assert FOLLOW_UPS == ["inner"]


async def test_follow_up_events_are_dispatched_after_the_action_is_audited(app: Bast) -> None:
    with pytest.raises(Unauthenticated):
        await _internal("emitting_follow_up")
    [audit_when_handled] = SEEN
    assert audit_when_handled[-1] == ("emitting_follow_up", "failed", "Unauthenticated")


async def test_follow_ups_run_under_their_own_limit(app: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "FOLLOW_UP_TIMEOUT", 0.3)
    started = time.monotonic()
    with pytest.raises(Unauthenticated):
        await _internal("slow_follow_up", {"seconds": 30})
    assert time.monotonic() - started < 5
    assert ("test.slow", "failed", "TimeoutError") in await _audit()


async def test_follow_ups_get_at_least_the_floor_past_the_action_s_time_limit(app: Bast) -> None:
    """An action with a time limit: its follow-ups get what is left of it, but never less than
    FOLLOW_UP_FLOOR (a token revocation must not be lost to a spent budget)."""
    started = time.monotonic()
    with pytest.raises(Unauthenticated):
        await _internal("slow_follow_up", {"seconds": 30}, timeout=1)
    elapsed = time.monotonic() - started
    assert pipeline.FOLLOW_UP_FLOOR <= elapsed < pipeline.FOLLOW_UP_FLOOR + 3, elapsed
    assert ("test.slow", "failed", "TimeoutError") in await _audit()


async def test_a_job_refusing_with_its_budget_spent_still_completes_a_quick_follow_up(app: Bast) -> None:
    with pytest.raises(Unauthenticated):
        await run_action(actions["late_refusal"], {"spend": 0.4, "pause": 0.3}, actor=SYSTEM, organization_id=None, via="job", timeout=0.5)
    assert ("test.late", "succeeded", None) in await _audit()
    assert "late" in await _names()


async def test_the_follow_ups_of_one_action_share_one_budget(app: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each follow-up gets what is left of one budget, read from the limit the pipeline hands it (not a
    wall clock, so a slow CI host changes nothing). The first sleeps 0.25 s of a 0.3 s budget, so the
    second is given at most 0.05 s (a per-follow-up limit would give it 0.3 again) and times out, and the
    third is given nothing."""
    monkeypatch.setattr(pipeline, "FOLLOW_UP_TIMEOUT", 0.3)
    real_run_follow_up = pipeline._run_follow_up  # pyright: ignore[reportPrivateUsage]
    limits: dict[str, float] = {}

    async def recording(follow_up: Any, via: Any, limit: float, emitted: Any, *caller: Any) -> None:
        limits[follow_up.label] = limit
        await real_run_follow_up(follow_up, via, limit, emitted, *caller)  # the caller's address and user agent

    monkeypatch.setattr(pipeline, "_run_follow_up", recording)
    with pytest.raises(Unauthenticated):
        await _internal("two_follow_ups", {"mode": "slow"})
    assert list(limits) == ["test.first", "test.second", "test.third"]
    assert limits["test.first"] <= 0.3 + 1e-9
    assert limits["test.second"] <= 0.3 - 0.25 + 1e-9
    assert limits["test.third"] == pytest.approx(0.0, abs=1e-6)  # the second ran the budget out (asyncio may fire a timer a clock tick early)
    assert ("test.second", "failed", "TimeoutError") in await _audit()


async def test_a_failing_audit_write_for_one_follow_up_changes_nothing_else(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.hooks import get_hooks

    sink = get_hooks().audit
    assert sink is not None
    real = sink.record

    async def fails_for_first(entry: Any) -> None:
        if entry.action == "test.first":
            raise RuntimeError("audit store hiccup")
        await real(entry)

    monkeypatch.setattr(sink, "record", fails_for_first)
    with pytest.raises(Unauthenticated):
        await _internal("two_follow_ups", {"mode": "plain"})
    assert FOLLOW_UPS == ["first", "second", "third"]
    assert ("two_follow_ups", "failed", "Unauthenticated") in await _audit()
    FOLLOW_UPS.clear()
    response = await client.post("/api/two-follow-ups", json={"mode": "plain"})
    assert response.status_code == 401  # not a 500
    assert FOLLOW_UPS == ["first", "second", "third"]


async def test_a_cancelled_follow_up_keeps_the_events_of_those_before_it(app: Bast, caplog: pytest.LogCaptureFixture) -> None:
    task = asyncio.create_task(_internal("two_follow_ups", {"mode": "stall"}))
    while "second" not in FOLLOW_UPS:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(SEEN) == 1  # the first follow-up committed: its event is dispatched
    assert "third" not in FOLLOW_UPS
    assert any("test.third" in record.getMessage() for record in caplog.records)  # skipped, and said so
    assert ("two_follow_ups", "failed", "Unauthenticated") in await _audit()


async def test_follow_ups_survive_a_time_limit_that_ends_during_the_rollback(
    app: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The action refuses just inside its limit, the rollback is slow, and the limit turns the refusal
    into a TimeoutError: the refusal's follow-ups still run (under the floor). They were recorded as the
    refusal left the action's context, before the rollback."""
    from sqlalchemy.ext.asyncio import AsyncSession

    real = AsyncSession.rollback

    async def slow_rollback(self: AsyncSession) -> None:
        await asyncio.sleep(0.5)
        await real(self)

    monkeypatch.setattr(AsyncSession, "rollback", slow_rollback)
    with pytest.raises(TimeoutError):
        await run_action(actions["late_refusal"], {"spend": 0.1}, actor=SYSTEM, organization_id=None, via="job", timeout=0.3)
    audit = await _audit()
    assert ("test.late", "succeeded", None) in audit
    assert ("late_refusal", "failed", "TimeoutError") in audit


async def test_the_clean_up_of_a_refusal_with_follow_ups_is_not_waited_for(
    app: Bast, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the driver's threads are told while each transaction rolls back (`bast.database.odbc`): wait for the clean-up
    of a call without follow-ups, and not of one that has some; nothing of it stays for the follow-ups themselves."""
    waited: list[bool] = []

    def note(connection: Any) -> None:
        waited.append(odbc.waits())

    leave = AsyncSession.__aexit__

    async def noted(session: AsyncSession, *error: Any) -> None:
        waited.append(odbc.waits())
        await leave(session, *error)

    monkeypatch.setattr(AsyncSession, "__aexit__", noted)
    sa_event.listen(app.database.engine.sync_engine, "rollback", note)
    try:
        for name, inputs, expected in (
            ("refuse_after_writing", {"label": "one"}, False),
            ("refuses_at_commit", {}, False),
            ("refuses_without_follow_up", {}, True),
        ):
            waited.clear()
            with pytest.raises(BastError):
                await run_action(actions[name], inputs, actor=SYSTEM, organization_id=None, via="internal")
            assert waited[:2] == [expected, expected], name  # its rollback, and the end of its session
            assert odbc.waits()
        waited.clear()
        response = await client.post("/api/refuse-after-writing", json={"label": "rest"})  # on the request's session
        assert response.status_code == 401 and waited[0] is False
    finally:
        sa_event.remove(app.database.engine.sync_engine, "rollback", note)


@pytest.mark.parametrize("answers", [True, False])
async def test_a_follow_up_needs_a_row_the_stopped_statement_had_locked(
    app: Bast, monkeypatch: pytest.MonkeyPatch, answers: bool
) -> None:
    """It works when the server stops the statement, and is audited as failed when the server does not."""
    if app.database.engine.dialect.name != "mssql":
        pytest.skip("SQL Server only: the other drivers do not wait for a cancelled statement on a thread")
    async with context(actor=SYSTEM, org=None):
        user = User(email="locked@example.com", password_hash="x", name="locked")
        await user.save()
    if not answers:
        monkeypatch.setattr(odbc, "STOP_GRACE", 0.2)
        monkeypatch.setattr(odbc._Calls, "_stop", lambda *_: None)  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setattr(pipeline, "FOLLOW_UP_TIMEOUT", 2.0)
    with pytest.raises(Unauthenticated):
        await run_action(
            actions["refuses_when_its_statement_is_cut_off"], {"user": user.id}, actor=SYSTEM, organization_id=None, via="internal"
        )
    outcomes = {action: outcome for action, outcome, _ in await _audit()}
    assert outcomes["test.rename"] == ("succeeded" if answers else "failed")
    assert outcomes["refuses_when_its_statement_is_cut_off"] == "failed"
    if answers:
        assert await _names() == {"renamed"}


def test_redelivery_waits_longer_than_a_follow_up_may_run() -> None:
    """The longest a job past its limit may still wait must fit in the lowest visibility margin, with some seconds left
    to settle it and for clocks that differ, or it is delivered again meanwhile. Raise one of the waits, and the lowest
    margin (`Settings.job_visibility_margin`) must follow."""
    spare = 5
    # Its follow-ups, the last one's commit or cancelled statement, its events. Its own statement is not waited for.
    refused = pipeline.FOLLOW_UP_FLOOR + max(COMMIT_GRACE, STOP_GRACE) + AFTER_COMMIT_GRACE
    cut_off = STOP_GRACE + AFTER_COMMIT_GRACE + AFTER_COMMIT_GRACE  # its statement, its audit entry, its acknowledgement
    stopped = COMMIT_GRACE + AFTER_COMMIT_GRACE + AFTER_COMMIT_GRACE  # its commit, its events, its acknowledgement
    lowest = math.ceil(max(refused, cut_off, stopped)) + spare

    assert Settings(job_visibility_margin=lowest).job_visibility_margin == lowest
    with pytest.raises(ConfigurationError):
        Settings(job_visibility_margin=lowest - 1)


async def test_a_refusal_the_action_caught_runs_no_follow_up(app: Bast) -> None:
    """Probe A: the action recovered from its refusal; its time limit then ends elsewhere."""
    with pytest.raises(TimeoutError):
        await _internal("recovers_then_times_out", timeout=0.3)
    assert FOLLOW_UPS == []
    assert all(action != "test.caught" for action, _, _ in await _audit())


@pytest.mark.parametrize("carry", [False, True])
async def test_an_error_converted_in_an_except_block_runs_only_its_own_follow_ups(app: Bast, carry: bool) -> None:
    """Probe C: the follow-ups that run are those of the error leaving the action, never of one it handled."""
    with pytest.raises(NotFound):
        await _internal("converts_the_refusal", {"carry": carry})
    assert FOLLOW_UPS == (["converted"] if carry else [])


async def test_a_refusal_inside_an_exception_group_runs_its_follow_ups(app: Bast) -> None:
    """Probe F: a TaskGroup child refuses; the refusal leaves the pipeline (the group as its context) and
    its follow-up runs once."""
    with pytest.raises(Unauthenticated) as raised:
        await _internal("refuses_in_a_task_group")
    assert isinstance(raised.value.__context__, ExceptionGroup)
    assert FOLLOW_UPS == ["grouped"]
    assert await _audit() == [
        ("test.grouped", "succeeded", None),
        ("refuses_in_a_task_group", "failed", "Unauthenticated"),
    ]


# --- a refusal inside an exception group answers as itself, on every door -------------------------

GROUPED: dict[str, tuple[int, str, str, str, list[str]]] = {
    # shape: (REST status, error code, audit outcome, audited error, follow-ups that ran)
    "not_found": (404, "not_found", "failed", "NotFound", ["grouped-not-found"]),
    "denied": (403, "forbidden", "denied", "PolicyDenied", ["grouped-denied"]),
    "nested": (401, "unauthenticated", "failed", "Unauthenticated", ["grouped-nested"]),
    "several": (500, "internal_error", "failed", "ExceptionGroup", ["grouped-first", "grouped-second"]),
    "plain": (500, "internal_error", "failed", "ExceptionGroup", []),
}


def _grouped_audit(shape: str) -> list[tuple[str, str, str | None]]:
    _, _, outcome, error, ran = GROUPED[shape]
    return [*((f"test.{name}", "succeeded", None) for name in ran), ("refuses_in_groups", outcome, error)]


@pytest.mark.parametrize("shape", list(GROUPED))
async def test_a_grouped_refusal_answers_with_its_own_status_on_the_rest_door(client: httpx.AsyncClient, shape: str) -> None:
    """One refusal, however deeply grouped, answers as itself; several leaves, or one that is not a
    refusal, stay an unexpected error. Each follow-up runs once either way."""
    status, code, *_ = GROUPED[shape]
    response = await client.post("/api/refuses-in-groups", json={"shape": shape})
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert FOLLOW_UPS == GROUPED[shape][4]
    assert await _audit() == _grouped_audit(shape)


@pytest.mark.parametrize("shape", list(GROUPED))
async def test_a_grouped_refusal_answers_with_its_own_code_on_the_graphql_door(client: httpx.AsyncClient, shape: str) -> None:
    _, code, *_ = GROUPED[shape]
    response = await client.post(
        "/graphql",
        json={"query": "mutation($shape: String!) { refusesInGroups(shape: $shape) }", "variables": {"shape": shape}},
    )
    assert response.status_code == 200, response.text
    assert [error["extensions"]["code"] for error in response.json()["errors"]] == [code]
    assert FOLLOW_UPS == GROUPED[shape][4]
    assert await _audit() == _grouped_audit(shape)


@pytest.mark.parametrize(
    ("shape", "raised"),
    [("not_found", NotFound), ("denied", PolicyDenied), ("nested", Unauthenticated), ("several", ExceptionGroup), ("plain", ExceptionGroup)],
)
async def test_a_grouped_refusal_raises_as_itself_on_the_internal_door(app: Bast, shape: str, raised: type[Exception]) -> None:
    with pytest.raises(raised) as caught:
        await _internal("refuses_in_groups", {"shape": shape})
    if raised is not ExceptionGroup:
        assert isinstance(caught.value.__context__, ExceptionGroup)  # the group stays visible
    assert FOLLOW_UPS == GROUPED[shape][4]
    assert await _audit() == _grouped_audit(shape)


async def test_a_grouped_refusal_keeps_its_own_cause(app: Bast) -> None:
    """The unwrap does not overwrite the refusal's `__cause__`: the group is its `__context__` instead."""
    with pytest.raises(NotFound) as caught:
        await _internal("refuses_in_groups", {"shape": "caused"})
    assert isinstance(caught.value.__cause__, LookupError)
    assert str(caught.value.__cause__) == "the refusal's own cause"
    assert isinstance(caught.value.__context__, ExceptionGroup)
    assert FOLLOW_UPS == ["grouped-caused"]


async def test_a_cancellation_during_a_follow_up_s_audit_keeps_its_events_and_logs_the_skipped(
    app: Bast, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bast.hooks import get_hooks

    sink = get_hooks().audit
    assert sink is not None
    real = sink.record
    auditing = asyncio.Event()

    async def slow_for_first(entry: Any) -> None:
        if entry.action == "test.first":
            auditing.set()
            await asyncio.sleep(1)
        await real(entry)

    monkeypatch.setattr(sink, "record", slow_for_first)
    task = asyncio.create_task(_internal("two_follow_ups", {"mode": "plain"}))
    await asyncio.wait_for(auditing.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert SEEN and len(SEEN) == 1  # the first follow-up committed: its event is dispatched
    skipped = [r.getMessage() for r in caplog.records if "skipped" in r.getMessage()]
    assert any("test.second" in m for m in skipped) and any("test.third" in m for m in skipped), skipped
    assert FOLLOW_UPS == ["first"]


def _failing_for(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    from bast.hooks import get_hooks

    sink = get_hooks().audit
    assert sink is not None
    real = sink.record

    async def fails(entry: Any) -> None:
        if entry.action == action:
            raise RuntimeError("audit store down")
        await real(entry)

    monkeypatch.setattr(sink, "record", fails)


async def test_a_pending_cancellation_propagates_when_the_action_s_audit_fails(
    app: Bast, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _failing_for(monkeypatch, "hangs")
    task = asyncio.create_task(_internal("hangs"))
    while "hanging" not in FOLLOW_UPS:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert any("hangs" in r.getMessage() and r.levelname == "ERROR" for r in caplog.records)


async def test_an_ordinary_error_s_failed_audit_still_surfaces(app: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    """Auditing fails closed: when the action raised an ordinary error, a failed audit write is what surfaces."""
    _failing_for(monkeypatch, "failing_follow_up")
    with pytest.raises(RuntimeError, match="audit store down"):
        await _internal("failing_follow_up")


async def test_a_refusal_raised_while_the_action_commits_runs_its_follow_up_once(app: Bast) -> None:
    with pytest.raises(Unauthenticated):
        await _internal("refuses_at_commit")
    assert FOLLOW_UPS == ["at-commit"]
    audit = await _audit()
    assert audit.count(("test.at_commit", "succeeded", None)) == 1
    assert "pending" not in await _names()


async def test_committed_follow_ups_events_are_dispatched_when_the_action_s_audit_fails(
    app: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    _failing_for(monkeypatch, "two_follow_ups")
    with pytest.raises(RuntimeError, match="audit store down"):  # auditing fails closed
        await _internal("two_follow_ups", {"mode": "plain"})
    assert len(SEEN) == 1  # the first follow-up committed: its event is still dispatched
