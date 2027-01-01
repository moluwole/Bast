"""The `oauth` feature: needs `auth` and `mcp`, refuses unsafe URLs at startup, and adds nothing when off."""

import pytest

from bast import Bast, Settings
from bast.errors import ConfigurationError
from bast.models import registry
from bast.modules import FEATURES, resolve

ON = ("database", "auth", "mcp", "oauth")


def _on(settings: Settings, **changes: object) -> Settings:
    values: dict[str, object] = {"oauth_consent_url": "https://app.example.com/connect", **changes}
    return settings.model_copy(update=values)


def test_oauth_is_a_feature_after_mcp() -> None:
    assert FEATURES.index("oauth") == FEATURES.index("mcp") + 1


def test_oauth_needs_auth_and_mcp(settings: Settings) -> None:
    with pytest.raises(ConfigurationError) as info:
        resolve(("database", "oauth"), _on(settings))
    assert "'oauth' needs 'auth'" in str(info.value)
    with pytest.raises(ConfigurationError, match="'oauth' needs 'mcp'"):
        resolve(("database", "auth", "oauth"), _on(settings))


def test_consent_url_required(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="OAUTH_CONSENT_URL"):
        resolve(ON, _on(settings, oauth_consent_url=None))


@pytest.mark.parametrize(
    ("url", "accepted"),
    [
        ("http://example.com/connect", False),
        ("https://app.example.com/connect", True),
        ("http://localhost:3000/connect", True),
        ("https://app.example.com/connect?lang=en", True),
        ("https://app.example.com/#/connect", False),
        ("https://app.example.com/connect#", False),
        ("https://user:pw@app.example.com/connect", False),
        (" https://app.example.com/connect", False),
        ("https://app.example.com/connect\n", False),
        ("https://app.example.com/con nect", False),
        ("https://app.example\\.evil.example/connect", False),
        ('https://app.exa"mple/connect', False),
    ],
)
def test_consent_url_must_be_safe(settings: Settings, url: str, accepted: bool) -> None:
    changed = _on(settings, oauth_consent_url=url)
    if accepted:
        assert resolve(ON, changed) == frozenset(ON)
    else:
        with pytest.raises(ConfigurationError, match="OAUTH_CONSENT_URL"):
            resolve(ON, changed)


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("http://example.com", "APP_URL"),
        ("https://api.example.com/v1", "APP_URL must have no path with oauth"),
        ("https://api.example.com", None),
        ("https://api.example.com/", None),
        ("https://api.example.com?x=1", "APP_URL must be only an origin with oauth"),
        ("https://api.example.com?", "APP_URL must be only an origin with oauth"),
        ("https://api.example.com#f", "APP_URL must be only an origin with oauth"),
        ("https://user:pw@api.example.com", "APP_URL must be only an origin with oauth"),
        (" https://api.example.com", "APP_URL must be only an origin with oauth"),
        ("https://api.example\\x", "APP_URL must be only an origin with oauth"),
        ("https://api.example.com ", "APP_URL must be only an origin with oauth"),
        ("http://127.0.0.1:8000", None),
    ],
)
def test_app_url_must_be_safe_and_pathless(settings: Settings, url: str, message: str | None) -> None:
    changed = _on(settings, app_url=url)
    if message is None:
        assert resolve(ON, changed) == frozenset(ON)
    else:
        with pytest.raises(ConfigurationError, match=message):
            resolve(ON, changed)


def test_issuer_and_resource(settings: Settings) -> None:
    from bast.oauth import issuer, resource

    changed = _on(settings, app_url="https://api.example.com/")
    assert issuer(changed) == "https://api.example.com"
    assert resource(changed) == "https://api.example.com/mcp"


def test_feature_off_adds_nothing(settings: Settings, fresh_process: None) -> None:
    app = Bast(features=("database", "auth", "mcp"), settings=settings)
    paths = [getattr(route, "path", "") for route in app.routes]
    assert not [p for p in paths if p.startswith(("/oauth", "/.well-known"))]
    assert not [name for name in registry.metadata.tables if name.startswith("bast_oauth_")]


def test_lifetimes_are_seconds() -> None:
    from bast import oauth

    assert (oauth.ACCESS_TOKEN_TTL, oauth.REFRESH_TOKEN_TTL, oauth.REQUEST_TTL, oauth.CODE_TTL) == (3600, 2_592_000, 600, 60)
