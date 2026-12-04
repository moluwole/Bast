"""Work a refusal carries (`BastError.after_rollback`): the pipeline runs it after it has rolled the
action's context back, in a context of its own (committed, audited under its own label), before it
audits the action. Nothing the action wrote survives, on the REST door or the internal one: an action
cannot end its transaction itself and keep writing. Refresh revokes a reused token's family this way.
"""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Action, Bast, Context, Settings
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

