"""On the GraphQL WebSocket too, a value GraphQL refuses is never repeated (17tnw2bu3tv): the `error` frame names
where it came and the rule, as over HTTP."""

import logging
from typing import Any

import pytest

from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.support import graphql, team

MARKER = "hunter2SECRET"


@pytest.mark.parametrize(
    ("document", "variables", "message"),
    [
        (
            "subscription($x: Boolean!) { orderCreated { id @include(if: $x) } }",
            {"x": MARKER},
            "Variable '$x': a Boolean is true or false",
        ),
        (
            f'subscription {{ orderCreated {{ id @include(if: "{MARKER}") }} }}',
            {},
            "Argument 'if': a Boolean is true or false",
        ),
    ],
)
async def test_a_refused_value_is_not_repeated_on_the_socket(
    shop: AppFactory, caplog: pytest.LogCaptureFixture, document: str, variables: dict[str, Any], message: str
) -> None:
    async with shop() as client:
        _, buyer, _ = await team(client)
        with caplog.at_level(logging.DEBUG):
            async with graphql(client, buyer) as socket:
                id = await socket.subscribe(document, **variables)
                answer = await socket.frame()
        assert answer["type"] == "error" and answer["id"] == id, answer
        assert [(error["message"], error["extensions"]["code"]) for error in answer["payload"]] == [(message, "bad_request")]
        assert MARKER not in str(answer)
        assert MARKER not in caplog.text
