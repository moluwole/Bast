"""`GET /oauth/authorize`: the browser arrives from an MCP client; Bast checks the client and its redirect,
stores a pending request, and sends the browser on to the app's consent page.

Every error goes to the consent page as `?error=<code>` (without the client's `state`), never to the client.
With client ID metadata documents anyone can publish a document listing any redirect URI, so a listed one
proves nothing about it: sending errors there would let anyone bounce a browser off the app's domain to any
site, with no person in the loop (an open redirect, RFC 9700 section 4.11.2). Only the person's decision on the
consent page (approve or deny) sends the browser to the client. The codes the consent page can receive:
`invalid_request`, `invalid_client`, `invalid_redirect_uri`, `unsupported_response_type`, `invalid_target`
and `server_error`.

No response sets a cookie or carries a page, and none may be cached.
"""

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final
from urllib.parse import quote, urlencode

from pydantic import Field
from sqlalchemy import and_, delete, or_, select
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route

from bast._context import Context, system
from bast.actions import Action, spec_for
from bast.hooks import get_hooks
from bast.oauth import AUTHORIZE_PATH, REQUEST_TTL, resource
from bast.oauth.clients import ClientDocument, ClientRefused, load_client
from bast.oauth.material import new_request_key
from bast.oauth.models import OAuthRequest
from bast.pipeline import run_action
from bast.settings import Settings

__all__ = ["StartAuthorization", "caller_address", "client_redirect", "routes"]

logger = logging.getLogger("bast.oauth")

MAX_REDIRECT_URI: Final = 2048
MAX_STATE: Final = 1024
CLEANUP_BATCH: Final = 100
"""Expired requests removed at most per new request: far more than the one it adds, so a backlog drains."""
_CHALLENGE: Final = re.compile(r"[A-Za-z0-9._~-]{43,128}")
"""RFC 7636's `code_challenge`: 43 to 128 unreserved characters (an S256 challenge is 43)."""
_PARAMETERS: Final = (
    "response_type",
    "client_id",
    "redirect_uri",
    "code_challenge",
    "code_challenge_method",
    "state",
    "resource",
)
_NO_STORE: Final = {"Cache-Control": "no-store"}


async def _remove_expired(ctx: Context) -> None:
    """Delete the requests nobody can use any more, so unauthenticated sign-ins cannot grow the table forever.

    A request without a code goes once it expires (`expires_at`). A request carrying a code stays until
    `REQUEST_TTL` past the code's expiry (`code_expires_at`): the token endpoint finds a code's row by its hash
    to notice a code presented twice and end the connection it made (RFC 6749 section 4.1.2); once the row is
    gone, a replayed code is only an unknown one (`invalid_grant`, the connection stays). Codes live
    `CODE_TTL` (a minute), so the margin keeps that detection for ten minutes after any code dies, long past
    when its client would exchange it or anyone would replay a code taken from that exchange."""
    table = OAuthRequest.__table__
    now = datetime.now(UTC)
    expired = or_(
        and_(table.c.code_hash.is_(None), table.c.expires_at <= now),
        and_(table.c.code_hash.is_not(None), table.c.code_expires_at <= now - timedelta(seconds=REQUEST_TTL)),
    )
    # Found first, then deleted by primary key with the condition repeated (as `bast.oauth.consent._claim`
    # does): a ranged DELETE would lock the gaps a concurrent insert needs on MariaDB. Bounded per call.
    found = await ctx.session.execute(select(table.c.id).where(expired).limit(CLEANUP_BATCH))
    ids = list(found.scalars())
    if ids:
        await ctx.session.execute(delete(table).where(table.c.id.in_(ids), expired))


class StartAuthorization(Action):
    """Store an MCP client's authorization request, to wait for the person to approve it; returns its key.
    First removes expired requests (`_remove_expired`)."""

    policy = "public"
    internal = True
    requires = ("oauth",)

    async def handle(
        self,
        ctx: Context,
        client_id: Annotated[str, Field(max_length=2048)],
        client_name: Annotated[str, Field(max_length=200)],
        redirect_uri: Annotated[str, Field(max_length=MAX_REDIRECT_URI)],
        state: Annotated[str | None, Field(max_length=MAX_STATE)],
        code_challenge: Annotated[str, Field(max_length=128)],
    ) -> str:
        await _remove_expired(ctx)
        key = new_request_key()
        await OAuthRequest(
            key=key,
            client_id=client_id,
            client_name=client_name,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=code_challenge,
            expires_at=datetime.now(UTC) + timedelta(seconds=REQUEST_TTL),
        ).save()
        return key


