"""An app with the kernel and `mcp` only (no database, no auth) serves tools end to end; without `mcp` it adds nothing."""

import httpx

from bast import Bast, Settings
from bast.mcp import PATH
from tests.mcp.test_tool_call import TOOLBOX, body, build_toolbox, error, mcp_client, running


async def test_kernel_only_app_serves_tools_end_to_end(settings: Settings, fresh_process: None) -> None:
    app = build_toolbox(settings)
    async with running(app), mcp_client(app) as client:
        listed = await client.list_tools()
        assert {tool.name for tool in listed.tools} == {"echo", "note", "boom", "refused", "odd"}
        called = await client.call_tool("echo", {"text": "hi"})
        assert called.is_error is False and body(called) == {"text": "hi"}
        refused = await client.call_tool("refused", {})
        assert error(refused)["code"] == "forbidden"


async def test_feature_off_adds_nothing(settings: Settings, fresh_process: None) -> None:
    with_mcp = build_toolbox(settings)
    kernel = settings.model_copy(update={"database_url": None, "app_key": None})
    without = Bast(modules=[TOOLBOX], features=(), settings=kernel)

    def paths(app: Bast) -> list[str]:
        return [str(getattr(route, "path", "")) for route in app.routes]

    assert PATH in paths(with_mcp)
    assert paths(without) == [path for path in paths(with_mcp) if path != PATH]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=without), base_url="http://test") as client:
        response = await client.post(PATH, json={})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert set(response.json()) == {"error"}
