"""The `oauth` feature: MCP clients sign in to the app's MCP door through the person's own account."""

import re
from typing import TYPE_CHECKING, Final, override
from urllib.parse import urlsplit

from bast._net import is_safe_endpoint
from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast


_NOT_IN_A_URL: Final = re.compile(r"[\x00-\x20\x7f\"\\]")
"""Spaces, control characters, a quote or a backslash: some are dropped or read differently by a URL parser, but the
setting is sent out as it is written."""


class OAuthModule(Module):
    @override
    def check(self, settings: Settings) -> None:
        consent = settings.oauth_consent_url
        if consent is None or not consent.strip():
            raise ConfigurationError(
                "OAUTH_CONSENT_URL is not set: it is the page of your front end where a person approves an MCP client"
            )
        if not is_safe_endpoint(consent):
            raise ConfigurationError(
                "OAUTH_CONSENT_URL must be an https URL (http only to localhost): the request's id travels in it"
            )
        if _NOT_IN_A_URL.search(consent) or "#" in consent or "@" in urlsplit(consent).netloc:
            raise ConfigurationError(
                "OAUTH_CONSENT_URL must have no fragment, user name, space, quote or backslash: ?request=<key> is appended to it"
            )
        if not is_safe_endpoint(settings.app_url):
            raise ConfigurationError("APP_URL must be an https URL (http only to localhost) with oauth: tokens are issued from it")
        if urlsplit(settings.app_url.strip()).path.strip("/"):
            raise ConfigurationError("APP_URL must have no path with oauth: the well-known metadata is served at the root")
        if _NOT_IN_A_URL.search(settings.app_url) or any(mark in settings.app_url for mark in "?#@"):
            raise ConfigurationError("APP_URL must be only an origin with oauth, such as https://api.example.com: it is the issuer")

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.oauth import authorize, metadata, token
        from bast.oauth.step import OAuthTokenStep

        # Outside the action pipeline, as the MCP door is: OAuth and its discovery have fixed wire formats.
        hooks.routes = (*hooks.routes, *metadata.routes(app.settings), *authorize.routes(app.settings), *token.routes(app.settings))
        # First on the MCP door (installed after `mcp`), whatever its steps are: the personal token step, or
        # the app's own `mcp_caller_steps` with the organization rules after them. An issued token always works.
        inner = hooks.tool_callers if hooks.tool_callers is not None else hooks.callers
        hooks.tool_callers = (OAuthTokenStep(app.settings, inner=inner),)


MODULE: Final = OAuthModule(name="oauth", requires=("auth", "mcp"), packages=(("httpx", "oauth"),), imports=("bast.oauth",))
