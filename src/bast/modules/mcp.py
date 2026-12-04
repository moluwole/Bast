"""The `mcp` feature: the actions an app marks with `tool = True`, served to MCP clients."""

from typing import TYPE_CHECKING, Final, override

from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class McpModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast import actions
        from bast.mcp.tools import check_tools

        check_tools(actions.registry.values(), app.features)  # a marked action that is not served stops startup here


MODULE: Final = McpModule(name="mcp", packages=(("mcp", "mcp"),), imports=("bast.mcp",))
