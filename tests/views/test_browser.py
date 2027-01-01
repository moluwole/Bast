"""`TestClient.browser()`: sign in through the cookie and assert on rendered HTML."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bast import Bast
from bast.errors import ConfigurationError
from bast.testing import TestClient
from bast.views import pages as pages_module
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.views.support import PASSWORD, XSS, World, built_app, listed_customers, make_world


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    async for built in built_app(tmp_path):
        yield built


async def test_browser_signs_in_and_reads_pages(app: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    async with TestClient(app) as client:
        world: World = await make_world()
        browser = client.browser()
        (await browser.get("/customers")).assert_redirects_to("/sign-in?next=%2Fcustomers")
        (await browser.sign_in("solo@x.io", PASSWORD, next="/customers")).assert_redirects_to("/customers")
        assert browser.signed_in
        with monkeypatch.context() as patched:
            patched.setattr(pages_module, "mask", lambda secret: "pgGrace6zEuokDJQ")  # a token that spells a name
            page = (await browser.get("/customers")).assert_status(200)
        assert page.csrf_token() == "pgGrace6zEuokDJQ"
        assert listed_customers(page.html) == ["Ada"]
        await browser.get("/customers")  # a real token again: the forms below post the last one seen
        (await browser.get(f"/customers/{world.other_customer}")).assert_status(404)
        created = await browser.submit("/customers", {"name": XSS, "email": "x@x.io"})
        assert created.location is not None
        shown = await browser.get(created.location)
        shown.assert_not_contains(XSS).assert_contains("&lt;script&gt;")
        (await browser.submit("/customers", {"name": "n", "email": "n@x.io"}, csrf=False)).assert_status(403)
        (await browser.sign_out()).assert_redirects_to("/sign-in")
        (await browser.get("/")).assert_contains("home anonymous")


async def test_two_browsers_are_two_people(app: Bast) -> None:
    async with TestClient(app) as client:
        await make_world()
        solo, owner = client.browser(), client.browser()
        await solo.sign_in("solo@x.io", PASSWORD)
        (await solo.get("/")).assert_contains("solo@x.io")
        (await owner.get("/")).assert_contains("home anonymous")


async def test_browser_needs_views(fresh_process: None) -> None:
    from bast import Settings
    from tests.views.support import SECRET

    app = Bast(modules=[], features=[], settings=Settings(app_key=SECRET))
    async with TestClient(app) as client:
        with pytest.raises(ConfigurationError, match="views"):
            client.browser()
