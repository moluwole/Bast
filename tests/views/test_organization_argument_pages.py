"""The page door and an action that takes its organization from an argument (`Action.organization_argument`):
a page runs in the signed-in session's organization, so the argument must name that one; any other is the
same 404 an unknown organization is, and the refusal is audited."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Action, Bast, Context
from bast._context import context
from bast.audit import AuditEntry
from bast.views import Page, form, page
from tests.support.shop_models import Customer
from tests.views.support import SYSTEM, World, browser, built_app, csrf_from, make_world, sign_in

UNKNOWN = 987_654_321


def define() -> None:
    class InOrganization(Action):
        """The organization's customers, in the organization the argument names."""

        policy = "authenticated"
        mutates = False
        organization_argument = "organization_id"

        async def handle(self, ctx: Context, organization_id: int) -> list[str]:
            return [customer.name for customer in await Customer.where().order_by("id").get()]

    class TouchOrganization(Action):
        """Change something in the organization the argument names."""

        policy = "authenticated"
        organization_argument = "organization_id"

        async def handle(self, ctx: Context, organization_id: int) -> dict[str, bool]:
            return {"ok": True}

    @page("/in/{org_id:int}")
    async def listing(page: Page, org_id: int) -> Any:  # pyright: ignore[reportUnusedFunction]
        names = await page.run("in_organization", organization_id=org_id)
        return await page.render("echo.html", text=",".join(names), trusted="")

    @form("/touch/{org_id:int}")
    async def touch(page: Page, org_id: int) -> Any:  # pyright: ignore[reportUnusedFunction]
        await page.run("touch_organization", organization_id=org_id)
        return page.redirect("/")

    del InOrganization, TouchOrganization


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    define()
    async for built in built_app(tmp_path):
        yield built


@pytest.fixture
async def world(app: Bast) -> World:
    return await make_world()


async def test_a_page_runs_the_action_in_the_sessions_organization(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        response = await client.get(f"/in/{world.org}")

    assert response.status_code == 200, response.text
    assert "<p>Ada</p>" in response.text


@pytest.mark.parametrize("which", ["other", "unknown"])
async def test_another_organization_is_the_same_404(app: Bast, world: World, which: str) -> None:
    claimed = world.other_org if which == "other" else UNKNOWN
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        response = await client.get(f"/in/{claimed}")

    assert response.status_code == 404
    assert "Organization not found" in response.text
    assert "Grace" not in response.text


async def test_a_refused_post_is_audited_as_denied(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        token = csrf_from((await client.get("/change-password")).text)
        response = await client.post(f"/touch/{world.other_org}", data={"_csrf": token})

    assert response.status_code == 404
    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="touch_organization").get()
    assert (entry.outcome, entry.error, entry.organization_id) == ("denied", "PolicyDenied", None)
    assert entry.inputs == {"claimed_organization": str(world.other_org)}


async def test_a_refused_post_records_the_client_address(tmp_path: Path) -> None:
    """Behind a trusted proxy (the test transport's peer, 127.0.0.1), the refusal records the forwarded client."""
    define()
    async for app in built_app(tmp_path, trusted_proxies="127.0.0.1"):
        world = await make_world()
        async with browser(app) as client:
            client.headers["X-Forwarded-For"] = "198.51.100.7"
            await sign_in(client, "solo@x.io")
            token = csrf_from((await client.get("/change-password")).text)
            response = await client.post(f"/touch/{world.other_org}", data={"_csrf": token})
        assert response.status_code == 404
        async with context(actor=SYSTEM, org=None):
            [entry] = await AuditEntry.where(action="touch_organization").get()
        assert (entry.outcome, entry.client_address) == ("denied", "198.51.100.0")  # AUDIT_CLIENT_ADDRESS=truncate
