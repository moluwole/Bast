"""The bound on a GraphQL document's shape on the WebSocket door: a `subscribe` whose document is over
`GRAPHQL_MAX_TOKENS`, `GRAPHQL_MAX_SELECTIONS` or `GRAPHQL_MAX_OVERLAPS` is answered `error` (`bad_request`)
without being validated, and the connection is kept. The same check serves HTTP (tests/test_graphql_shape.py)."""

from typing import Any, Final

import pytest

from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.test_protocol import acked, hub_holders, pong, subscribe, until
from tests.support.crafted_documents import LARGE, crafted
from tests.support.validations import Validations

DOCUMENTS: Final = crafted("subscription { noteCreated { %s } }", "Note", "id")
CAP: Final = 8192  # GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES's default


@pytest.fixture
def validations(monkeypatch: pytest.MonkeyPatch) -> Validations:
    return Validations(monkeypatch)


def test_the_crafted_documents_fit_the_size_cap() -> None:
    """The size cap alone does not stop them: each is refused by its shape."""
    assert {name for name, query in DOCUMENTS.items() if len(query.encode()) > CAP} == LARGE


@pytest.mark.parametrize("name", sorted(DOCUMENTS))
async def test_a_crafted_document_is_refused_unvalidated(
    served: AppFactory, validations: Validations, name: str
) -> None:
    query = DOCUMENTS[name]
    cap = max(CAP, len(query.encode()))  # past the size cap: the shape is what refuses it
    async with served(graphql_max_subscription_document_bytes=cap) as client, acked(client) as ws:
        await subscribe(ws, "a", query)
        answer: dict[str, Any] = await ws.receive_json()
        assert answer["type"] == "error" and answer["id"] == "a", answer
        (error,) = answer["payload"]
        assert error["extensions"] == {"code": "bad_request"}
        if name == "token flood":
            assert "Document contains more than 3000 tokens" in error["message"]
        else:
            assert error["message"].startswith("This document has more than")
        await pong(ws)
        assert validations.seconds == []  # never validated
        assert not hub_holders("gql/model/notes/created")
        await subscribe(ws, "a")  # the connection and the id are kept
        await until(lambda: bool(hub_holders("gql/model/notes/created")))
        assert len(validations.seconds) == 1


async def test_documents_at_the_bounds_are_validated_quickly(served: AppFactory, validations: Validations) -> None:
    wide = "subscription { noteCreated { " + " ".join(f"x{i}: id" for i in range(997)) + " } }"  # 998, 2997 tokens
    repeated = "subscription { noteCreated { " + " ".join("x: id" for _ in range(63)) + " } }"  # 1953 pairs
    async with served(graphql_max_subscription_document_bytes=len(wide.encode())) as client, acked(client) as ws:
        for query in (wide, repeated):
            validations.seconds.clear()
            for id in ("a", "b", "c"):  # the best of three: a busy machine slows one run, not the cost
                await subscribe(ws, id, query)
            await until(lambda: len(validations.seconds) == 3)
            await pong(ws)  # nothing refused either: no `error` came before the pong
            assert hub_holders("gql/model/notes/created")
            assert min(validations.seconds) < 0.05, validations.seconds
            for id in ("a", "b", "c"):
                await ws.send_json({"id": id, "type": "complete"})
            await pong(ws)


@pytest.mark.parametrize("over", [True, False])
@pytest.mark.parametrize(("setting", "count"), [("graphql_max_tokens", 15), ("graphql_max_selections", 4),
                                                ("graphql_max_overlaps", 3)])
async def test_each_bound_follows_its_setting(served: AppFactory, setting: str, count: int, over: bool) -> None:
    query = "subscription { noteCreated { x: id x: id x: id } }"  # 15 tokens, 4 selections, 3 pairs
    async with served(**{setting: count - 1 if over else count}) as client, acked(client) as ws:
        await subscribe(ws, "a", query)
        if over:
            answer = await ws.receive_json()
            assert answer["type"] == "error" and answer["payload"][0]["extensions"] == {"code": "bad_request"}
        else:
            await until(lambda: bool(hub_holders("gql/model/notes/created")))


async def test_a_refused_shape_still_spends_its_subscribe(served: AppFactory) -> None:
    """The pace is taken first: a client sending documents over the bounds is slowed as any other."""
    over = DOCUMENTS["263 fragments of one alias"]
    async with served() as client, acked(client) as ws:
        for index in range(20):  # the burst
            await subscribe(ws, f"s{index}", over)
            answer = await ws.receive_json()
            assert answer["type"] == "error" and answer["payload"][0]["extensions"] == {"code": "bad_request"}
        await subscribe(ws, "late", over)
        answer = await ws.receive_json()
        assert answer["type"] == "error" and answer["payload"][0]["extensions"] == {"code": "rate_limited"}
