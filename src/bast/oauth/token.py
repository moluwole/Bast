"""`POST /oauth/token`: an MCP client exchanges its authorization code (with PKCE) for tokens, and refreshes them.

The route speaks OAuth's wire format (RFC 6749 section 5): a form-encoded body, a JSON answer, errors as
`400 {"error": <code>}`, never cached. The work runs in two internal actions (audited, for the system actor
`oauth`, in the connection's organization when there is one):

- `ExchangeCode` claims the request by its code with one conditional UPDATE that must change exactly one row,
  so two exchanges of one code cannot both win. It then checks the client, the redirect URI and the PKCE
  verifier; a failure rolls the claim back (a wrong guess does not use the code up). A code presented after
  it was used, or by two exchanges at once, ends the connection it made (RFC 6749 section 4.1.2).
- `RefreshConnection` rotates: the refresh token is marked used with one conditional UPDATE, and a new pair
  is issued. A used refresh token presented again ends the connection. Before rotating, the account is
  checked as the MCP caller step checks it (`bast.oauth.accounts`), so a refusal there is `invalid_grant`
  and a client cannot loop on refreshes.

Ending a connection must outlast the refusal that detects the reuse: it runs after the action has rolled
back (`BastError.after_rollback`), in a transaction of its own.

No secret reaches the audit log: the route passes the code's sha256 (`code_hash`, redacted as the hidden
field of `OAuthRequest` it matches), the verifier's S256 challenge (public: the client sent it to
`/oauth/authorize`), and the refresh token under a name the key-based redaction covers.
"""

import base64
import hashlib
import hmac
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final, TypedDict, cast
from urllib.parse import parse_qsl

from pydantic import Field
from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route

from bast._context import Context, context, system
from bast.actions import Action, spec_for
from bast.auth.tokens import hash_token
from bast.errors import BastError, InvalidInput, TooLarge
from bast.auth.actions import locked_user
from bast.hooks import get_hooks
from bast.oauth import ACCESS_TOKEN_TTL, REFRESH_TOKEN_TTL, TOKEN_PATH, resource
from bast.oauth.authorize import caller_address
from bast.oauth.accounts import connection_account, delete_connections, delete_tokens
from bast.oauth.material import new_access_token, new_refresh_token, parse_refresh_token
from bast.oauth.models import OAuthConnection, OAuthRequest, OAuthToken
from bast.pipeline import run_action
from bast.rest import json_response
from bast.settings import Settings, get_settings

__all__ = ["ExchangeCode", "RefreshConnection", "TokenError", "end_connection", "issue_pair", "routes"]

logger = logging.getLogger("bast.oauth")

_ACTOR: Final = system("oauth")
_HEADERS: Final = {"Cache-Control": "no-store", "Pragma": "no-cache"}
MAX_BODY: Final = 32 * 1024
"""Bytes: the largest form accepted (a client id and a redirect URI of 2048 characters each, percent-encoded)."""
_FORM: Final = "application/x-www-form-urlencoded"
_VERIFIER: Final = re.compile(r"[A-Za-z0-9._~-]{43,128}")
"""RFC 7636's `code_verifier`: 43 to 128 unreserved characters."""

Url = Annotated[str, Field(max_length=2048)]


class TokenError(BastError):
    """A refusal in OAuth's terms: the route answers `400 {"error": code}`. `code` is one of `invalid_request`,
    `invalid_grant`, `unsupported_grant_type`, `invalid_target`."""

    status = 400

    def __init__(self, code: str) -> None:
        super().__init__(f"OAuth token request refused: {code}")
        self.code = code


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _invalid_grant() -> TokenError:
    return TokenError("invalid_grant")


def _check_resource(sent: str | None) -> None:
    """RFC 8707: a `resource` sent must be the MCP door; tokens are for nothing else."""
    if sent is not None and sent != resource(get_settings()):
        raise TokenError("invalid_target")


def _rowcount(result: Any) -> int:
    return cast(CursorResult[Any], result).rowcount


