"""Sign-in for MCP clients (the `oauth` feature): the app is its own OAuth authorization server for its MCP door."""

from typing import Final

from bast.mcp import PATH
from bast.oauth.models import OAuthConnection, OAuthRequest, OAuthToken
from bast.settings import Settings

__all__ = [
    "OAuthConnection",
    "OAuthRequest",
    "OAuthToken",
    "ACCESS_TOKEN_TTL",
    "AUTHORIZE_PATH",
    "CODE_TTL",
    "REFRESH_TOKEN_TTL",
    "REQUEST_TTL",
    "RESOURCE_METADATA_PATH",
    "SERVER_METADATA_PATH",
    "TOKEN_PATH",
    "issuer",
    "resource",
]

ACCESS_TOKEN_TTL: Final = 3600
"""Seconds (as the other lifetimes below)."""
REFRESH_TOKEN_TTL: Final = 30 * 86400
"""From its issue; each use rotates it."""
REQUEST_TTL: Final = 600
"""How long a client's pending request waits for the person to approve it."""
CODE_TTL: Final = 60

AUTHORIZE_PATH: Final = "/oauth/authorize"
TOKEN_PATH: Final = "/oauth/token"
RESOURCE_METADATA_PATH: Final = "/.well-known/oauth-protected-resource" + PATH
SERVER_METADATA_PATH: Final = "/.well-known/oauth-authorization-server"


def issuer(settings: Settings) -> str:
    """The authorization server's identifier: `APP_URL` without a trailing slash."""
    return settings.app_url.rstrip("/")


def resource(settings: Settings) -> str:
    """The protected resource the tokens are for: the MCP door's URL."""
    return issuer(settings) + PATH


# Last: they read the names above. Importing them registers the internal actions `StartAuthorization`,
# `ExchangeCode` and `RefreshConnection`, the consent actions, the connection actions and the `oauth.consent` policy.
from bast.oauth import authorize as authorize  # noqa: E402
from bast.oauth import consent as consent  # noqa: E402
from bast.oauth import token as token  # noqa: E402
from bast.oauth import connections as connections  # noqa: E402
