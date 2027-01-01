"""Which operation a `subscribe` on the GraphQL WebSocket runs: a document defining more than one operation must
say which one in `operationName`. Without it the subscription is answered `error` (`bad_request`) before any
operation is chosen: no subscribe check, no policy, nothing held in the Hub; the connection and the id are kept.
The HTTP door refuses it the same way (tests/test_graphql_operation_name.py). /realtime takes channels, not
GraphQL documents: there is no operation to choose there."""

from typing import Any, Final

import pytest

from bast import policies
from bast.testing.websocket import TestWebSocket
from tests.subscriptions.conftest import AppFactory
from tests.support.validations import Validations
from tests.subscriptions.test_protocol import acked, hub_holders, pong, until

MESSAGE: Final = "This document has more than one operation: `operationName` must name the one to run"
NOTES: Final = "subscription A { noteCreated { id } }"
ALERTS: Final = "subscription B { alertRaised }"
HELD: Final = ("gql/model/notes/created", "gql/event/alert.raised")


async def subscribe(ws: TestWebSocket, id: str, query: str, **payload: Any) -> None:
    await ws.send_json({"id": id, "type": "subscribe", "payload": {"query": query, **payload}})


@pytest.fixture
def validations(monkeypatch: pytest.MonkeyPatch) -> Validations:
    return Validations(monkeypatch)


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every policy checked from now on."""
    seen: list[str] = []
    original = policies.check

    async def checked(policy: str, *args: Any, **kwargs: Any) -> Any:
        seen.append(policy)
        return await original(policy, *args, **kwargs)

    monkeypatch.setattr(policies, "check", checked)
    return seen


@pytest.mark.parametrize(
    "document",
    [
        f"{NOTES} {ALERTS}",
        f"{ALERTS} {NOTES}",
        f"{NOTES} query Q {{ __typename }}",
        f"query Q {{ __typename }} {NOTES}",
        f"{NOTES} {{ __typename }}",
    ],
)
@pytest.mark.parametrize("payload", [{}, {"operationName": None}], ids=["absent", "null"])
async def test_more_than_one_operation_without_operation_name_is_refused_and_nothing_runs(
    served: AppFactory, checks: list[str], validations: Validations, document: str, payload: dict[str, Any]
) -> None:
    async with served() as client, acked(client) as ws:
        checks.clear()
        await subscribe(ws, "a", document, **payload)
        answer = await ws.receive_json()
        assert answer == {
            "id": "a",
            "type": "error",
            "payload": [{"message": MESSAGE, "extensions": {"code": "bad_request"}}],
        }, answer
        await pong(ws)
        assert checks == []
        assert validations.seconds == []
        assert not any(hub_holders(key) for key in HELD)
        await subscribe(ws, "a", NOTES)  # the connection and the id are kept
        await until(lambda: bool(hub_holders("gql/model/notes/created")))


@pytest.mark.parametrize(("name", "held", "other"), [("A", HELD[0], HELD[1]), ("B", HELD[1], HELD[0])])
async def test_operation_name_picks_the_subscription_that_runs(
    served: AppFactory, name: str, held: str, other: str
) -> None:
    async with served() as client, acked(client) as ws:
        await subscribe(ws, "a", f"{NOTES} {ALERTS}", operationName=name)
        await until(lambda: bool(hub_holders(held)))
        await pong(ws)
        assert not hub_holders(other)


async def test_one_named_subscription_runs_without_operation_name(served: AppFactory) -> None:
    async with served() as client, acked(client) as ws:
        await subscribe(ws, "a", NOTES)
        await until(lambda: bool(hub_holders("gql/model/notes/created")))
