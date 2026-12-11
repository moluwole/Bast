"""GraphiQL at GET /graphql (`GRAPHQL_IDE`) with subscriptions: the page is served, and it reaches the
subscription endpoint through the page's own URL. That a header-style `connection_init`, which is what GraphiQL
sends, is acked is tests/subscriptions/test_protocol.py::test_connection_init_with_graphiql_headers_is_acked."""

import re

import pytest

from bast.errors import ConfigurationError
from bast.graphql import PATH, _headers_not_kept  # pyright: ignore[reportPrivateUsage]
from tests.subscriptions.conftest import AppFactory


async def test_graphiql_is_served_and_derives_its_subscription_url_from_the_page(served: AppFactory) -> None:
    async with served(graphql_ide=True) as client:
        page = await client.rest.get(PATH, headers={"Accept": "text/html"})
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]
        # Strawberry's template turns the page's own URL into the ws one, so the subscription endpoint is /graphql.
        assert "subscriptionUrl = httpUrlToWeb" in page.text and "fetchURL" in page.text


async def test_graphiql_keeps_the_headers_editor_out_of_local_storage(served: AppFactory) -> None:
    """The headers editor holds the credential (`Authorization`, `X-API-Key`). The page Bast serves tells GraphiQL
    not to persist it (Strawberry's template says `true`, which writes it to `localStorage`), and hands GraphiQL a
    storage that drops the headers it writes with each query in its history and favourites. A Strawberry upgrade
    that changes either line fails here rather than keeping the credential again."""
    async with served(graphql_ide=True) as client:
        text = (await client.rest.get(PATH, headers={"Accept": "text/html"})).text
    assert re.findall(r"shouldPersistHeaders\s*:\s*(\w+)", text) == ["false"]
    assert re.findall(r"\bstorage\s*:\s*([^,\n]+)", text) == ["bastStorageWithoutHeaders()"]
    # Defined in <head>, before GraphiQL's script runs; it rewrites the history and favourites keys only.
    head = text.split("</head>")[0]
    assert "function bastStorageWithoutHeaders()" in head
    assert '/^graphiql:(queries|favorites)$/' in head and 'name === "headers" ? undefined' in head
    # The subscription URL is built from the page's URL alone: no header or credential text goes into it.
    assert 'const fetchURL = window.location.href.split("?")[0];' in text
    assert "const subscriptionUrl = httpUrlToWebSockeUrl(fetchURL);" in text


async def test_graphiql_is_off_by_default(served: AppFactory) -> None:
    async with served() as client:
        assert (await client.rest.get(PATH, headers={"Accept": "text/html"})).status_code == 405


async def test_the_websocket_the_page_derives_is_the_page_path(served: AppFactory) -> None:
    """The page turns its own URL (`http://host/graphql`) into the ws one; opening that path as the page would
    speaks the protocol."""
    from bast.testing.websocket import connect_graphql

    async with served(graphql_ide=True) as client:
        page_url = str(client.rest.base_url).rstrip("/") + PATH
        derived = "ws" + page_url.removeprefix("http")  # httpUrlToWebSocketUrl: http -> ws, https -> wss
        assert derived.endswith(PATH)
        async with connect_graphql(client.app, "/" + derived.split("/", 3)[3]) as socket:
            assert socket.subprotocol == "graphql-transport-ws"
            ack = await socket.init({})
        assert isinstance(ack, dict) and ack["type"] == "connection_ack"


@pytest.mark.parametrize(
    "template",
    [
        "<html><head></head><body>GraphiQL</body></html>",  # the props line gone
        "<html><body>shouldPersistHeaders: true,</body></html>",  # no </head> to put the storage in
        "<head></head>shouldPersistHeaders: true, shouldPersistHeaders: true,",  # more than one GraphiQL
    ],
)
def test_a_graphiql_page_bast_cannot_change_is_refused(template: str) -> None:
    """A Strawberry upgrade whose GraphiQL page Bast cannot rewrite is a `ConfigurationError` (raised when the
    app is built, with `GRAPHQL_IDE` on), not a page that keeps the credential in `localStorage`."""
    with pytest.raises(ConfigurationError, match="GRAPHQL_IDE=false"):
        _headers_not_kept(template)