async def end_connection(session: AsyncSession, connection_id: int) -> None:
    """Delete a connection and its tokens (idempotent: deleting it again changes nothing)."""
    await delete_connections(session, [connection_id])


def _ending(find: Callable[[AsyncSession], Awaitable[int | None]], organization_id: int | None) -> TokenError:
    """`invalid_grant`, carrying the end of the connection `find` names (once the action has rolled back)."""

    async def end(own: Context) -> None:
        connection_id = await find(own.session)
        if connection_id is not None:
            await end_connection(own.session, connection_id)

    return _invalid_grant().after_rollback(end, actor=_ACTOR, label="oauth.end_connection", org=organization_id)


class TokenResult(TypedDict):
    """The token response (RFC 6749 section 5.1): the tokens themselves, shown only here."""

    access_token: str
    token_type: str
    expires_in: int
    refresh_token: str


async def issue_pair(connection: OAuthConnection) -> TokenResult:
    """A new access and refresh token for `connection`, stored as hashes; the token response (RFC 6749 5.1)."""
    now = _utcnow()
    access, access_prefix, access_hash = new_access_token()
    refresh, refresh_prefix, refresh_hash = new_refresh_token()
    for kind, prefix, secret_hash, ttl in (
        ("access", access_prefix, access_hash, ACCESS_TOKEN_TTL),
        ("refresh", refresh_prefix, refresh_hash, REFRESH_TOKEN_TTL),
    ):
        await OAuthToken(
            connection_id=connection.id,
            kind=kind,
            prefix=prefix,
            secret_hash=secret_hash,
            expires_at=now + timedelta(seconds=ttl),
        ).save()
    return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TOKEN_TTL, "refresh_token": refresh}


async def _find_code(ctx: Context, code_hash: str) -> OAuthRequest | None:
    """The request this code was issued for (unlocked: the claim decides)."""
    table = OAuthRequest.__table__
    return (await ctx.session.execute(select(OAuthRequest).where(table.c.code_hash == code_hash))).scalars().first()


class ExchangeCode(Action):
    """Exchange an authorization code for a connection and its first tokens (module docstring)."""

    policy = "public"
    internal = True
    requires = ("oauth",)
    resource = OAuthRequest  # so `code_hash`, its hidden field, is redacted from the audit log

    async def handle(
        self,
        ctx: Context,
        code_hash: Annotated[str, Field(max_length=64)],
        client_id: Url,
        redirect_uri: Url,
        verifier_challenge: Annotated[str | None, Field(max_length=64)],
        resource: Url | None = None,
    ) -> TokenResult:
        _check_resource(resource)
        row = await _find_code(ctx, code_hash)
        if row is None:
            raise _invalid_grant()
        request_id = row.id

        async def made_by_code(session: AsyncSession) -> int | None:
            table = OAuthRequest.__table__
            found = await session.execute(select(table.c.connection_id).where(table.c.id == request_id))
            return found.scalar_one_or_none()

        if row.used_at is not None:
            raise _ending(made_by_code, row.organization_id)
        if row.user_id is not None:
            # So that an approval counts this as a code or as a connection, never as neither (lock order: user, request).
            await locked_user(ctx, row.user_id)
        # The claim, by primary key with every condition repeated (`bast.oauth.consent._claim` says why).
        table = OAuthRequest.__table__
        now = _utcnow()
        claimed = await ctx.session.execute(
            update(table)
            .where(
                table.c.id == request_id,
                table.c.code_hash == code_hash,
                table.c.used_at.is_(None),
                table.c.code_expires_at > now,
            )
            .values(used_at=now)
        )
        if _rowcount(claimed) != 1:
            if row.code_expires_at is None or row.code_expires_at <= now:
                raise _invalid_grant()
            # Unused and unexpired a moment ago: another exchange of this code won the claim.
            raise _ending(made_by_code, row.organization_id)
        # From here a refusal rolls the claim back.
        if (
            row.user_id is None
            or row.decided_at is None
            or client_id != row.client_id
            or redirect_uri != row.redirect_uri
            or verifier_challenge is None
            or not hmac.compare_digest(verifier_challenge.encode(), row.code_challenge.encode())
        ):
            raise _invalid_grant()
        connection = OAuthConnection(user_id=row.user_id, client_id=row.client_id, client_name=row.client_name)
        # It dates from the approval: a membership the person got after approving, by leaving and coming back
        # within the code's minute, is newer than the connection, so the account check refuses it.
        connection.created_at = row.decided_at
        if "organizations" in get_hooks().features:
            if row.organization_id is None:
                raise _invalid_grant()
            connection.organization_id = row.organization_id  # pyright: ignore[reportAttributeAccessIssue]
        await connection.save()
        # The account as approved a minute ago may have changed since (deactivated, left the organization).
        if await connection_account(ctx.session, connection.id) is None:
            raise _invalid_grant()
        await ctx.session.execute(update(table).where(table.c.id == request_id).values(connection_id=connection.id))
        return await issue_pair(connection)


