"""The page door: actions through the pipeline, escaping, error pages, headers, form limits and CSRF."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from bast import Bast
from bast._context import context
from bast.audit import AuditEntry
from bast.views import pages as pages_module
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.views.support import (
    SYSTEM,
    XSS,
    World,
    browser,
    built_app,
    csrf_from,
    listed_customers,
    make_world,
    post_form,
    sign_in,
)


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    async for built in built_app(tmp_path):
        yield built


@pytest.fixture
async def world(app: Bast) -> World:
    return await make_world()


async def test_anonymous_home_renders(app: Bast) -> None:
    async with browser(app) as client:
        response = await client.get("/")
    assert response.status_code == 200
    assert "home anonymous" in response.text
    assert response.headers["content-type"].startswith("text/html")


async def test_page_security_headers(app: Bast) -> None:
    async with browser(app) as client:
        response = await client.get("/")
    headers = response.headers
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "same-origin"


async def test_query_values_are_escaped(app: Bast) -> None:
    async with browser(app) as client:
        response = await client.get("/echo", params={"text": XSS})
    assert "<script>" not in response.text
    assert "&lt;script&gt;" in response.text
    assert "<b>bold</b>" in response.text


async def test_txt_template_is_served_as_text(app: Bast) -> None:
    async with browser(app) as client:
        response = await client.get("/note", params={"text": XSS})
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_a_signed_in_page_runs_actions_as_the_user(app: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async with browser(app) as client:
        signed_in = await sign_in(client, "solo@x.io", next_path="/customers")
        assert signed_in.status_code == 303
        assert signed_in.headers["location"] == "/customers"
        monkeypatch.setattr(pages_module, "mask", lambda secret: "pgGrace6zEuokDJQ")  # a token that spells a name
        response = await client.get("/customers")
    assert response.status_code == 200
    assert csrf_from(response.text) == "pgGrace6zEuokDJQ"
    assert listed_customers(response.text) == ["Ada"]
    assert response.headers["cache-control"] == "no-store"


async def test_anonymous_visitor_is_sent_to_sign_in(app: Bast, world: World) -> None:
    async with browser(app) as client:
        response = await client.get("/customers?page=2")
    assert response.status_code == 303
    assert response.headers["location"] == "/sign-in?next=%2Fcustomers%3Fpage%3D2"


async def test_record_of_another_organization_is_not_found(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        mine = await client.get(f"/customers/{world.customer}")
        theirs = await client.get(f"/customers/{world.other_customer}")
    assert mine.status_code == 200 and "Ada" in mine.text
    assert theirs.status_code == 404
    assert "Grace" not in theirs.text


async def test_page_cannot_show_what_rest_refuses(app: Bast, world: World) -> None:
    """Cross-door: what the page shows is exactly what `get` over REST allows the same user."""
    from tests.test_caller_queries import bearer

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as api:
        headers = {**bearer(world.solo), "X-Organization": str(world.org)}
        rest_mine = await api.get(f"/api/customers/{world.customer}", headers=headers)
        rest_theirs = await api.get(f"/api/customers/{world.other_customer}", headers=headers)
        outsider = await api.get(f"/api/customers/{world.customer}", headers=bearer(world.outsider))
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        page_mine = await client.get(f"/customers/{world.customer}")
        page_theirs = await client.get(f"/customers/{world.other_customer}")
    async with browser(app) as client:
        await sign_in(client, "outsider@x.io")
        page_outsider = await client.get(f"/customers/{world.customer}")
    assert (rest_mine.status_code, page_mine.status_code) == (200, 200)
    assert rest_theirs.status_code == page_theirs.status_code == 404
    assert outsider.status_code >= 400 and page_outsider.status_code >= 400
    assert "Ada" not in page_outsider.text


async def test_form_runs_a_mutating_action(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        response = await post_form(client, "/customers", {"name": "Linus", "email": "linus@x.io"})
        assert response.status_code == 303
        shown = await client.get(response.headers["location"])
    assert "Linus" in shown.text
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where(action="create_customer").get()
    assert [entry.via for entry in entries] == ["page"]


async def test_get_page_may_not_run_a_mutating_action(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        response = await client.get("/mutate-on-get")
    assert response.status_code == 500
    async with context(actor=SYSTEM, org=world.org):
        from tests.support.shop_models import Customer

        assert await Customer.where(name="x").first() is None


async def test_server_error_shows_no_detail(app: Bast) -> None:
    async with browser(app) as client:
        response = await client.get("/boom")
    assert response.status_code == 500
    assert "secret-detail" not in response.text
    assert "Traceback" not in response.text
    assert "Something went wrong" in response.text


async def test_redirect_refuses_other_sites(app: Bast) -> None:
    async with browser(app) as client:
        response = await client.get("/away", params={"to": "//evil.example/x"})
    assert response.status_code == 500  # page.redirect raised: the handler's bug, never a redirect off-site
    assert "location" not in response.headers


async def test_form_without_csrf_token_is_refused(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        missing = await client.post("/customers", data={"name": "Eve", "email": "eve@x.io"})
        wrong = await client.post("/customers", data={"name": "Eve", "email": "eve@x.io", "_csrf": "A" * 64})
    assert missing.status_code == 403
    assert wrong.status_code == 403
    async with context(actor=SYSTEM, org=world.org):
        from tests.support.shop_models import Customer

        assert await Customer.where(name="Eve").first() is None


async def test_csrf_token_in_header_is_accepted(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        token = csrf_from((await client.get("/change-password")).text)
        response = await client.post("/customers", data={"name": "Hd", "email": "hd@x.io"}, headers={"X-CSRF-Token": token})
    assert response.status_code == 303


async def test_cross_site_post_is_refused_even_with_a_token(app: Bast, world: World) -> None:
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        token = csrf_from((await client.get("/change-password")).text)
        response = await client.post(
            "/customers",
            data={"name": "Eve", "email": "eve@x.io", "_csrf": token},
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
    assert response.status_code == 403


async def test_token_of_another_session_is_refused(app: Bast, world: World) -> None:
    async with browser(app) as other:
        await sign_in(other, "owner@x.io")
        stolen = csrf_from((await other.get("/change-password")).text)
    async with browser(app) as client:
        await sign_in(client, "solo@x.io")
        response = await client.post("/customers", data={"name": "Eve", "email": "eve@x.io", "_csrf": stolen})
    assert response.status_code == 403


async def test_oversized_form_is_413(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, views_form_max_bytes=100):
        async with browser(app) as client:
            response = await client.post("/sign-in", data={"email": "a" * 200, "password": "x"})
        assert response.status_code == 413


async def test_multipart_form_is_415(app: Bast) -> None:
    async with browser(app) as client:
        response = await client.post("/sign-in", files={"f": ("a.txt", b"x")})
    assert response.status_code == 415


async def test_bearer_token_and_api_key_are_ignored_by_pages(app: Bast, world: World) -> None:
    from tests.test_caller_queries import bearer

    async with browser(app) as client:
        response = await client.get("/customers", headers={**bearer(world.solo), "X-Organization": str(world.org)})
    assert response.status_code == 303  # not signed in: a page reads only the session cookie


async def test_a_form_over_the_apps_request_cap_is_413(tmp_path: Path) -> None:
    # REQUEST_MAX_BYTES (every door's cap) below the page's own limit: the smaller one refuses, as a 413.
    async for app in built_app(tmp_path, request_max_bytes=200, request_upload_max_bytes=200):
        async with browser(app) as client:
            response = await client.post("/sign-in", data={"email": "a" * 500, "password": "x"})
        assert response.status_code == 413


async def test_a_refused_change_password_form_names_the_input_check_s_message(app: Bast, world: World) -> None:
    async with browser(app) as client:  # `details` is field to messages (17tnw2bv6up): the page shows the first
        await sign_in(client, "solo@x.io")
        token = csrf_from((await client.get("/change-password")).text)
        response = await client.post(
            "/change-password", data={"current_password": "", "new_password": "a long new passphrase", "_csrf": token}
        )
    assert response.status_code == 422
    assert "String should have at least 1 character" in response.text
    assert "Check the form and try again" not in response.text
