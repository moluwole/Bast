"""A small app with pages over the shop models, and a browser-like client for it (tests of the `views` feature)."""

import os
import re
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from bast import Bast, Settings
from bast._context import context, system
from bast.auth import User, hash_password
from bast.database import engine as bast_db
from bast.models import registry
from bast.organizations import Membership, Organization
from bast.views import Page, form, page
from tests.support.shop_models import Customer

SYSTEM = system("test")
SECRET = SecretStr("views-tests-secret-key-at-least-32-bytes-long")
PASSWORD = "correct horse battery"
NEW_PASSWORD = "a brand new passphrase"
XSS = '<script>alert("x")</script>'
FEATURES = ("database", "auth", "organizations", "audit", "mail", "views")
BASE_URL = "https://testserver"

TEMPLATES = {
    "home.html": "<p>home {% if current_user %}{{ current_user.email }}{% else %}anonymous{% endif %}</p>",
    "customers/list.html": (
        "<ul>{% for c in customers['items'] %}<li>{{ c.name }}</li>{% endfor %}</ul>"
        '<form method="post" action="/customers">{{ csrf_field() }}</form>'
    ),
    "customers/show.html": "<h1>{{ customer.name }}</h1><p>{{ customer.email }}</p>",
    "echo.html": "<p>{{ text }}</p><p>{{ trusted|trusted_html }}</p>",
    "note.txt": "Plain {{ text }}",
}


def define_pages() -> None:
    """Register the test pages (inside the test's page-registry snapshot)."""

    @page("/")
    async def home(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("home.html")

    @page("/customers")
    async def customers(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("customers/list.html", customers=await page.run("list_customers"))

    @page("/customers/{customer_id:int}")
    async def customer(page: Page, customer_id: int) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("customers/show.html", customer=await page.run("get_customer", customer_id=customer_id))

    @form("/customers")
    async def create(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        created = await page.run("create_customer", name=page.form.get("name", ""), email=page.form.get("email", ""))
        return page.redirect(f"/customers/{created['id']}")

    @page("/mutate-on-get")
    async def mutate_on_get(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        await page.run("create_customer", name="x", email="x@x.io")
        return await page.render("home.html")

    @page("/echo")
    async def echo(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("echo.html", text=page.query.get("text", ""), trusted="<b>bold</b>")

    @page("/note")
    async def note(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        return await page.render("note.txt", text=page.query.get("text", ""))

    @page("/boom")
    async def boom(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        raise RuntimeError("secret-detail-1234 from the database layer")

    @page("/away")
    async def away(page: Page) -> Any:  # pyright: ignore[reportUnusedFunction]
        return page.redirect(page.query.get("to", "/"))


def write_templates(root: Path) -> None:
    for name, body in TEMPLATES.items():
        path = root / "templates" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    static = root / "static"
    static.mkdir(exist_ok=True)
    (static / "app.css").write_text("body{}\n")


def url(tmp_path: Path, name: str) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/{name}.db"


async def built_app(
    tmp_path: Path, *, features: tuple[str, ...] = FEATURES, options: dict[str, Any] | None = None, **settings: Any
) -> AsyncIterator[Bast]:
    """tests/apps/minishop.py with the test pages and templates, its tables created, dropped afterwards. `options`
    are passed to `Bast` (`auth_actions`, say)."""
    sys.modules.pop("tests.apps.minishop", None)
    define_pages()
    write_templates(Path.cwd())
    values: dict[str, Any] = {"database_url": url(tmp_path, "views"), "app_key": SECRET, "mail_mailer": "memory"}
    values.update(settings)
    app = Bast(modules=["tests.apps.minishop"], features=list(features), settings=Settings(**values), **(options or {}))
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield app
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@dataclass
class World:
    org: int
    other_org: int
    owner: int  # owner of `org`, member of `other_org` too
    solo: int  # member of `org` only
    outsider: int  # member of nothing
    customer: int  # in `org`
    other_customer: int  # in `other_org`


async def make_world() -> World:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="A", slug="a")
        other = Organization(name="B", slug="b")
        await org.save()
        await other.save()
        users: list[User] = []
        for email in ("owner@x.io", "solo@x.io", "outsider@x.io"):
            user = User(email=email, password_hash=hash_password(PASSWORD), name=email.split("@")[0])
            await user.save()
            users.append(user)
        owner, solo, outsider = users
        await Membership(user_id=owner.id, organization_id=org.id, role="owner").save()
        await Membership(user_id=owner.id, organization_id=other.id, role="owner").save()
        await Membership(user_id=solo.id, organization_id=org.id, role="member").save()
    async with context(actor=SYSTEM, org=org.id):
        customer = Customer(name="Ada", email="ada@x.io")
        await customer.save()
    async with context(actor=SYSTEM, org=other.id):
        other_customer = Customer(name="Grace", email="grace@x.io")
        await other_customer.save()
    return World(org.id, other.id, owner.id, solo.id, outsider.id, customer.id, other_customer.id)


_CSRF_INPUT = re.compile(r'name="_csrf" value="([^"]+)"')


def csrf_from(html: str) -> str:
    match = _CSRF_INPUT.search(html)
    assert match is not None, f"no CSRF field in {html[:500]!r}"
    return match.group(1)


def listed_customers(html: str) -> list[str]:
    """The names `customers/list.html` lists. Assert on these, not the page: its random CSRF token can spell a name."""
    return re.findall(r"<li>([^<]*)</li>", html)


def browser(app: Bast) -> httpx.AsyncClient:
    """A client that keeps cookies like a browser, on https (so `__Host-` cookies are kept and sent)."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def sign_in(client: httpx.AsyncClient, email: str, password: str = PASSWORD, next_path: str = "/") -> httpx.Response:
    """Sign `client` in the way a browser does: load the form, post it with its CSRF token."""
    form_page = await client.get("/sign-in")
    assert form_page.status_code == 200, form_page.text
    return await client.post(
        "/sign-in",
        data={"email": email, "password": password, "next": next_path, "_csrf": csrf_from(form_page.text)},
    )


async def post_form(client: httpx.AsyncClient, path: str, data: dict[str, str], *, token_from: str = "/change-password") -> httpx.Response:
    """Post `data` to `path` with a CSRF token taken from the page at `token_from`."""
    source = await client.get(token_from)
    return await client.post(path, data={**data, "_csrf": csrf_from(source.text)})


def session_cookie(client: httpx.AsyncClient) -> str | None:
    return client.cookies.get("__Host-bast_session")
