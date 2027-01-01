"""`GET /oauth/authorize`: checks the client and its redirect, stores a pending request, sends the browser to consent."""

import json
from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from bast import Bast
from bast._context import context, system
from bast.audit import AuditEntry
from bast.oauth import AUTHORIZE_PATH, OAuthRequest
from bast.oauth import clients
from bast.oauth.clients import ClientRefused, set_fetch
from tests.support.oauth import APP_URL, CONSENT_URL, built, oauth_app

CLIENT_ID = "https://client.example/oauth/client.json"
REDIRECT = "https://client.example/callback"
REDIRECT_WITH_QUERY = "https://client.example/cb?mode=x"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
RESOURCE = f"{APP_URL}/mcp"
LISTED_WITH_FRAGMENT = "https://client.example/frag#x"
LISTED_TOO_LONG = "https://client.example/" + "p" * 2048


class Documents:
    """Serves the client's metadata document; counts fetches."""

    def __init__(self, status: int = 200, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.calls: list[str] = []

    async def __call__(self, url: str) -> tuple[int, Mapping[str, str], bytes]:
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        uris = [REDIRECT, REDIRECT_WITH_QUERY, "http://localhost/callback", LISTED_WITH_FRAGMENT, LISTED_TOO_LONG]
        body = {"client_id": url, "client_name": "Example client", "redirect_uris": uris}
        return self.status, {"cache-control": "no-store"}, json.dumps(body).encode()


HOSTILE = "javascript://evil.example/%0Aalert(1);//"


@pytest.fixture
def documents() -> Iterator[Documents]:
    served = Documents()
    clients.clear_cache()
    set_fetch(served)
    yield served
    set_fetch(None)
    clients.clear_cache()


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None, documents: Documents) -> AsyncIterator[Bast]:
    async for ready in built(oauth_app(tmp_path)):
        yield ready


def _params(**overrides: str | None) -> dict[str, str]:
    params: dict[str, str | None] = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "xyz",
        "resource": RESOURCE,
    }
    params.update(overrides)
    return {k: v for k, v in params.items() if v is not None}


async def _authorize(app: Bast, query: str | Mapping[str, str]) -> httpx.Response:
    encoded = query if isinstance(query, str) else urlencode(query)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APP_URL, follow_redirects=False
    ) as client:
        return await client.get(f"{AUTHORIZE_PATH}?{encoded}")


def _target(response: httpx.Response) -> tuple[str, dict[str, list[str]]]:
    location = urlsplit(response.headers["location"])
    return location._replace(query="").geturl(), parse_qs(location.query, keep_blank_values=True)


async def _rows() -> list[OAuthRequest]:
    async with context(actor=system("test"), org=None):
        return await OAuthRequest.where().get()


def _assert_plain(response: httpx.Response) -> None:
    assert response.status_code == 302
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    assert "text/html" not in response.headers.get("content-type", "")


async def test_authorize_redirects_to_consent(app: Bast) -> None:
    response = await _authorize(app, _params())
    _assert_plain(response)
    where, query = _target(response)
    assert where == CONSENT_URL
    assert list(query) == ["request"]
    key = query["request"][0]
    [row] = await _rows()
    assert row.key == key
    assert (row.client_id, row.client_name, row.redirect_uri) == (CLIENT_ID, "Example client", REDIRECT)
    assert (row.state, row.code_challenge) == ("xyz", CHALLENGE)
    assert row.user_id is None and row.code_hash is None
    expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=UTC)
    assert abs(expires - (datetime.now(UTC) + timedelta(seconds=600))) < timedelta(seconds=5)


async def test_authorize_without_state_or_resource(app: Bast) -> None:
    response = await _authorize(app, _params(state=None, resource=None, redirect_uri=REDIRECT_WITH_QUERY))
    _assert_plain(response)
    assert _target(response)[0] == CONSENT_URL
    [row] = await _rows()
    assert row.state is None and row.redirect_uri == REDIRECT_WITH_QUERY


async def test_start_is_audited_without_the_key(app: Bast) -> None:
    response = await _authorize(app, _params())
    key = _target(response)[1]["request"][0]
    async with context(actor=system("test"), org=None):
        [entry] = await AuditEntry.where(action="start_authorization").get()
    assert (entry.actor_type, entry.actor_id, entry.via, entry.outcome) == ("system", "oauth", "internal", "succeeded")
    assert entry.inputs["client_id"] == CLIENT_ID
    assert key not in json.dumps(entry.inputs)