class RefreshConnection(Action):
    """Rotate a connection's refresh token: a new pair; the presented token stops working (module docstring)."""

    policy = "public"
    internal = True
    requires = ("oauth",)
    resource = OAuthToken

    async def handle(
        self,
        ctx: Context,
        refresh_token: Annotated[str, Field(max_length=128)],
        client_id: Url,
        resource: Url | None = None,
    ) -> TokenResult:
        _check_resource(resource)
        prefix = parse_refresh_token(refresh_token)
        if prefix is None:
            raise _invalid_grant()
        tokens = OAuthToken.__table__
        statement = select(OAuthToken).where(tokens.c.prefix == prefix, tokens.c.kind == "refresh")
        token = (await ctx.session.execute(statement)).scalars().first()
        if token is None or not hmac.compare_digest(hash_token(refresh_token), token.secret_hash):
            raise _invalid_grant()
        now = _utcnow()
        if token.expires_at <= now:
            raise _invalid_grant()
        connections = OAuthConnection.__table__
        found = await ctx.session.execute(select(OAuthConnection).where(connections.c.id == token.connection_id))
        connection = found.scalars().first()
        if connection is None or not hmac.compare_digest(client_id.encode(), connection.client_id.encode()):
            raise _invalid_grant()
        connection_id = connection.id
        organization_id = cast(int | None, getattr(connection, "organization_id", None))

        async def this_connection(session: AsyncSession) -> int | None:
            return connection_id

        if token.used_at is not None:
            raise _ending(this_connection, organization_id)  # someone else rotated it: assume it was stolen
        if await connection_account(ctx.session, connection_id) is None:
            raise _invalid_grant()
        rotated = await ctx.session.execute(
            update(tokens).where(tokens.c.id == token.id, tokens.c.used_at.is_(None)).values(used_at=now)
        )
        if _rowcount(rotated) != 1:
            raise _ending(this_connection, organization_id)  # a concurrent refresh rotated it first
        await ctx.session.execute(update(connections).where(connections.c.id == connection_id).values(last_used_at=now))
        # Expired rows of this connection can no longer be used, nor reveal a reuse: keep the table bounded.
        await delete_tokens(ctx.session, tokens.c.connection_id == connection_id, tokens.c.expires_at <= now)
        return await issue_pair(connection)


class _BadForm(Exception):
    pass


