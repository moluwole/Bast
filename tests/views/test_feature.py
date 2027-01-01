"""The `views` feature as an app turns it on: settings checks, route clashes, error pages, DEBUG, development
cookies, the Redis session store, rate limits shared with `login`, and pages without `auth`."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bast import Bast, Settings
from bast.errors import ConfigurationError
from bast.views import Page, page, render
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.views.support import PASSWORD, SECRET, browser, built_app, listed_customers, make_world, session_cookie, sign_in


def _bare(**settings: Any) -> Bast:
    """`views` alone: no database, no sign-in."""
    return Bast(modules=[], features=["views"], settings=Settings(app_key=SECRET, **settings))


@pytest.mark.parametrize(
    ("setting", "value", "message"),
    [
        ("views_csp", "default-src 'self'", "frame-ancestors"),
        ("views_csp", "default-src 'self'; frame-ancestors 'none'\nx", "one line"),
        ("static_url", "/", "STATIC_URL"),
        ("static_url", "static", "STATIC_URL"),
        ("sign_in_path", "sign-in", "SIGN_IN_PATH"),
    ],
)
def test_bad_settings_are_refused_at_start(fresh_process: None, setting: str, value: str, message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        _bare(**{setting: value})


def test_redis_sessions_need_redis_url(fresh_process: None, tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="REDIS_URL"):
        Bast(
            modules=[],
            features=["database", "auth", "views"],
            settings=Settings(app_key=SECRET, database_url=f"sqlite+aiosqlite:///{tmp_path}/x.db", session_store="redis"),
        )


@pytest.mark.parametrize("path", ["/api/things", "/static/x", "/health", "/graphql", "/sign-in"])
def test_a_page_cannot_take_another_doors_path(fresh_process: None, tmp_path: Path, path: str) -> None:
    @page(path)
    async def taken(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("x.html")

    features = ["database", "auth", "views"] if path == "/sign-in" else ["views"]
    with pytest.raises(ConfigurationError, match="Page"):
        Bast(
            modules=[],
            features=features,
            settings=Settings(app_key=SECRET, database_url=f"sqlite+aiosqlite:///{tmp_path}/x.db"),
        )


def test_page_handler_must_be_async_and_take_its_path_params() -> None:
    with pytest.raises(ConfigurationError, match="async def"):

        @page("/a")
        def sync(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
            return None

    with pytest.raises(ConfigurationError):

        @page("/b/{item_id:int}")
        async def missing(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
            return None


async def test_pages_without_auth_serve_anonymous_visitors(fresh_process: None) -> None:
    (Path.cwd() / "templates").mkdir()
    (Path.cwd() / "templates" / "hello.html").write_text("<p>hi {{ current_user }}</p>{{ csrf_field() }}")

    @page("/hello")
    async def hello(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("hello.html")

    app = _bare()
    async with browser(app) as client:
        response = await client.get("/hello")
        missing = await client.get("/sign-in")
    assert response.status_code == 200
    assert "hi None" in response.text
    assert response.headers["x-frame-options"] == "DENY"
    assert missing.status_code == 404  # no sign-in without `auth`


async def test_render_outside_a_request(fresh_process: None) -> None:
    (Path.cwd() / "templates").mkdir()
    (Path.cwd() / "templates" / "mail.html").write_text("<p>{{ name }}</p>")
    _bare()
    assert await render("mail.html", name="<b>") == "<p>&lt;b&gt;</p>"


async def test_render_needs_the_feature() -> None:
    with pytest.raises(ConfigurationError, match="views"):
        await render("mail.html")


async def test_app_error_template_is_used(tmp_path: Path) -> None:
    async for app in built_app(tmp_path):
        (Path.cwd() / "templates" / "errors").mkdir()
        (Path.cwd() / "templates" / "errors" / "500.html").write_text("custom {{ status }} {{ message }}")
        async with browser(app) as client:
            response = await client.get("/boom")
        assert response.status_code == 500
        assert response.text.startswith("custom 500 Something went wrong")


async def test_debug_shows_the_error_detail(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, debug=True):
        async with browser(app) as client:
            response = await client.get("/boom")
        assert "secret-detail-1234" in response.text


async def test_head_is_served_like_get(tmp_path: Path) -> None:
    async for app in built_app(tmp_path):
        async with browser(app) as client:
            response = await client.head("/")
        assert response.status_code == 200
        assert response.content == b""


async def test_static_route_is_mounted_and_templates_link_hashed_names(tmp_path: Path) -> None:
    async for app in built_app(tmp_path):
        (Path.cwd() / "templates" / "css.html").write_text("{{ static('app.css') }}")
        rendered = await render("css.html")
        assert rendered.startswith("/static/app.") and rendered != "/static/app.css"
        async with browser(app) as client:
            response = await client.get(rendered)
        assert response.status_code == 200
        assert "immutable" in response.headers["cache-control"]


async def test_development_cookies_on_localhost_in_debug(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, debug=True, app_url="http://localhost:8000"):
        await make_world()
        import httpx

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000") as client:
            response = await sign_in(client, "solo@x.io")
            assert response.status_code == 303
            cookie = next(v for v in response.headers.get_list("set-cookie") if v.startswith("bast_session="))
            assert "secure" not in cookie.lower()
            assert "httponly" in cookie.lower()
            assert "solo@x.io" in (await client.get("/")).text


async def test_production_cookie_names_even_on_localhost_without_debug(tmp_path: Path) -> None:
    async for app in built_app(tmp_path, app_url="http://localhost:8000"):
        await make_world()
        async with browser(app) as client:
            response = await sign_in(client, "solo@x.io")
        names = [value.split("=", 1)[0] for value in response.headers.get_list("set-cookie")]
        assert "__Host-bast_session" in names
        assert "bast_session" not in names


async def test_sign_in_shares_logins_rate_limit(tmp_path: Path) -> None:
    features = ("database", "auth", "organizations", "audit", "mail", "views", "rate_limits")
    async for app in built_app(tmp_path, features=features, rate_limit_store="memory"):
        await make_world()
        async with browser(app) as client:
            for _ in range(5):
                await client.post("/api/auth/login", json={"email": "solo@x.io", "password": "wrong password!!"})
            response = await sign_in(client, "solo@x.io", PASSWORD)
        assert response.status_code == 429
        assert "retry-after" in response.headers
        assert session_cookie(client) is None


async def test_redis_session_store(tmp_path: Path, redis_url: str) -> None:
    async for app in built_app(tmp_path, session_store="redis", redis_url=redis_url):
        world = await make_world()
        async with browser(app) as laptop, browser(app) as phone:
            await sign_in(laptop, "solo@x.io")
            await sign_in(phone, "solo@x.io")
            assert "solo@x.io" in (await laptop.get("/")).text
            assert listed_customers((await laptop.get("/customers")).text) == ["Ada"]
            from tests.views.support import post_form

            await post_form(phone, "/sign-out-everywhere", {})
            assert "home anonymous" in (await laptop.get("/")).text
            await sign_in(laptop, "solo@x.io")  # prunes the two sessions the sign-out everywhere ended
            assert "solo@x.io" in (await laptop.get("/")).text
        from bast.hooks import get_hooks
        from bast.views.sessions import RedisSessions

        runtime = get_hooks().views
        assert runtime is not None and isinstance(runtime.sessions, RedisSessions)
        client = runtime.sessions._client  # pyright: ignore[reportPrivateUsage]
        user_key = f"bast:session:user:{world.solo}"
        assert await client.scard(user_key) == 1
        (member,) = await client.smembers(user_key)
        key = f"bast:session:{member.decode()}"
        before = await client.pttl(key)
        record = json.loads(await client.get(key))
        seen = datetime.fromtimestamp(record["last_seen_at"], UTC)
        later = seen + timedelta(seconds=120)
        await runtime.sessions.touch(member.decode(), later, seen)
        await runtime.sessions.touch(member.decode(), later + timedelta(seconds=60), seen)
        record = json.loads(await client.get(key))
        assert record["last_seen_at"] == later.timestamp()  # the second touch read a stale value: no write
        # Every other field is left as it was, a number too long for a double's 15 digits included.
        from bast.views.cookies import SessionRecord

        big = SessionRecord(
            token_hash="b" * 64,
            user_id=12345678901234567,
            generation=0,
            organization_id=98765432109876543,
            csrf_secret="s",
            last_seen_at=seen,
            expires_at=seen + timedelta(hours=1),
        )
        await runtime.sessions.create(big)
        await runtime.sessions.touch(big.token_hash, later, seen)
        stored = json.loads(await client.get(f"bast:session:{big.token_hash}"))
        assert stored["user_id"] == 12345678901234567 and stored["organization_id"] == 98765432109876543
        assert stored["last_seen_at"] == later.timestamp()
        await client.delete(f"bast:session:{big.token_hash}", f"bast:session:user:{big.user_id}")
        assert await client.pttl(key) <= before and await client.pttl(key) > 0  # the expiry is kept
        await runtime.sessions.close()


async def test_undefined_variable_is_a_500_without_the_template_source(tmp_path: Path) -> None:
    async for app in built_app(tmp_path):
        (Path.cwd() / "templates" / "home.html").write_text("<p>{{ secret_marker_variable }}</p>")
        async with browser(app) as client:
            response = await client.get("/")
        assert response.status_code == 500
        assert "secret_marker_variable" not in response.text
        assert "Something went wrong" in response.text


def test_check_templates_helper(fresh_process: None) -> None:
    from bast.testing import check_templates

    (Path.cwd() / "templates").mkdir()
    (Path.cwd() / "templates" / "good.html").write_text("{{ x }}")
    app = _bare()
    check_templates(app)
    (Path.cwd() / "templates" / "bad.html").write_text("{{ x|nope }}")
    with pytest.raises(AssertionError, match="bad.html"):
        check_templates(app)


def test_views_check_command(fresh_process: None) -> None:
    from click.testing import CliRunner

    from bast.cli import main

    (Path.cwd() / "templates").mkdir()
    (Path.cwd() / "templates" / "good.html").write_text("{{ x }}")
    (Path.cwd() / "app_views_check.py").write_text(
        "from bast import Bast, Settings\n"
        f"app = Bast(modules=[], features=['views'], settings=Settings(app_key={SECRET.get_secret_value()!r}))\n"
    )
    import sys

    sys.path.insert(0, str(Path.cwd()))
    try:
        runner = CliRunner()
        ok = runner.invoke(main, ["--app", "app_views_check:app", "views:check"])
        assert ok.exit_code == 0, ok.output
        assert "Every template compiles" in ok.output
        (Path.cwd() / "templates" / "bad.html").write_text("{% if %}")
        from bast import cli

        cli._apps.clear()  # pyright: ignore[reportPrivateUsage]
        bad = runner.invoke(main, ["--app", "app_views_check:app", "views:check"])
        assert bad.exit_code == 1
        assert "bad.html:1" in bad.output
    finally:
        sys.path.remove(str(Path.cwd()))
        sys.modules.pop("app_views_check", None)


def test_sessions_purge_command_needs_auth(fresh_process: None) -> None:
    import sys

    from click.testing import CliRunner

    from bast.cli import main

    (Path.cwd() / "app_sessions_purge.py").write_text(
        "from bast import Bast, Settings\n"
        f"app = Bast(modules=[], features=['views'], settings=Settings(app_key={SECRET.get_secret_value()!r}))\n"
    )
    sys.path.insert(0, str(Path.cwd()))
    try:
        result = CliRunner().invoke(main, ["--app", "app_sessions_purge:app", "sessions:purge"])
        assert result.exit_code == 2
        assert "auth" in result.output
    finally:
        sys.path.remove(str(Path.cwd()))
