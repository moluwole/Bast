"""A document with a syntax error is parsed once over HTTP: `ShapeLimiter.on_parse` parses it, and Strawberry
answers that parse's error instead of parsing the document again (`bast._graphql_shape`). The answer is the one
graphql-core's own parse gives: same message, same locations."""

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Final

import httpx
import pytest
from graphql import GraphQLSyntaxError, parse

from bast import Bast, Settings
from tests.support.parse_spy import spy_on_parses

BARE: Final = "tests.apps.bare"
CAP: Final = 65536  # GRAPHQL_MAX_DOCUMENT_BYTES's default
MAX_TOKENS: Final = 1000  # GRAPHQL_MAX_TOKENS's default


def at_cap(head: str, fill: str, tail: str) -> str:
    """`head`, then `fill` repeated, then `tail`: exactly `CAP` bytes (ASCII)."""
    room = CAP - len(head) - len(tail)
    return head + fill * (room // len(fill)) + "x" * (room % len(fill)) + tail


LATE_ERRORS: Final = {
    # a 64 KiB block string, then the end where a name is expected
    "block string": at_cap('{ quote(text: """', "x", '""") '),
    # a string of escapes that never closes: the lexer reads every escape before it finds the end
    "escaped string": at_cap('{ quote(text: "', "\\u0041", ""),
    # a valid operation, about 250 comment lines, then a stray brace on the last line
    "comments": at_cap("{ __typename }", "\n#" + "x" * 254, "\n}"),
}
"""Documents at the size cap and within the token cap, each with its syntax error at its end: the costliest
documents that reach the parser and fail it."""


@pytest.fixture
def parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    return spy_on_parses(monkeypatch)


@pytest.fixture
async def http(fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    app = Bast(modules=[BARE], features=[], settings=Settings())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def error_of(client: httpx.AsyncClient, query: str) -> dict[str, Any]:
    """The one error of a document refused before it ran."""
    response = await client.post("/graphql", json={"query": query})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    assert body["data"] is None, body
    (error,) = body["errors"]
    return error


def graphql_cores_error(query: str) -> dict[str, Any]:
    """The error graphql-core's own parse gives `query`, as Strawberry answered it before this change: with the
    token cap, from a plain `str`."""
    with pytest.raises(GraphQLSyntaxError) as raised:
        parse(query, max_tokens=MAX_TOKENS)
    return {**raised.value.formatted, "extensions": {"code": "bad_request"}}


async def loop_seconds(run: Callable[[], Awaitable[object]]) -> float:
    """The best of three runs of `run`, in CPU time of the loop's thread (everything an in-process request does
    runs there): a busy machine slows one run, not the cost."""
    best = float("inf")
    for _ in range(3):
        started = time.thread_time()
        await run()
        best = min(best, time.thread_time() - started)
    return best


def test_the_late_errors_are_at_the_caps() -> None:
    for name, query in LATE_ERRORS.items():
        assert len(query.encode()) == CAP, name
        with pytest.raises(GraphQLSyntaxError) as raised:
            parse(query, max_tokens=MAX_TOKENS)
        assert "tokens" not in raised.value.message, name  # the error is the document's, not the token cap's
        assert raised.value.positions is not None
        (position,) = raised.value.positions
        assert position >= CAP - 2, (name, position)  # at the end


@pytest.mark.parametrize("name", sorted(LATE_ERRORS))
async def test_a_late_syntax_error_is_parsed_once(http: httpx.AsyncClient, parses: list[str], name: str) -> None:
    query = LATE_ERRORS[name]
    assert await error_of(http, query) == graphql_cores_error(query)
    parses.remove(query)  # graphql_cores_error's own parse
    assert parses == [query]


@pytest.mark.parametrize("name", sorted(LATE_ERRORS))
async def test_a_late_syntax_error_is_answered_quickly(http: httpx.AsyncClient, name: str) -> None:
    """One pass over 64 KiB is about 7 ms locally (two were about 17), and CI's runners are about 4.4 times
    slower than that: the bound leaves room for one pass there, not two."""
    query = LATE_ERRORS[name]
    seconds = await loop_seconds(lambda: error_of(http, query))
    assert seconds < 0.05, seconds


ERRORS: Final = [
    "{ quote",
    "{ quote }\r\n\r\n  }",  # \r\n and \r are breaks to graphql-core
    '{\u2028 quote(text: "x) }',  # U+2028 is not, and the string never closes
    "{ quote }\x85\n  ]",
    "query { quote(text: 1.) }",
    "{ quote(text: \"\\u{110000}\") }",  # an escape past Unicode
    "{ " + "quote " * (MAX_TOKENS + 10) + "}",  # the token cap's error
    *LATE_ERRORS.values(),
]


@pytest.mark.parametrize("query", ERRORS, ids=range(len(ERRORS)))
async def test_a_syntax_error_is_answered_as_graphql_core_gives_it(http: httpx.AsyncClient, query: str) -> None:
    assert await error_of(http, query) == graphql_cores_error(query)


def test_strawberry_parses_with_bast_s_parse_even_after_a_reimport() -> None:
    """Strawberry's `_parse_operation_document` calls the `parse` of its module: Bast's `_parse`, which keeps
    graphql-core's own (also when `bast._graphql_shape` is imported again) and gives it every other parse."""
    import importlib
    import inspect

    import graphql.language.parser
    import strawberry.schema.schema as strawberry_schema

    import bast._graphql_shape as shape

    assert "parse(" in inspect.getsource(strawberry_schema._parse_operation_document)  # pyright: ignore[reportPrivateUsage]
    reloaded = importlib.reload(shape)
    assert strawberry_schema.parse is reloaded._parse  # pyright: ignore[reportPrivateImportUsage, reportPrivateUsage]
    assert reloaded._graphql_parse is graphql.language.parser.parse  # pyright: ignore[reportPrivateUsage]
    document = strawberry_schema.parse("{ a }", max_tokens=MAX_TOKENS)  # pyright: ignore[reportPrivateImportUsage]
    assert document == parse("{ a }")  # graphql-core's nodes compare by their fields
    with pytest.raises(GraphQLSyntaxError, match="Syntax Error: Expected Name, found <EOF>."):
        strawberry_schema.parse("{", max_tokens=MAX_TOKENS)  # pyright: ignore[reportPrivateImportUsage]
