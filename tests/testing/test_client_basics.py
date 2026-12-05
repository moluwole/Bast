"""`TestClient`: raw REST access to an app whose lifespan is running."""

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from bast import Bast, Settings
from bast.testing import TestClient
from tests.support.mcp import build_toolbox

BARE = "tests.apps.bare"
PROTOCOL = "2026-07-28"


def test_client_is_not_collected_by_pytest() -> None:
    assert TestClient.__test__ is False


async def test_client_serves_health(settings: Settings, fresh_process: None) -> None:
    app = Bast(modules=[BARE], features=[], settings=settings.model_copy(update={"database_url": None, "app_key": None}))
    async with TestClient(app) as c:
        assert c.app is app
        assert (await c.rest.get("/health")).status_code == 200


async def test_client_runs_lifespan(settings: Settings, fresh_process: None) -> None:
    app = build_toolbox(settings)
    async with TestClient(app) as c:
        response = await c.rest.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": PROTOCOL,
                        "io.modelcontextprotocol/clientCapabilities": {},
                    }
                },
            },
            headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": "tools/list"},
        )
        assert response.status_code == 200, response.text


async def test_client_base_url_defaults_to_app_url_origin(settings: Settings, fresh_process: None) -> None:
    app = Bast(modules=[BARE], features=[], settings=settings.model_copy(update={"database_url": None, "app_key": None, "app_url": "https://shop.example.com/base/path"}))
    async with TestClient(app) as c:
        assert isinstance(c.rest, httpx.AsyncClient)
        assert str(c.rest.base_url).rstrip("/") == "https://shop.example.com"
    async with TestClient(app, base_url="http://other") as c:
        assert str(c.rest.base_url).rstrip("/") == "http://other"


async def test_rest_requests_carry_the_caller_headers(settings: Settings, fresh_process: None) -> None:
    async def echo(request: Request) -> JSONResponse:
        return JSONResponse({"who": request.headers.get("x-caller")})

    app = Bast(modules=[BARE], features=[], settings=settings.model_copy(update={"database_url": None, "app_key": None}))
    app.routes.append(Route("/echo", echo))

    class AsAlice(TestClient):
        async def _headers(self) -> dict[str, str]:
            return {"X-Caller": "alice"}

    async with TestClient(app) as anonymous:
        assert (await anonymous.rest.get("/echo")).json() == {"who": None}
    async with AsAlice(app) as alice:
        assert (await alice.rest.get("/echo")).json() == {"who": "alice"}