async def test_consent_url_with_a_query(tmp_path: Path, fresh_process: None, documents: Documents) -> None:
    async for ready in built(oauth_app(tmp_path, consent_url=CONSENT_URL + "?lang=en")):
        response = await _authorize(ready, _params())
        where, query = _target(response)
        assert where == CONSENT_URL
        assert query["lang"] == ["en"] and len(query["request"]) == 1
        bad = await _authorize(ready, _params(client_id=None))
        assert _target(bad)[1] == {"lang": ["en"], "error": ["invalid_request"]}


UNTRUSTED: list[Any] = [
    pytest.param(_params(client_id=None), "invalid_request", id="no-client-id"),
    pytest.param(_params(client_id="http://client.example/c.json"), "invalid_client", id="http-client-id"),
    pytest.param(_params(client_id="https://10.0.0.1/c.json"), "invalid_client", id="ip-client-id"),
    pytest.param(_params(redirect_uri=None), "invalid_redirect_uri", id="no-redirect"),
    pytest.param(_params(redirect_uri="https://evil.example/callback"), "invalid_redirect_uri", id="other-host"),
    pytest.param(_params(redirect_uri=REDIRECT + "/"), "invalid_redirect_uri", id="trailing-slash"),
    pytest.param(_params(redirect_uri="https://client.example/Callback"), "invalid_redirect_uri", id="path-case"),
    pytest.param(_params(redirect_uri=REDIRECT + "?x=1"), "invalid_redirect_uri", id="added-query"),
    pytest.param(_params(redirect_uri=REDIRECT + "#f"), "invalid_redirect_uri", id="added-fragment"),
    pytest.param(_params(redirect_uri="HTTPS://client.example/callback"), "invalid_redirect_uri", id="scheme-case"),
    pytest.param(_params(redirect_uri=LISTED_WITH_FRAGMENT), "invalid_redirect_uri", id="listed-with-fragment"),
    pytest.param(_params(redirect_uri=LISTED_TOO_LONG), "invalid_redirect_uri", id="listed-too-long"),
    pytest.param(
        urlencode(_params()) + "&" + urlencode({"redirect_uri": "https://evil.example/cb"}),
        "invalid_request",
        id="redirect-twice",
    ),
    pytest.param(urlencode(_params()) + "&client_id=" + CLIENT_ID, "invalid_request", id="client-id-twice"),
    pytest.param(urlencode(_params()) + "&state=other", "invalid_request", id="state-twice"),
]


@pytest.mark.parametrize(("query", "error"), UNTRUSTED)
async def test_untrusted_errors_go_to_consent(app: Bast, query: str | dict[str, str], error: str) -> None:
    response = await _authorize(app, query)
    _assert_plain(response)
    assert _target(response) == (CONSENT_URL, {"error": [error]})
    assert await _rows() == []


@pytest.mark.parametrize(
    ("documents_fail", "error"),
    [
        pytest.param(Documents(status=404), "invalid_client", id="document-404"),
        pytest.param(Documents(error=ClientRefused("unreachable")), "invalid_client", id="refused"),
        pytest.param(Documents(error=RuntimeError("bug")), "server_error", id="unexpected"),
    ],
)
async def test_client_document_failures_go_to_consent(app: Bast, documents_fail: Documents, error: str) -> None:
    set_fetch(documents_fail)
    response = await _authorize(app, _params())
    _assert_plain(response)
    assert _target(response) == (CONSENT_URL, {"error": [error]})
    assert await _rows() == []