def _with_query(url: str, params: list[tuple[str, str]]) -> str:
    """`url` with `params` appended to its query (URL-encoded)."""
    separator = "" if url.endswith(("?", "&")) else "&" if "?" in url else "?"
    return url + separator + urlencode(params, quote_via=quote)


def client_redirect(redirect_uri: str, params: list[tuple[str, str]], state: str | None, iss: str) -> str:
    """The client's `redirect_uri` with `params`, then `state` (when the client sent one) and `iss` (RFC 9207):
    where the person's decision (approve or deny) sends the browser."""
    params = [*params, *([("state", state)] if state is not None else []), ("iss", iss)]
    return _with_query(redirect_uri, params)


def caller_address(request: Request) -> str | None:
    """The caller's address after the trusted proxies, as the doors work it out, for the audit entry."""
    peer = request.client.host if request.client is not None else None
    return get_hooks().client_addresses.resolve(peer, request.headers)


_STATE: Final = re.compile(r"[\x20-\x7e]*")
"""What a `state` may hold (RFC 6749 appendix A.5): printable ASCII."""


def _redirect(url: str) -> Response:
    # A bare Response: RedirectResponse would quote the already-encoded URL again.
    return Response(status_code=302, headers={"Location": url, **_NO_STORE})


def _trusted(redirect_uri: str, client: ClientDocument) -> bool:
    """Whether `redirect_uri` may be stored for the person's decision to send the browser to: listed
    (`ClientDocument.lists`), usable as a base for the response's query (no fragment), and short enough to store."""
    return client.lists(redirect_uri) and "#" not in redirect_uri and len(redirect_uri) <= MAX_REDIRECT_URI


def routes(settings: Settings) -> list[BaseRoute]:
    """The authorize route (GET)."""
    consent = settings.oauth_consent_url or ""  # `OAuthModule.check` made sure it is set
    expected_resource = resource(settings)
    spec = spec_for(StartAuthorization)

    def to_consent(**params: str) -> Response:
        return _redirect(_with_query(consent, list(params.items())))

    async def authorize(request: Request) -> Response:
        if request.method != "GET":  # Starlette adds HEAD to a GET route: a HEAD must not store a request
            return Response(status_code=405, headers={"Allow": "GET", **_NO_STORE})
        query = request.query_params
        if any(len(query.getlist(name)) > 1 for name in _PARAMETERS):
            return to_consent(error="invalid_request")
        client_id = query.get("client_id")
        if not client_id:
            return to_consent(error="invalid_request")
        try:
            client = await load_client(client_id)
        except ClientRefused as refused:
            return to_consent(error=refused.code)
        except Exception:
            logger.exception("Checking an OAuth client's metadata document failed unexpectedly")
            return to_consent(error="server_error")
        redirect_uri = query.get("redirect_uri")
        if redirect_uri is None or not _trusted(redirect_uri, client):
            return to_consent(error="invalid_redirect_uri")
        if query.get("response_type") != "code":
            return to_consent(error="unsupported_response_type")
        challenge = query.get("code_challenge")
        if challenge is None or query.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(challenge):
            return to_consent(error="invalid_request")
        state = query.get("state")
        if state is not None and not (len(state) <= MAX_STATE and _STATE.fullmatch(state)):
            return to_consent(error="invalid_request")
        sent_resource = query.get("resource")
        if sent_resource is not None and sent_resource != expected_resource:
            return to_consent(error="invalid_target")

        inputs = {
            "client_id": client.client_id,
            "client_name": client.client_name,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge,
        }
        try:
            key = await run_action(
                spec,
                inputs,
                actor=system("oauth"),
                organization_id=None,
                via="internal",
                client_address=caller_address(request),
            )
        except Exception:
            logger.exception("Storing an OAuth authorization request failed")
            return to_consent(error="server_error")
        return to_consent(request=key)

    return [Route(AUTHORIZE_PATH, authorize, methods=["GET"])]
