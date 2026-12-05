"""`GET /oauth/authorize`: the browser arrives from an MCP client; Bast checks the client and its redirect,
stores a pending request, and sends the browser on to the app's consent page.

Until the redirect URI is trusted (the client's document lists it exactly), every error goes to the consent
page as `?error=<code>`, never to the client: an attacker could otherwise bounce the browser anywhere. After
that, errors go back to the client's `redirect_uri` with `error`, `state` (when sent) and `iss` (RFC 9207).
No response sets a cookie or carries a page, and none may be cached.
"""

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final
from urllib.parse import quote, urlencode

from pydantic import Field
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route

from bast._context import Context, system
from bast.actions import Action, spec_for
from bast.oauth import AUTHORIZE_PATH, REQUEST_TTL, issuer, resource
from bast.oauth.clients import ClientDocument, ClientRefused, load_client
from bast.oauth.material import new_request_key
from bast.oauth.models import OAuthRequest
from bast.pipeline import run_action
from bast.settings import Settings

__all__ = ["StartAuthorization", "client_redirect", "routes"]

logger = logging.getLogger("bast.oauth")

MAX_REDIRECT_URI: Final = 2048
MAX_STATE: Final = 1024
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


class StartAuthorization(Action):
    """Store an MCP client's authorization request, to wait for the person to approve it; returns its key."""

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
    """The client's (trusted) `redirect_uri` with `params`, then `state` (when the client sent one) and
    `iss` (RFC 9207): where an authorization response sends the browser."""
    params = [*params, *([("state", state)] if state is not None else []), ("iss", iss)]
    return _with_query(redirect_uri, params)


def _redirect(url: str) -> Response:
    # A bare Response: RedirectResponse would quote the already-encoded URL again.
    return Response(status_code=302, headers={"Location": url, **_NO_STORE})


def _trusted(redirect_uri: str, client: ClientDocument) -> bool:
    """Whether the browser may be sent to `redirect_uri`: listed exactly (no normalising), usable as a base
    for the response's query (no fragment), and short enough to store."""
    return redirect_uri in client.redirect_uris and "#" not in redirect_uri and len(redirect_uri) <= MAX_REDIRECT_URI


def routes(settings: Settings) -> list[BaseRoute]:
    """The authorize route (GET)."""
    consent = settings.oauth_consent_url or ""  # `OAuthModule.check` made sure it is set
    iss = issuer(settings)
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

        # The redirect URI is trusted from here on.
        state = query.get("state")

        def to_client(error: str) -> Response:
            return _redirect(client_redirect(redirect_uri, [("error", error)], state, iss))

        if query.get("response_type") != "code":
            return to_client("unsupported_response_type")
        challenge = query.get("code_challenge")
        if challenge is None or query.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(challenge):
            return to_client("invalid_request")
        if state is not None and len(state) > MAX_STATE:
            return to_client("invalid_request")
        sent_resource = query.get("resource")
        if sent_resource is not None and sent_resource != expected_resource:
            return to_client("invalid_target")

        inputs = {
            "client_id": client.client_id,
            "client_name": client.client_name,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge,
        }
        try:
            key = await run_action(spec, inputs, actor=system("oauth"), organization_id=None, via="internal")
        except Exception:
            logger.exception("Storing an OAuth authorization request failed")
            return to_client("server_error")
        return to_consent(request=key)

    return [Route(AUTHORIZE_PATH, authorize, methods=["GET"])]