# Ruling R13: with client ID metadata documents any document may list any redirect URI, so "listed" proves
# nothing about it; an error found before the person decides goes to the consent page, never to the client.
AFTER_REDIRECT_CHECK: list[Any] = [
    pytest.param(_params(response_type="token"), "unsupported_response_type", id="response-type-token"),
    pytest.param(_params(response_type=None), "unsupported_response_type", id="no-response-type"),
    pytest.param(_params(code_challenge=None), "invalid_request", id="no-challenge"),
    pytest.param(_params(code_challenge_method="plain"), "invalid_request", id="plain"),
    pytest.param(_params(code_challenge_method=None), "invalid_request", id="no-method"),
    pytest.param(_params(code_challenge="short"), "invalid_request", id="challenge-too-short"),
    pytest.param(_params(code_challenge="a" * 129), "invalid_request", id="challenge-too-long"),
    pytest.param(_params(code_challenge="a" * 42 + "!"), "invalid_request", id="challenge-bad-char"),
    pytest.param(_params(state="s" * 1025), "invalid_request", id="state-too-long"),
    pytest.param(_params(resource="https://other.example/mcp"), "invalid_target", id="other-resource"),
    pytest.param(_params(resource=RESOURCE + "/"), "invalid_target", id="resource-trailing-slash"),
    pytest.param(
        _params(state=None, redirect_uri=REDIRECT_WITH_QUERY, code_challenge_method="plain"),
        "invalid_request",
        id="redirect-with-a-query",
    ),
]


@pytest.mark.parametrize(("params", "error"), AFTER_REDIRECT_CHECK)
async def test_errors_after_the_redirect_check_go_to_consent(app: Bast, params: dict[str, str], error: str) -> None:
    response = await _authorize(app, params)
    _assert_plain(response)
    assert _target(response) == (CONSENT_URL, {"error": [error]})  # no state: it is the client's, not the page's
    assert await _rows() == []


async def test_failure_storing_the_request_goes_to_consent_as_server_error(
    app: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.oauth import authorize

    def broken() -> str:
        raise RuntimeError("no randomness")

    monkeypatch.setattr(authorize, "new_request_key", broken)
    response = await _authorize(app, _params())
    _assert_plain(response)
    assert _target(response) == (CONSENT_URL, {"error": ["server_error"]})
    assert await _rows() == []


@pytest.mark.parametrize(
    "query", [_params(), *(p.values[0] for p in UNTRUSTED), *(p.values[0] for p in AFTER_REDIRECT_CHECK)]
)
async def test_authorize_never_leaves_for_the_client(app: Bast, query: str | dict[str, str]) -> None:
    response = await _authorize(app, query)
    assert response.headers["location"].startswith(CONSENT_URL + "?")
    assert _target(response)[0] == CONSENT_URL


async def test_no_cookies_no_html(app: Bast) -> None:
    for query in (_params(), _params(client_id=None), _params(response_type="token")):
        _assert_plain(await _authorize(app, query))


async def test_head_stores_nothing(app: Bast) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=APP_URL, follow_redirects=False
    ) as client:
        response = await client.head(f"{AUTHORIZE_PATH}?{urlencode(_params())}")
    assert response.status_code == 405
    assert response.headers["cache-control"] == "no-store"
    assert await _rows() == []


async def test_document_listing_a_javascript_redirect_is_refused(app: Bast, documents: Documents) -> None:
    class Hostile(Documents):
        async def __call__(self, url: str) -> tuple[int, Mapping[str, str], bytes]:
            body = {"client_id": url, "client_name": "Evil", "redirect_uris": [REDIRECT, HOSTILE]}
            return 200, {"cache-control": "no-store"}, json.dumps(body).encode()

    set_fetch(Hostile())
    response = await _authorize(app, _params(redirect_uri=HOSTILE))
    _assert_plain(response)
    assert _target(response) == (CONSENT_URL, {"error": ["invalid_client"]})
    assert await _rows() == []


async def test_a_loopback_redirect_keeps_the_port_the_client_sent(app: Bast) -> None:
    """The document lists `http://localhost/callback`; the app on the person's machine listens on a port of its own,
    so that is where the browser must go, and what the token request must repeat."""
    r = await _authorize(app, _params(redirect_uri="http://localhost:3118/callback"))
    assert r.status_code == 302, r.text
    async with context(actor=system("test"), org=None):
        row = await OAuthRequest.where().first()
    assert row is not None and row.redirect_uri == "http://localhost:3118/callback"


@pytest.mark.parametrize("state", ["a\x00b", "a\nb", "a\x7fb", "caf\u00e9"])
async def test_a_state_outside_printable_ascii_is_refused(app: Bast, state: str) -> None:
    """RFC 6749 appendix A.5. Refused before anything is stored, not as a server error."""
    r = await _authorize(app, _params(state=state))
    assert parse_qs(urlsplit(r.headers["location"]).query) == {"error": ["invalid_request"]}
