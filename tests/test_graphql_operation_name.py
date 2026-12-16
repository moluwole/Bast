"""Which operation a GraphQL request runs: a document defining more than one operation must say which one in
`operationName` (GraphQL over HTTP). Without it the request is refused, 400 `bad_request`, before any operation
is chosen: nothing is validated, no policy is checked and no action runs. The WebSocket door refuses it the same
way (tests/subscriptions/test_operation_name.py)."""

import sys
from collections.abc import AsyncIterator
from typing import Any, Final

import httpx
import pytest
from graphql.language.parser import Parser

from bast import Bast, Settings, policies
from tests.support.validations import Validations

BARE: Final = "tests.apps.bare"
A: Final = 'query A { quote(symbol: "a", quantity: 1) { symbol total } }'
B: Final = 'query B { quote(symbol: "b", quantity: 2) { symbol total } }'
MESSAGE: Final = "This document has more than one operation: `operationName` must name the one to run"
REFUSED: Final = {"error": {"code": "bad_request", "message": MESSAGE, "details": None}}


@pytest.fixture
async def http(fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    app = Bast(modules=[BARE], features=[], settings=Settings())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.fixture
def validations(monkeypatch: pytest.MonkeyPatch) -> Validations:
    return Validations(monkeypatch)


@pytest.fixture
def ran(http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every policy check and action run from now on, in order (on the `Quote` the app loaded)."""
    seen: list[str] = []
    quote = sys.modules[BARE].Quote
    check, handle = policies.check, quote.handle

    async def checked(policy: str, *args: Any, **kwargs: Any) -> Any:
        seen.append(f"policy {policy}")
        return await check(policy, *args, **kwargs)

    async def handled(self: Any, ctx: Any, symbol: str, quantity: int) -> Any:
        seen.append(f"quote {symbol}")
        return await handle(self, ctx, symbol, quantity)

    monkeypatch.setattr(policies, "check", checked)
    monkeypatch.setattr(quote, "handle", handled)
    return seen


@pytest.fixture
def parses(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many documents graphql-core parses from now on."""
    seen: list[int] = []
    original = Parser.parse_document

    def spy(self: Parser) -> Any:
        seen.append(1)
        return original(self)

    monkeypatch.setattr(Parser, "parse_document", spy)
    return seen


@pytest.mark.parametrize(
    "document",
    [
        f"{A} {B}",
        f"{B} {A}",
        f"{A} mutation M {{ __typename }}",
        f"subscription S {{ x }} {A}",  # refused for its operations before its subscription is seen
        f"{A} {A.replace('query A', 'query C')} {B}",
        f"{A} query A {{ __typename }}",  # two of one name: still more than one
        f"{A} {{ __typename }}",  # an anonymous one beside a named one
    ],
)
@pytest.mark.parametrize("body", [{}, {"operationName": None}], ids=["absent", "null"])
async def test_more_than_one_operation_without_operation_name_is_refused_and_nothing_runs(
    http: httpx.AsyncClient,
    ran: list[str],
    parses: list[int],
    validations: Validations,
    document: str,
    body: dict[str, Any],
) -> None:
    response = await http.post("/graphql", json={"query": document, **body})
    assert (response.status_code, response.json()) == (400, REFUSED), response.text
    assert ran == []
    assert validations.seconds == []
    assert parses == [1]  # the one parse: refused from the document Strawberry already has


async def test_operation_name_picks_the_operation_that_runs(http: httpx.AsyncClient, ran: list[str]) -> None:
    for name, total in (("A", "2.50"), ("B", "5.00")):
        ran.clear()
        response = await http.post("/graphql", json={"query": f"{A} {B}", "operationName": name})
        assert response.status_code == 200, response.text
        assert response.json() == {"data": {"quote": {"symbol": name.lower(), "total": total}}}
        assert [entry for entry in ran if entry.startswith("quote")] == [f"quote {name.lower()}"]


async def test_an_unknown_operation_name_is_still_refused(http: httpx.AsyncClient, ran: list[str]) -> None:
    response = await http.post("/graphql", json={"query": f"{A} {B}", "operationName": "C"})
    assert response.status_code == 400
    assert response.json()["error"]["message"] == 'Unknown operation named "C".'
    assert ran == []


@pytest.mark.parametrize(
    "document",
    [
        A,  # one named operation: it is the one to run
        A.replace("query A", ""),  # one anonymous operation
        'query A { ...F } fragment F on Query { quote(symbol: "a", quantity: 1) { symbol total } }',  # a fragment is no operation
    ],
)
async def test_one_operation_runs_without_operation_name(
    http: httpx.AsyncClient, ran: list[str], document: str
) -> None:
    response = await http.post("/graphql", json={"query": document})
    assert response.status_code == 200, response.text
    assert response.json() == {"data": {"quote": {"symbol": "a", "total": "2.50"}}}
    assert "quote a" in ran


def test_strawberry_keeps_the_operation_name_the_client_gave() -> None:
    """`_OneOperation` reads `ExecutionContext._provided_operation_name`: `operation_name` itself falls back to the
    first operation's. A Strawberry that drops the attribute fails here, not on every request."""
    from graphql import parse
    from strawberry.types import ExecutionContext

    def context(name: str | None) -> ExecutionContext:
        made = ExecutionContext(
            query="query A { x } query B { x }",
            schema=None,  # pyright: ignore[reportArgumentType]
            allowed_operations=(),
            provided_operation_name=name,
        )
        made.graphql_document = parse(made.query or "")
        return made

    assert context(None)._provided_operation_name is None  # pyright: ignore[reportPrivateUsage]
    assert context(None).operation_name == "A"  # the fallback that ran the first operation
    assert context("B")._provided_operation_name == "B"  # pyright: ignore[reportPrivateUsage]
