"""The MCP tool door: the actions an app marks with `tool = True`, served to MCP clients (the `mcp` feature)."""

from typing import Final

__all__ = ["PATH"]

PATH: Final = "/mcp"
"""Where the app serves the MCP door (Streamable HTTP)."""
