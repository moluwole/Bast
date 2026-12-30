"""Create, list and revoke personal MCP tokens: ordinary actions on REST and GraphQL, never tools.

A token is shown once, in the response that creates it; only its prefix and sha256 hash are stored.
Everyone manages only their own tokens. Revoking deletes the row. No `mcp` SDK code is imported here.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, TypedDict

from pydantic import Field

from bast._context import Actor, Context
from bast.actions import Action
from bast.auth.actions import Name, require_organization, utcnow
from bast.auth.results import OkResult, ShownOrganizationId
from bast.errors import FieldError, InvalidInput, NotFound
from bast.hooks import get_hooks
from bast.mcp.tokens import McpToken, new_mcp_token
from bast.models.ids import key_of, model_ref, shown_id, shown_key, shown_ref
from bast.policies import register_builtin
from bast.settings import get_settings


def _is_user(actor: Actor, record: Any | None = None) -> bool:
    """Only a signed-in user manages personal tokens (not an API key, not anonymous)."""
    return actor.type == "user"


register_builtin("mcp_tokens.manage", _is_user)

if TYPE_CHECKING:
    McpTokenId = Any
else:
    McpTokenId = model_ref("McpToken")
"""A personal token's id as a client sends it: its primary key, or its public id with public ids on."""

if TYPE_CHECKING:
    ShownMcpTokenId = Any
else:
    ShownMcpTokenId = shown_ref("McpToken")


class _InOrganization(TypedDict):
    """The organization a token is bound to: absent without the `organizations` feature."""

    organization_id: NotRequired[ShownOrganizationId]


class CreateMcpTokenResult(_InOrganization):
    """A new personal token. `token` is the token itself, shown only here."""

    id: ShownMcpTokenId
    name: str
    prefix: str
    expires_at: datetime
    token: str


class McpTokenOut(TypedDict):
    """A personal token as its owner sees it, without the token. `expires_at` is null for one that never expires."""

    id: ShownMcpTokenId
    name: str
    prefix: str
    created_at: datetime
    expires_at: datetime | None


def _own(ctx: Context) -> dict[str, Any]:
    """The filters that select the caller's own tokens (in the current organization, when there are any)."""
    filters: dict[str, Any] = {"user_id": int(ctx.actor.id or 0)}
    if "organizations" in get_hooks().features:
        filters["organization_id"] = require_organization(ctx)
    return filters


class CreateMcpToken(Action):
    """Create a personal token for AI clients, bound to the current organization. The token is shown only in this response.

    A name you already use for a token in this organization is refused (`validation_error` on `name`). Every token
    expires: after `expires_in_days` (1-3650) days, or, when that is omitted or null, `MCP_TOKEN_DEFAULT_TTL_DAYS`.

    You may hold at most `MCP_TOKEN_MAX_PER_USER` live (unexpired) tokens in the organization (per user, when there are
    none); at the cap the call is refused with `validation_error` until you revoke one. Expired tokens do not count.
    Creating a token first deletes your own expired tokens in this organization (so their names can be reused and they
    leave the list); other users' tokens, other organizations' and tokens without an expiry are never touched.
    The check is not atomic: concurrent creates just under the cap can all succeed, overshooting it by the number of
    racing requests. That is accepted: the cap bounds abuse, it is not an accounting guarantee."""

    policy = "mcp_tokens.manage"
    requires = ("auth", "mcp")
    path = "/auth/mcp-tokens"

    async def handle(
        self, ctx: Context, name: Name, expires_in_days: Annotated[int, Field(ge=1, le=3650)] | None = None
    ) -> CreateMcpTokenResult:
        now = utcnow()
        for expired in await McpToken.where(**_own(ctx), expires_at__lte=now).get():
            await expired.delete()
        if await McpToken.where(**_own(ctx), name=name).first() is not None:
            raise InvalidInput(
                "You already have a token with this name", details={"name": FieldError(code="name_taken", message="You already have a token with this name")}
            )
        cap = get_settings().mcp_token_max_per_user
        live = await McpToken.where(**_own(ctx), expires_at__isnull=True).count()
        live += await McpToken.where(**_own(ctx), expires_at__gt=now).count()
        if live >= cap:
            raise InvalidInput(f"You already have the maximum of {cap} personal MCP tokens; revoke one first")
        plaintext, prefix, secret_hash = new_mcp_token()
        days = get_settings().mcp_token_default_ttl_days if expires_in_days is None else expires_in_days
        expires_at = utcnow() + timedelta(days=days)
        token = McpToken(
            user_id=int(ctx.actor.id or 0), name=name, prefix=prefix, secret_hash=secret_hash, expires_at=expires_at
        )
        bound: _InOrganization = {}
        if "organizations" in get_hooks().features:
            from bast.models import registry

            token.organization_id = organization_id = require_organization(ctx)  # pyright: ignore[reportAttributeAccessIssue]
            bound["organization_id"] = await shown_key(registry.models["Organization"], organization_id)
        await token.save()
        return {"id": shown_id(token), "name": name, "prefix": prefix, "expires_at": expires_at, **bound, "token": plaintext}


class ListMcpTokens(Action):
    """List your own personal tokens in the current organization (never the token itself)."""

    policy = "mcp_tokens.manage"
    requires = ("auth", "mcp")
    path = "/auth/mcp-tokens/list"
    mutates = False

    async def handle(self, ctx: Context) -> list[McpTokenOut]:
        tokens = await McpToken.where(**_own(ctx)).order_by("id").get()
        return [
            {"id": shown_id(t), "name": t.name, "prefix": t.prefix, "created_at": t.created_at, "expires_at": t.expires_at}
            for t in tokens
        ]


class RevokeMcpToken(Action):
    """Revoke one of your own personal tokens by id."""

    policy = "mcp_tokens.manage"
    requires = ("auth", "mcp")
    path = "/auth/mcp-tokens/revoke"

    async def handle(self, ctx: Context, id: McpTokenId) -> OkResult:  # `id`, not `token_id`: audit redacts keys containing "token"
        key = await key_of(McpToken, id)
        token = None if key is None else await McpToken.where(id=key, **_own(ctx)).first()
        if token is None:
            raise NotFound("Token not found")
        await token.delete()
        return {"ok": True}
