"""The `mcp` feature: the actions an app marks with `tool = True`, served to MCP clients."""

from typing import TYPE_CHECKING, Final, override

from bast.hooks import CallerStep, Hooks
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

        marked = check_tools(actions.candidates(), app.features)  # a marked action that is not served stops startup here
        # Only what the app serves: a built-in `auth_actions` or `organization_actions` turned off is no tool, and a
        # displaced one that is served is.
        served = {spec.name: spec for spec in app.specs}
        tools = tuple(spec for spec in marked if served.get(spec.name) is spec)
        hooks.tools = {spec.name: spec for spec in tools}
        door = build_mcp_app(tools, app.settings)
        # A `Route`, not a `Mount` (which would redirect /mcp to /mcp/), with every method: the door answers
        # every non-POST method itself with 405, and hands POST to the SDK.
        hooks.routes = (*hooks.routes, Route(PATH, endpoint=door))
        hooks.lifespans = (*hooks.lifespans, door.lifespan)  # the SDK's session manager runs while the app does
        hooks.tool_callers = _tool_callers(app, hooks)


def _tool_callers(app: "Bast", hooks: Hooks) -> tuple[CallerStep, ...] | None:
    """The MCP door's caller steps: the app's own (`Bast(..., mcp_caller_steps=...)`), followed, with
    `organizations`, by REST's organization rules (a caller they return still has to be a member of the
    organization it acts in); else, with `auth`, the personal token step wrapping the REST steps; else
    None (the REST steps, `Hooks.callers`). `mcp` is installed last, so `hooks.callers` is complete here."""
    custom = app.mcp_caller_steps
    if custom is not None:
        if "organizations" not in app.features:
            return tuple(custom)
        from bast.organizations.request import OrganizationRulesStep

        return (*custom, OrganizationRulesStep(app.settings))
    if "auth" not in app.features:
        return None
    from bast.mcp.tokens import PersonalTokenStep

    return (PersonalTokenStep(app.settings, inner=hooks.callers),)


MODULE: Final = McpModule(name="mcp", packages=(("mcp", "mcp"),), imports=("bast.mcp",), imports_with=(("auth", "bast.mcp.tokens"), ("auth", "bast.mcp.actions")))
