"""The app for tests/error_reports/test_doors.py: one failure for each way work reaches an app, each surrounded by the
values an error event must never hold. `MARKS` names them: what a client sends, what the code holds and what the
database is given.

It is built with the `fresh_process` fixture, on `FEATURES`.
"""

import logging
from collections.abc import MutableMapping
from typing import Any, Final

from sqlalchemy import text
from starlette.types import ASGIApp, Receive, Scope, Send

from bast import Action, Context, on, policy
from bast._context import Actor
from bast.actions import spec_for
from bast.jobs import Job
from bast.pipeline import run_action
from bast.subscriptions import subscription
from bast.views import Page, page

FEATURES: Final = ("database", "auth", "jobs", "realtime", "mcp", "views", "observability")

MARKS: Final = {
    name: f"mark-{name}-7f3a"
    for name in ("message", "note", "argument", "local", "header", "cookie", "query", "agent", "input", "sql", "payload")
}

logger = logging.getLogger("errorshop")


async def fail(ctx: Context, given: str) -> None:
    """Fail as an app does: a database error, and an error of the app's own raised from it."""
    local = MARKS["local"]
    try:
        await ctx.session.execute(text("SELECT name FROM no_such_table WHERE name = :name"), {"name": MARKS["sql"]})
    except Exception as exc:
        error = RuntimeError(f"{MARKS['message']} {local and ''}")
        error.add_note(MARKS["note"])
        raise error from exc


class Explode(Action):
    """Fail with an error no client may see."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, given: str) -> None:
        await fail(ctx, given)


class ExplodeInside(Action):
    """Run an action that fails."""

    policy = "public"

    async def handle(self, ctx: Context, given: str) -> None:
        await run_action(spec_for(Explode), {"given": given}, actor=ctx.actor, organization_id=None, via="internal")


@policy("shop.broken")
def _broken(actor: Actor, record: Any | None) -> bool:
    raise RuntimeError(MARKS["message"])


class BrokenPolicy(Action):
    """Its policy fails: the action itself never runs."""

    policy = "shop.broken"

    async def handle(self, ctx: Context, given: str) -> None:
        return None


class Announce(Action):
    """Raise an event whose handler fails."""

    policy = "public"

    async def handle(self, ctx: Context, event: str) -> None:
        ctx.emit(event, {"text": MARKS["payload"]})


@on("shop.exploded")
async def explode_now(payload: dict[str, Any]) -> None:
    raise RuntimeError(MARKS["message"])


@on("shop.queued", queued=True, retries=0)
async def explode_later(ctx: Context, payload: dict[str, Any]) -> None:
    await fail(ctx, payload["text"])


class ExplodeInAJob(Job):
    """Fail, with no retries."""

    policy = "public"
    retries = 0

    async def handle(self, ctx: Context, given: str) -> None:
        await fail(ctx, given)


@page("/explode")
async def explode_page(page: Page) -> Any:
    await page.run("explode", given=page.query["given"])


@page("/broken")
async def broken_page(page: Page) -> Any:
    raise RuntimeError(MARKS["message"])


@policy("alerts.read")
def _alerts(actor: Actor, record: Any | None) -> bool:
    raise RuntimeError(MARKS["message"])


subscription("alerts.raised", policy="alerts.read")


class LogAnError(Action):
    """Log an error with an argument, and answer."""

    policy = "public"

    async def handle(self, ctx: Context, given: str) -> None:
        logger.error("The %s could not be read", MARKS["argument"])


class BreakOnHeader:
    """An ASGI middleware that fails for a request that asks for it, before any action runs."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers: MutableMapping[bytes, bytes] = dict(scope.get("headers") or [])
        if b"x-break" in headers:
            raise RuntimeError(MARKS["message"])
        await self.app(scope, receive, send)
