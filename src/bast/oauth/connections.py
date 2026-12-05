"""List and disconnect the MCP clients a person has connected: ordinary actions (REST and GraphQL), never tools.

Under the policy `oauth.consent`: only a person signed in with Bast's own access token. Everyone manages only
their own connections (with `organizations`, those of the current organization). Disconnecting ends the
connection with `bast.oauth.token.end_connection`, so its access and refresh tokens stop working at once. Nothing
secret is returned: no token, no hash.
"""

from typing import Any

from bast._context import Context
from bast.actions import Action
from bast.auth.actions import require_organization
from bast.errors import NotFound
from bast.hooks import get_hooks
from bast.oauth.models import OAuthConnection
from bast.oauth.token import end_connection

__all__ = ["Disconnect", "ListConnections"]


def _own(ctx: Context) -> dict[str, Any]:
    """The filters that select the caller's own connections (in the current organization, when there are any)."""
    assert ctx.actor.id is not None  # the policy admits only users with an id
    filters: dict[str, Any] = {"user_id": int(ctx.actor.id)}
    if "organizations" in get_hooks().features:
        filters["organization_id"] = require_organization(ctx)
    return filters


class ListConnections(Action):
    """List the MCP clients you have connected, in the current organization (never a token)."""

    policy = "oauth.consent"
    requires = ("oauth",)
    path = "/oauth/connections/list"
    mutates = False

    async def handle(self, ctx: Context) -> list[dict[str, Any]]:
        with_organizations = "organizations" in get_hooks().features
        connections = await OAuthConnection.where(**_own(ctx)).order_by("id").get()
        listed: list[dict[str, Any]] = []
        for c in connections:
            item: dict[str, Any] = {"id": c.id, "client_name": c.client_name, "client_id": c.client_id}
            if with_organizations:
                item["organization_id"] = getattr(c, "organization_id", None)
            item["created_at"] = c.created_at
            item["last_used_at"] = c.last_used_at
            listed.append(item)
        return listed


class Disconnect(Action):
    """Disconnect one of your MCP clients by id: its connection and tokens are deleted."""

    policy = "oauth.consent"
    requires = ("oauth",)
    path = "/oauth/connections/disconnect"

    async def handle(self, ctx: Context, id: int) -> dict[str, Any]:
        connection = await OAuthConnection.where(id=id, **_own(ctx)).first()
        if connection is None:
            raise NotFound("Connection not found")
        assert connection.id is not None
        await end_connection(ctx.session, connection.id)
        return {"ok": True}
