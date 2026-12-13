"""A `subscribe` whose document has a syntax error is parsed once, as over HTTP (tests/test_graphql_single_parse.py):
the WebSocket's subscriptions share the schema, and so `ShapeLimiter`."""

from typing import Any, Final

import pytest
from graphql import GraphQLSyntaxError, parse

from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.test_protocol import acked, pong, subscribe
from tests.support.parse_spy import spy_on_parses

CAP: Final = 8192  # GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES's default
HEAD: Final = 'subscription { noteCreated(text: """'
LATE: Final = HEAD + "x" * (CAP - len(HEAD) - len('""") ')) + '""") '  # the end where a name is expected


@pytest.mark.parametrize("query", ["subscription { noteCreated { id }", LATE], ids=["short", "at the cap"])
async def test_a_syntax_error_is_parsed_once(served: AppFactory, monkeypatch: pytest.MonkeyPatch, query: str) -> None:
    with pytest.raises(GraphQLSyntaxError) as raised:
        parse(query, max_tokens=1000)
    expected = raised.value.formatted
    async with served() as client, acked(client) as ws:
        parses = spy_on_parses(monkeypatch)
        await subscribe(ws, "a", query)
        answer: dict[str, Any] = await ws.receive_json()
        assert answer["type"] == "error" and answer["id"] == "a", answer
        (error,) = answer["payload"]
        assert {key: error[key] for key in ("message", "locations")} == expected
        await pong(ws)  # the connection is kept
    assert parses == [query]
