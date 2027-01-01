"""List and disconnect the MCP clients a person has connected: ordinary actions (REST and GraphQL), never tools.

Under the policy `oauth.consent`: only a signed-in person. Everyone manages only
their own connections (with `organizations`, those of the current organization). Disconnecting ends the
connection with `bast.oauth.token.end_connection`, so its access and refresh tokens stop working at once. Nothing
secret is returned: no token, no hash.
"""

from datetime import datetime
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from bast._context import Context
from bast.actions import Action
from bast.auth.actions import require_organization
from bast.auth.results import OkResult, ShownOrganizationId
from bast.errors import NotFound
from bast.hooks import get_hooks
from bast.models.ids import key_of, model_ref, shown_id, shown_key, shown_ref
from bast.oauth.models import OAuthConnection
from bast.oauth.token import end_connection

__all__ = ["Disconnect", "ListConnections"]

if TYPE_CHECKING:
    ConnectionId = Any
    ShownConnectionId = Any
else:
    ConnectionId = model_ref("OAuthConnection")
    ShownConnectionId = shown_ref("OAuthConnection")


class _InOrganization(TypedDict):
    """The organization of a connection: absent without the `organizations` feature."""

    organization_id: NotRequired[ShownOrganizationId]


class ConnectionOut(_InOrganization):
    """A connected client as its person sees it. `client_id` is the URL of the client's document. `organization_id`
    is absent without the `organizations` feature; `last_used_at` is null until the client first gets tokens again."""

    id: ShownConnectionId
    client_name: str
    client_id: str
    created_at: datetime
    last_used_at: datetime | None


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

    async def handle(self, ctx: Context) -> list[ConnectionOut]:
        bound: _InOrganization = {}
        if "organizations" in get_hooks().features:
            from bast.models import registry

            bound["organization_id"] = await shown_key(registry.models["Organization"], require_organization(ctx))
        connections = await OAuthConnection.where(**_own(ctx)).order_by("id").get()
        return [
            {
                "id": shown_id(c),
                "client_name": c.client_name,
                "client_id": c.client_id,
                **bound,
                "created_at": c.created_at,
                "last_used_at": c.last_used_at,
            }
            for c in connections
        ]


class Disconnect(Action):
    """Disconnect one of your MCP clients by id: its connection and tokens are deleted."""

    policy = "oauth.consent"
    requires = ("oauth",)
    path = "/oauth/connections/disconnect"

    async def handle(self, ctx: Context, id: ConnectionId) -> OkResult:
        key = await key_of(OAuthConnection, id)
        connection = None if key is None else await OAuthConnection.where(id=key, **_own(ctx)).first()
        if connection is None:
            raise NotFound("Connection not found")
        assert connection.id is not None
        await end_connection(ctx.session, connection.id)
        return {"ok": True}
