"""The discovery documents: protected-resource metadata (RFC 9728) for the MCP door, authorization-server
metadata (RFC 8414) for the app, and the `WWW-Authenticate` challenge that points a client at the first.

Both documents depend only on the settings, so they may be cached by clients and proxies for an hour."""

from typing import Any, Final

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route

from bast.oauth import AUTHORIZE_PATH, RESOURCE_METADATA_PATH, SERVER_METADATA_PATH, TOKEN_PATH, issuer, resource
from bast.rest import json_response
from bast.settings import Settings

__all__ = ["ROOT_RESOURCE_METADATA_PATH", "challenge", "resource_metadata", "routes", "server_metadata"]

ROOT_RESOURCE_METADATA_PATH: Final = "/.well-known/oauth-protected-resource"
"""The root form, for clients that look there rather than at the path-suffixed one."""
CACHE_CONTROL: Final = "public, max-age=3600"


def resource_metadata(settings: Settings) -> dict[str, Any]:
    """The MCP door's protected-resource metadata (RFC 9728)."""
    return {
        "resource": resource(settings),
        "authorization_servers": [issuer(settings)],
        "bearer_methods_supported": ["header"],
    }


def server_metadata(settings: Settings) -> dict[str, Any]:
    """The authorization server's metadata (RFC 8414)."""
    base = issuer(settings)
    return {
        "issuer": base,
        "authorization_endpoint": base + AUTHORIZE_PATH,
        "token_endpoint": base + TOKEN_PATH,
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }


def challenge(settings: Settings) -> str:
    """The `WWW-Authenticate` value of the MCP door's 401: where the protected-resource metadata is."""
    return f'Bearer resource_metadata="{issuer(settings)}{RESOURCE_METADATA_PATH}"'


def routes(settings: Settings) -> list[BaseRoute]:
    """The discovery routes (GET only); the documents are built once, from `settings`."""
    resource_doc = resource_metadata(settings)
    server_doc = server_metadata(settings)
    headers = {"Cache-Control": CACHE_CONTROL}

    async def resource_endpoint(request: Request) -> Response:
        return json_response(resource_doc, headers=headers)

    async def server_endpoint(request: Request) -> Response:
        return json_response(server_doc, headers=headers)

    return [
        Route(RESOURCE_METADATA_PATH, resource_endpoint, methods=["GET"]),
        Route(ROOT_RESOURCE_METADATA_PATH, resource_endpoint, methods=["GET"]),
        Route(SERVER_METADATA_PATH, server_endpoint, methods=["GET"]),
    ]
