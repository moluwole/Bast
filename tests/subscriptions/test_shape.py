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
    """The size cap alone does not stop them: each is refused by its tokens or its shape."""
    assert {name for name, query in DOCUMENTS.items() if len(query.encode()) > CAP} == LARGE


TOKENS_RAISED: Final = 100_000
"""`GRAPHQL_MAX_TOKENS` raised past every crafted document, to show the walk refuses those the parser now does."""


@pytest.mark.parametrize(
    ("name", "tokens"),
    [(name, None) for name in sorted(DOCUMENTS)]
    + [(name, TOKENS_RAISED) for name in sorted(DOCUMENTS) if name != "token flood"],
)
async def test_a_crafted_document_is_refused_unvalidated(
    served: AppFactory, validations: Validations, name: str, tokens: int | None
) -> None:
    """At the defaults most crafted documents are over the token cap; with it raised, the walk refuses them."""
    query = DOCUMENTS[name]
    cap = max(CAP, len(query.encode()))  # past the size cap: the shape is what refuses it
    settings: dict[str, int] = {} if tokens is None else {"graphql_max_tokens": tokens}
    async with served(graphql_max_subscription_document_bytes=cap, **settings) as client, acked(client) as ws:
        await subscribe(ws, "a", query)
        answer: dict[str, Any] = await ws.receive_json()
        assert answer["type"] == "error" and answer["id"] == "a", answer
        (error,) = answer["payload"]
        assert error["extensions"] == {"code": "bad_request"}
        if name == "token flood":
            assert "Document contains more than 1000 tokens" in error["message"]
        elif tokens is None:
            assert error["message"].startswith("This document has more than") or (
                "more than 1000 tokens" in error["message"]
            ), error
        else:
            assert error["message"].startswith("This document has more than"), error
        await pong(ws)
        assert validations.seconds == []  # never validated
        assert not hub_holders("gql/model/notes/created")
        await subscribe(ws, "a")  # the connection and the id are kept
        await until(lambda: bool(hub_holders("gql/model/notes/created")))
        assert len(validations.seconds) == 1


@pytest.mark.serial  # times validation against a bound: run it with the CPU to itself
async def test_documents_at_the_bounds_are_validated_quickly(served: AppFactory, validations: Validations) -> None:
    wide = "subscription { noteCreated { " + " ".join(f"x{i}: id" for i in range(330)) + " } }"  # 996 tokens
    repeated = "subscription { noteCreated { " + " ".join("x: id" for _ in range(45)) + " } }"  # 990 pairs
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


async def test_a_document_of_many_errors_is_validated_quickly(served: AppFactory, validations: Validations) -> None:
    """Up to 100 errors, each located in the document: newlines are not tokens, so an 8 KiB document has 6500 lines
    (over the default `GRAPHQL_MAX_DOCUMENT_LINES`, raised here to show the locating itself is quick)."""
    padded = "subscription { noteCreated { " + "\n" * 6500 + " ".join(f"n{i}" for i in range(110)) + " } }"
    async with served(graphql_max_document_lines=8192) as client, acked(client) as ws:
        for id in ("a", "b", "c"):  # the best of three
            await subscribe(ws, id, padded)
            answer = await ws.receive_json()
            assert answer["type"] == "error" and "Cannot query field" in answer["payload"][0]["message"]
            assert answer["payload"][0]["locations"][0]["line"] == 6501
    assert len(validations.seconds) == 3
    assert min(validations.seconds) < 0.05, validations.seconds


async def test_a_document_of_errors_at_two_nodes_is_validated_quickly(
    served: AppFactory, validations: Validations
) -> None:
    """A name defined twice is an error at both definitions: graphql-core's `get_locations` places it. The
    subscription is named: a document of several operations without `operationName` is refused unvalidated."""
    padded = "\n" * 6000 + " ".join("subscription Q { noteCreated { id } }" for _ in range(50))
    async with served(graphql_max_document_lines=8192) as client, acked(client) as ws:
        for id in ("a", "b", "c"):  # the best of three
            await ws.send_json({"id": id, "type": "subscribe", "payload": {"query": padded, "operationName": "Q"}})
            answer = await ws.receive_json()
            assert answer["type"] == "error" and "only one operation named 'Q'" in answer["payload"][0]["message"]
            assert answer["payload"][0]["locations"][0]["line"] == 6001
    assert len(validations.seconds) == 3
    assert min(validations.seconds) < 0.05, validations.seconds


@pytest.mark.parametrize("over", [True, False])
@pytest.mark.parametrize(("setting", "count"), [("graphql_max_tokens", 15), ("graphql_max_selections", 8),
                                                ("graphql_max_overlaps", 3)])
async def test_each_bound_follows_its_setting(served: AppFactory, setting: str, count: int, over: bool) -> None:
    query = "subscription { noteCreated { x: id x: id x: id } }"  # 15 tokens, 4 + 4 selections (the operation counts 4), 3 pairs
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
        for index in range(40):  # twice the burst, sent before any answer is read
            await subscribe(ws, f"s{index}", over)
        codes = [(await ws.receive_json())["payload"][0]["extensions"]["code"] for _ in range(40)]
    # Were refused documents free, all 40 would be bad_request; the pace answers the ones past the burst. (Not in
    # order: the pace answers at once, a shape refusal from the subscription's own task.)
    assert set(codes) == {"bad_request", "rate_limited"}
    assert codes.count("bad_request") >= 20
