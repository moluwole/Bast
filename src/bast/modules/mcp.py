"""The `mcp` feature: the actions an app marks with `tool = True`, served to MCP clients."""

from typing import TYPE_CHECKING, Final, override

from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class McpModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from starlette.routing import Route

        from bast import actions
        from bast.mcp import PATH
        from bast.mcp.door import build_mcp_app
        from bast.mcp.tools import check_tools

        tools = check_tools(actions.registry.values(), app.features)  # a marked action that is not served stops startup here
        door = build_mcp_app(tools, app.settings)
        # A `Route`, not a `Mount` (which would redirect /mcp to /mcp/), with every method: the door answers
        # every non-POST method itself with 405, and hands POST to the SDK.
        hooks.routes = (*hooks.routes, Route(PATH, endpoint=door))
        hooks.lifespans = (*hooks.lifespans, door.lifespan)  # the SDK's session manager runs while the app does


MODULE: Final = McpModule(name="mcp", packages=(("mcp", "mcp"),), imports=("bast.mcp",), imports_with=(("auth", "bast.mcp.tokens"), ("auth", "bast.mcp.actions")))
