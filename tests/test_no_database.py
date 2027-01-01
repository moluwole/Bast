"""Apps without the `database` feature: kernel-only apps serve actions over both doors, and an app
with a feature off serves nothing that needs it."""

import json
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from starlette.routing import Route

from bast import Bast, Settings

REPO = Path(__file__).resolve().parent.parent
BARE = "tests.apps.bare"
HEAVY = [
    "sqlalchemy",
    "alembic",
    "jwt",
    "argon2",
    "bast.database",
    "bast.models",
    "bast.auth",
    "bast.audit",
    "bast.organizations",
    "bast.mail",
    "bast.crud",
    "bast.jobs",
    "redis",
]


@asynccontextmanager
async def client_for(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _paths(app: Bast) -> set[str]:
    return {route.path for route in app.routes if isinstance(route, Route)}


async def test_bare_app_serves_rest_and_graphql_without_a_database(fresh_process: None) -> None:
    app = Bast(modules=[BARE], features=[], settings=Settings())
    assert app.features == frozenset()
    async with client_for(app) as c:
        r = await c.post("/api/quote", json={"symbol": "BAST", "quantity": 3})
        assert r.status_code == 200 and r.json() == {"symbol": "BAST", "total": "7.50"}
        # A Pydantic result is an object type in GraphQL; `mutates = False` makes it a query field.
        g = await c.post("/graphql", json={"query": 'query { quote(symbol: "BAST", quantity: 3) { symbol total } }'})
        assert g.json()["data"]["quote"] == {"symbol": "BAST", "total": "7.50"}
        assert (await c.get("/health")).json() == {"status": "ok"}


async def test_bare_app_lifespan_needs_no_engine(fresh_process: None) -> None:
    app = Bast(modules=[BARE], features=[], settings=Settings())
    sent: list[str] = []
    messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

    async def receive() -> dict[str, str]:
        return next(messages)

    async def send(message: dict[str, str]) -> None:
        sent.append(message["type"])

    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]


def test_bare_app_has_no_tables_routes_or_packages_from_modules(tmp_path: Path) -> None:
    script = f"""
import json, sys
from bast import Bast, Settings
from starlette.routing import Route
app = Bast(modules=[{BARE!r}], features=[], settings=Settings())
print(json.dumps({{
    "paths": sorted(r.path for r in app.routes if isinstance(r, Route)),
    "heavy": [m for m in {HEAVY!r} if m in sys.modules],
}}))
"""
    out = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
        env={"PYTHONPATH": str(REPO), "PATH": "/usr/bin:/bin"},
    )
    seen = json.loads(out.stdout)
    assert seen["heavy"] == []
    assert seen["paths"] == ["/api/quote", "/graphql", "/health"]


def test_auth_actions_need_mail(settings: Settings, fresh_process: None) -> None:
    app = Bast(features=["database", "auth", "organizations"], settings=settings)
    paths = _paths(app)
    assert "/api/auth/login" in paths and "/api/auth/register" in paths
    for needs_mail in (
        "/api/auth/password-reset/request",
        "/api/auth/password-reset/confirm",
        "/api/auth/email-verification/confirm",
        "/api/auth/email-verification/resend",
        "/api/auth/email/change",
        "/api/auth/invitations",
        "/api/auth/invitations/accept",
    ):
        assert needs_mail not in paths
    assert "mail" not in app.features


def test_auth_actions_with_mail_are_served(settings: Settings, fresh_process: None) -> None:
    app = Bast(features=["database", "auth", "organizations", "mail"], settings=settings)
    assert {
        "/api/auth/login",
        "/api/auth/password-reset/request",
        "/api/auth/email-verification/confirm",
        "/api/auth/invitations/accept",
    } <= _paths(app)


def test_kernel_only_app_serves_no_auth_actions(fresh_process: None) -> None:
    app = Bast(features=[], settings=Settings())
    assert not any(path.startswith("/api/auth") for path in _paths(app))


def test_listed_package_imports_its_submodules(fresh_process: None) -> None:
    app = Bast(modules=["tests.apps.pricing"], features=[], settings=Settings())
    assert "/api/current-rate" in _paths(app)
