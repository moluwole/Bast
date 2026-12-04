"""Work a refusal carries (`BastError.after_rollback`): the pipeline runs it after it has rolled the
action's context back, in a context of its own (committed, audited under its own label), before it
audits the action. Nothing the action wrote survives, on the REST door or the internal one: an action
cannot end its transaction itself and keep writing. Refresh revokes a reused token's family this way.
"""

import asyncio
import os
import time
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Action, Bast, Context, Settings, events
from bast import pipeline
from bast._context import ANONYMOUS, context, system
from bast.actions import registry as actions, spec_for
from bast.audit import AuditEntry
from bast.auth import RefreshToken, User, decode_access_token
from bast.database import engine as bast_db
from bast.errors import Unauthenticated
from bast.models import registry
from bast.pipeline import run_action
from tests.conftest import ALL_FEATURES

SYSTEM = system("test")
APP_MODULE = "tests.apps.minishop"
PASSWORD = "correct horse battery staple"
FOLLOW_UPS: list[str] = []
SEEN: list[Any] = []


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


async def test_follow_ups_run_under_the_action_s_remaining_timeout(app: Bast) -> None:
    started = time.monotonic()
    with pytest.raises(Unauthenticated):
        await _internal("slow_follow_up", {"seconds": 30}, timeout=1)
    assert time.monotonic() - started < 5
    assert ("test.slow", "failed", "TimeoutError") in await _audit()
