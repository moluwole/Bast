"""The cap on a GraphQL document's lines (`GRAPHQL_MAX_DOCUMENT_LINES`) on the WebSocket door: a `subscribe` whose
document is over it is answered `error` (`bad_request`) unparsed, and the connection is kept. The cap and how lines
are counted are HTTP's (tests/test_graphql_lines.py)."""

import logging
import time
from typing import Any, Final

import pytest

from bast.realtime.graphql_ws import GraphQLConnection
from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.test_protocol import acked, count_subscribe_calls, hub_holders, pong, subscribe, until
from tests.support.parse_spy import spy_on_parses

CAP_BYTES: Final = 8192  # GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES's default
HEAD: Final = 'subscription { noteCreated(text: """'
TAILS: Final = {"valid": '""") { id } }', "late error": '""") '}  # the latter ends where a name is expected
MESSAGE: Final = "A GraphQL document may have at most {} lines"


def filled(fill: str, tail: str) -> str:
    """A document of exactly `CAP_BYTES` whose block string is `fill` over and over."""
    room = CAP_BYTES - len(HEAD) - len(tail)
    return HEAD + fill * (room // len(fill)) + "x" * (room % len(fill)) + tail


# 8 KiB holds more than 5000 lines only of one-character breaks: 4096 or so of `\r\n` are let through.
LINE_HEAVY: Final = {
    f"{name}, {kind}": filled(fill, tail) for name, fill in (("LF", "\n"), ("CR", "\r")) for kind, tail in TAILS.items()
}


@pytest.mark.parametrize("name", sorted(LINE_HEAVY))
async def test_a_line_heavy_subscribe_is_refused_unparsed(
    served: AppFactory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    async with served() as client, acked(client) as ws:
        parses, given = spy_on_parses(monkeypatch), count_subscribe_calls(monkeypatch)
        with caplog.at_level(logging.DEBUG, logger="bast"):
            await subscribe(ws, "a", LINE_HEAVY[name])
            answer: dict[str, Any] = await ws.receive_json()
        error = {"message": MESSAGE.format(5000), "extensions": {"code": "bad_request"}}
        assert answer == {"id": "a", "type": "error", "payload": [error]}
        await pong(ws)
        assert parses == [] and given == []  # the schema, and so any extension's hook, never sees it
        assert "noteCreated" not in caplog.text
        assert not hub_holders("gql/model/notes/created")
        await subscribe(ws, "a")  # the connection and the id are kept
        await until(lambda: bool(hub_holders("gql/model/notes/created")))


FOUR_LINES: Final = "subscription {\r\n noteCreated {\r id\n } }"


async def test_a_document_over_the_setting_is_refused(served: AppFactory) -> None:
    async with served(graphql_max_document_lines=3) as client, acked(client) as ws:
        await subscribe(ws, "a", FOUR_LINES)
        answer = await ws.receive_json()
        assert answer["type"] == "error" and answer["payload"][0]["message"] == MESSAGE.format(3)


async def test_a_document_at_the_setting_is_served(served: AppFactory) -> None:
    async with served(graphql_max_document_lines=4) as client, acked(client) as ws:
        await subscribe(ws, "a", FOUR_LINES)
        await until(lambda: bool(hub_holders("gql/model/notes/created")))


async def test_a_document_over_both_caps_is_answered_the_byte_cap(served: AppFactory) -> None:
    async with (
        served(graphql_max_subscription_document_bytes=10, graphql_max_document_lines=1) as client,
        acked(client) as ws,
    ):
        await subscribe(ws, "a", FOUR_LINES)
        answer = await ws.receive_json()
    assert answer["payload"][0]["message"] == "A subscription document may be at most 10 bytes"


async def test_a_refused_subscribe_spends_a_token(served: AppFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """As one over the byte cap does, so a client cannot send refused documents faster than the subscribe pace."""
    left = [True, True, False]

    def take(_connection: GraphQLConnection) -> bool:
        return left.pop(0)

    monkeypatch.setattr(GraphQLConnection, "_take_subscribe_token", take)
    async with served(graphql_max_document_lines=1) as client, acked(client) as ws:
        codes: list[str] = []
        for id in ("a", "b", "c"):
            await subscribe(ws, id, "subscription {\n noteCreated { id } }")
            codes.append((await ws.receive_json())["payload"][0]["extensions"]["code"])
    assert codes == ["bad_request", "bad_request", "rate_limited"]


BEST_OF: Final = 10
"""Timed subscribes per document. The best is kept: a busy machine slows a run, not the cost."""


@pytest.mark.serial  # measures loop time: run it with the CPU to itself
@pytest.mark.parametrize("kind", sorted(TAILS))
@pytest.mark.parametrize("fill", ["\n", "\r", "\r\n"], ids=["LF", "CR", "CRLF"])
async def test_the_costliest_documents_take_little_loop_time(served: AppFactory, fill: str, kind: str) -> None:
    """Refused, or (`\\r\\n`, under the cap at 8 KiB) parsed: far under 50 ms of the loop thread's CPU time, the best
    of `BEST_OF`. About 0.3 ms and 2 ms on a laptop, where CI takes some four times as long."""
    query, best = filled(fill, TAILS[kind]), float("inf")
    async with served() as client, acked(client) as ws:
        for number in range(BEST_OF):
            started = time.thread_time()
            await subscribe(ws, str(number), query)
            assert (await ws.receive_json())["type"] == "error"
            best = min(best, time.thread_time() - started)
    assert best < 0.05, best