async def _form(request: Request) -> dict[str, str]:
    """The form's fields, without empty ones (RFC 6749 3.1: a parameter without a value is omitted).
    `_BadForm` for another content type, a body over MAX_BODY (or over REQUEST_MAX_BYTES), bytes that are not
    UTF-8, or a repeated field."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != _FORM:
        raise _BadForm
    body = b""
    try:
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                raise _BadForm
    except TooLarge:  # the app-wide REQUEST_MAX_BYTES, when it is below MAX_BODY: still an OAuth error
        raise _BadForm from None
    try:
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True, encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, ValueError):
        raise _BadForm from None
    fields: dict[str, str] = {}
    for name, value in pairs:
        if name in fields:  # RFC 6749 3.2: no parameter more than once
            raise _BadForm
        fields[name] = value
    return {name: value for name, value in fields.items() if value}


def _s256(verifier: str | None) -> str | None:
    """The S256 challenge of a well-formed verifier; None for a missing or malformed one (`invalid_grant`)."""
    if verifier is None or not _VERIFIER.fullmatch(verifier):
        return None
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


async def _organization_of_code(code_hash: str) -> int | None:
    """The organization the code was approved for, to file the audit entry under (None if unknown)."""
    if "organizations" not in get_hooks().features:
        return None
    table = OAuthRequest.__table__
    async with context(actor=_ACTOR, org=None, label="oauth.token") as ctx:
        found = await ctx.session.execute(select(table.c.organization_id).where(table.c.code_hash == code_hash))
        return found.scalar_one_or_none()


async def _organization_of_refresh(refresh_token: str) -> int | None:
    """The organization of the refresh token's connection, to file the audit entry under (None if unknown)."""
    prefix = parse_refresh_token(refresh_token)
    if prefix is None or "organizations" not in get_hooks().features:
        return None
    tokens, connections = OAuthToken.__table__, OAuthConnection.__table__
    statement = (
        select(connections.c.organization_id)
        .select_from(tokens.join(connections, connections.c.id == tokens.c.connection_id))
        .where(tokens.c.prefix == prefix)
    )
    async with context(actor=_ACTOR, org=None, label="oauth.token") as ctx:
        return (await ctx.session.execute(statement)).scalar_one_or_none()


def _error(code: str) -> Response:
    return json_response({"error": code}, status=400, headers=_HEADERS)


def routes(settings: Settings) -> list[BaseRoute]:
    """The token route (POST)."""
    exchange, refresh = spec_for(ExchangeCode), spec_for(RefreshConnection)

    async def run(
        request: Request, spec: Any, inputs: dict[str, Any], organization: Awaitable[int | None]
    ) -> Response:
        """Run the action, filed under the `organization` it finds; every failure answers in OAuth's terms."""
        try:
            organization_id = await organization
            answer = await run_action(
                spec,
                inputs,
                actor=_ACTOR,
                organization_id=organization_id,
                via="internal",
                client_address=caller_address(request),
            )
        except TokenError as refused:
            return _error(refused.code)
        except InvalidInput:
            return _error("invalid_request")
        except Exception:
            logger.exception("An OAuth token request failed unexpectedly")
            return json_response({"error": "server_error"}, status=500, headers=_HEADERS)
        return json_response(answer, headers=_HEADERS)

    async def token(request: Request) -> Response:
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST", **_HEADERS})
        try:
            form = await _form(request)
        except _BadForm:
            return _error("invalid_request")
        grant_type = form.get("grant_type")
        if grant_type is None:
            return _error("invalid_request")
        if grant_type == "authorization_code":
            code, client_id, redirect_uri = form.get("code"), form.get("client_id"), form.get("redirect_uri")
            if code is None or client_id is None or redirect_uri is None:
                return _error("invalid_request")
            code_hash = hash_token(code)
            inputs = {
                "code_hash": code_hash,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "verifier_challenge": _s256(form.get("code_verifier")),
                "resource": form.get("resource"),
            }
            return await run(request, exchange, inputs, _organization_of_code(code_hash))
        if grant_type == "refresh_token":
            refresh_token, client_id = form.get("refresh_token"), form.get("client_id")
            if refresh_token is None or client_id is None:
                return _error("invalid_request")
            inputs = {"refresh_token": refresh_token, "client_id": client_id, "resource": form.get("resource")}
            return await run(request, refresh, inputs, _organization_of_refresh(refresh_token))
        return _error("unsupported_grant_type")

    # Other methods are routed here too, so their 405 carries the no-store headers.
    return [Route(TOKEN_PATH, token, methods=["GET", "POST", "PUT", "PATCH", "DELETE"])]
