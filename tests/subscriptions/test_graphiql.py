"""GraphiQL at GET /graphql (`GRAPHQL_IDE`) with subscriptions: the page is served, and it reaches the
subscription endpoint through the page's own URL. That a header-style `connection_init`, which is what GraphiQL
sends, is acked is tests/subscriptions/test_protocol.py::test_connection_init_with_graphiql_headers_is_acked."""

from bast.graphql import PATH
from bast.testing import TestClient
from tests.subscriptions.conftest import AppFactory


async def test_graphiql_is_served_and_derives_its_subscription_url_from_the_page(served: AppFactory) -> None:
    async with served(graphql_ide=True) as client:
        page = await client.rest.get(PATH, headers={"Accept": "text/html"})
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]
        # Strawberry's template turns the page's own URL into the ws one, so the subscription endpoint is /graphql.
        assert "subscriptionUrl = httpUrlToWeb" in page.text and "fetchURL" in page.text


async def test_graphiql_is_off_by_default(served: AppFactory) -> None:
    async with served() as client:
        assert (await client.rest.get(PATH, headers={"Accept": "text/html"})).status_code in (404, 405)


async def test_the_subscription_url_matches_the_served_websocket_path(served: AppFactory) -> None:
    from starlette.routing import WebSocketRoute

    async with served(graphql_ide=True) as client:
        assert PATH in [route.path for route in client.app.routes if isinstance(route, WebSocketRoute)]
        assert isinstance(client, TestClient)
