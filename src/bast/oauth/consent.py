"""The consent actions the app's own frontend calls: read a pending sign-in request, approve it, deny it.

Ordinary actions (REST and GraphQL, never tools) under the policy `oauth.consent`: only a person signed in
with Bast's own access token (actor type `"user"`) may call them; an API key or an anonymous caller is
refused. The request key (from the consent page's `?request=`) is the input `request`.

- An unknown key, an expired request and one already approved or denied all get the same `NotFound`.
- Approve and deny claim the request with one conditional UPDATE (undecided and unexpired) and check that it
  changed exactly one row, so a request is decided once, however many calls race for it.
- Approve checks the chosen organization's membership (with `organizations`) before it claims: a refusal
  leaves the request pending. Both run in the action's one transaction.
- The authorization code exists only in the returned `redirect_to`: the row stores its hash, and the audit
  log records the inputs, never the output.
"""

import ipaddress
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final, cast
from urllib.parse import urlsplit

from pydantic import Field
from sqlalchemy import CursorResult, select, update

from bast._context import Actor, Context
from bast.actions import Action
from bast.errors import NotFound, PolicyDenied
from bast.hooks import get_hooks
from bast.oauth import CODE_TTL, issuer
from bast.oauth.authorize import client_redirect
from bast.oauth.material import new_code
from bast.oauth.models import OAuthRequest
from bast.policies import register_builtin
from bast.settings import get_settings

__all__ = ["ApproveAuthorization", "ApproveAuthorizationWithoutOrganizations", "DenyAuthorization", "ReadAuthorization"]

_GONE: Final = "Sign-in request not found or expired"
_NOT_MEMBER: Final = "You are not a member of this organization"

RequestKey = Annotated[str, Field(min_length=1, max_length=64)]


def _signed_in_person(actor: Actor, record: Any | None = None) -> bool:
    """A person signed in with Bast's own access token: not an API key, a system task or nobody."""
    return actor.type == "user" and actor.id is not None


register_builtin("oauth.consent", _signed_in_person)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _user_id(ctx: Context) -> int:
    assert ctx.actor.id is not None  # the policy admits only users with an id
    return int(ctx.actor.id)


def _is_local(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def _pending(ctx: Context, key: str) -> OAuthRequest:
    """The request with this key, if it is still undecided and unexpired; `NotFound` otherwise (one message)."""
    table = OAuthRequest.__table__
    statement = select(OAuthRequest).where(
        table.c.key == key, table.c.decided_at.is_(None), table.c.expires_at > _utcnow()
    )
    found = (await ctx.session.execute(statement)).scalars().first()
    if found is None:
        raise NotFound(_GONE)
    return found


async def _claim(ctx: Context, key: str, **values: Any) -> OAuthRequest:
    """Decide the request: set `decided_at` and `values` if it is still undecided and unexpired, in one UPDATE
    that must change exactly one row (two racing calls: one wins, the other gets `NotFound`). Returns the row.

    The id is found first and the UPDATE goes by primary key (with every condition repeated), as
    `bast.auth.actions.locked_by_hash` explains: a write through a unique secondary index takes a next-key
    lock on MariaDB, which can deadlock with a concurrent insert into the same index."""
    row = await _pending(ctx, key)
    table = OAuthRequest.__table__
    now = _utcnow()
    result = await ctx.session.execute(
        update(table)
        .where(table.c.id == row.id, table.c.key == key, table.c.decided_at.is_(None), table.c.expires_at > now)
        .values(decided_at=now, **values)
    )
    if cast(CursorResult[Any], result).rowcount != 1:
        raise NotFound(_GONE)
    return row


def _back_to_client(row: OAuthRequest, params: list[tuple[str, str]]) -> str:
    return client_redirect(row.redirect_uri, params, row.state, issuer(get_settings()))


async def _approve(ctx: Context, key: str, organization_id: int | None) -> dict[str, Any]:
    code, code_hash = new_code()
    now = _utcnow()
    row = await _claim(
        ctx,
        key,
        user_id=_user_id(ctx),
        organization_id=organization_id,
        code_hash=code_hash,
        code_expires_at=now + timedelta(seconds=CODE_TTL),
    )
    return {"redirect_to": _back_to_client(row, [("code", code)])}


class ReadAuthorization(Action):
    """A pending sign-in request, for the consent page: the client, where it sends the browser back to (warn
    when that is this machine), and (with `organizations`) the organizations the person may choose from.
    Reading does not use the request up.

    `redirect_scheme` is the redirect URI's scheme, lower-cased: `https`, `http` (this machine only), or a
    reverse-domain name such as `com.example.app`, an app on the person's device. For the last kind
    `redirect_host` is empty or a word the app chose, so the page names the app by its scheme instead."""

    policy = "oauth.consent"
    requires = ("oauth",)
    path = "/oauth/requests/read"
    mutates = False

    async def handle(self, ctx: Context, request: RequestKey) -> dict[str, Any]:
        row = await _pending(ctx, request)
        parts = urlsplit(row.redirect_uri)
        host = parts.hostname or ""
        answer: dict[str, Any] = {
            "client_name": row.client_name,
            "client_id": row.client_id,
            "redirect_scheme": parts.scheme.lower(),
            "redirect_host": host,
            # This request's redirect URI, which the client's document lists: true whenever every listed one
            # is local (the spec's warning), and also when the client asked for a local one among others.
            "localhost_only": _is_local(host),
        }
        if "organizations" in get_hooks().features:
            from bast.organizations.models import Membership, Organization

            memberships, organizations = Membership.__table__, Organization.__table__
            statement = (
                select(organizations.c.id, organizations.c.name)
                .select_from(organizations.join(memberships, memberships.c.organization_id == organizations.c.id))
                .where(memberships.c.user_id == _user_id(ctx))
                .order_by(organizations.c.name, organizations.c.id)
            )
            rows = (await ctx.session.execute(statement)).all()
            answer["organizations"] = [{"id": org_id, "name": name} for org_id, name in rows]
        return answer


class ApproveAuthorization(Action):
    """Approve a pending sign-in request for one of the person's organizations; returns the URL to send the
    browser to (the client's, with the authorization code)."""

    policy = "oauth.consent"
    requires = ("oauth", "organizations")
    path = "/oauth/requests/approve"

    async def handle(self, ctx: Context, request: RequestKey, organization_id: int) -> dict[str, Any]:
        from bast.organizations.models import Membership

        # Checked before the claim, in the same transaction: a refusal leaves the request pending.
        if await Membership.where(user_id=_user_id(ctx), organization_id=organization_id).first() is None:
            raise PolicyDenied(_NOT_MEMBER)
        return await _approve(ctx, request, organization_id)


class ApproveAuthorizationWithoutOrganizations(Action):
    """Approve a pending sign-in request; returns the URL to send the browser to (the client's, with the
    authorization code). The approve of apps without the `organizations` feature (same path and field)."""

    policy = "oauth.consent"
    requires = ("oauth",)
    excluded_by = ("organizations",)
    path = "/oauth/requests/approve"
    graphql_name = "approveAuthorization"

    async def handle(self, ctx: Context, request: RequestKey) -> dict[str, Any]:
        return await _approve(ctx, request, None)


class DenyAuthorization(Action):
    """Deny a pending sign-in request; returns the URL to send the browser to (the client's, with
    `error=access_denied`)."""

    policy = "oauth.consent"
    requires = ("oauth",)
    path = "/oauth/requests/deny"

    async def handle(self, ctx: Context, request: RequestKey) -> dict[str, Any]:
        row = await _claim(ctx, request)
        return {"redirect_to": _back_to_client(row, [("error", "access_denied")])}
