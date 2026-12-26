"""A page whose action needs an organization, opened by a signed-in user who is in none or has not chosen one
(17tnw2bwj59): the 403 page asks for one, as every other door refuses; `ORGANIZATION_MISSING=empty` answers as before."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Bast
from bast.views import Page, page
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.views.support import browser, built_app, make_world, sign_in

CHOOSE = "Choose an organization first"


@pytest.fixture
async def app(tmp_path: Path, request: pytest.FixtureRequest) -> AsyncIterator[Bast]:
    @page("/orders-count")
    async def orders_count(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("echo.html", text=f"count {await page.run('count_orders')}", trusted="")

    async for built in built_app(tmp_path, organization_missing=getattr(request, "param", "refuse")):
        await make_world()
        yield built


@pytest.mark.parametrize("path", ["/orders-count", "/customers", "/customers/1", "/customers/987654"])
@pytest.mark.parametrize("email", ["owner@x.io", "outsider@x.io"], ids=["several organizations", "none"])
async def test_a_page_asks_for_an_organization(app: Bast, email: str, path: str) -> None:
    async with browser(app) as client:
        await sign_in(client, email)
        response = await client.get(path)
    assert response.status_code == 403
    assert CHOOSE in response.text


async def test_a_user_of_one_organization_sees_their_pages(app: Bast) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        for path, shown in {"/orders-count": "count 0", "/customers": "Ada", "/customers/1": "Ada"}.items():
            response = await client.get(path)
            assert (response.status_code, shown in response.text) == (200, True), path


async def test_a_visitor_is_sent_to_sign_in(app: Bast) -> None:
    async with browser(app) as client:
        response = await client.get("/customers/1")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/sign-in")


@pytest.mark.parametrize("app", ["empty"], indirect=True)
async def test_pages_answer_as_before_under_empty(app: Bast) -> None:
    async with browser(app) as client:
        await sign_in(client, "owner@x.io")
        answers = {path: await client.get(path) for path in ("/orders-count", "/customers", "/customers/1")}
    assert {path: response.status_code for path, response in answers.items()} == {
        "/orders-count": 200, "/customers": 403, "/customers/1": 404,
    }  # fmt: skip
    assert "count 0" in answers["/orders-count"].text
    assert not any(CHOOSE in response.text for response in answers.values())
