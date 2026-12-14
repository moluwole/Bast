"""A document with a syntax error is parsed once over HTTP: `ShapeLimiter.on_parse` parses it, and Strawberry
answers that parse's error instead of parsing the document again (`bast._graphql_shape`). The answer is the one
graphql-core's own parse gives: same message, same locations."""

import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any, ClassVar, Final

import httpx
import pytest
import strawberry
from graphql import GraphQLSyntaxError, parse
from strawberry.extensions import SchemaExtension

from bast import Bast, Settings
from bast._graphql_shape import ShapeLimiter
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


def plain_parse(query: str) -> None:
    """What Strawberry's second parse did: graphql-core's parse of the `str`, its error located from a plain
    `Source`."""
    try:
        parse(query, max_tokens=MAX_TOKENS)
    except GraphQLSyntaxError as error:
        assert error.formatted.get("locations")


async def loop_seconds(run: Callable[[], Awaitable[object]]) -> float:
    """CPU time of the loop's thread for one run of `run` (everything an in-process request does runs there)."""
    started = time.thread_time()
    await run()
    return time.thread_time() - started


def test_the_late_errors_are_at_the_caps() -> None:
    for name, query in LATE_ERRORS.items():
        assert len(query.encode()) == CAP, name
        with pytest.raises(GraphQLSyntaxError) as raised:
            parse(query, max_tokens=MAX_TOKENS)
        assert "tokens" not in raised.value.message, name  # the error is the document's, not the token cap's
        assert raised.value.positions is not None
        (position,) = raised.value.positions
        assert position >= CAP - 2, (name, position)  # at the end


ONE_PARSE: Final = 1.6
"""How many plain parses of the document a request with a late syntax error may cost. Locally one parse costs
1.0-1.4 of them and two cost 2.0-2.9: a ratio, so it holds on a runner of any speed."""


@pytest.mark.parametrize("name", sorted(LATE_ERRORS))
async def test_a_late_syntax_error_costs_one_parse(http: httpx.AsyncClient, name: str) -> None:
    """The best of seven, the request and a plain parse taken in turn: a busy machine slows a run, not the cost.
    One pass over 64 KiB is 4-11 ms locally and two were 10-17. CI's runners are about 4.4 times slower, so one
    pass there is 20-47 ms: under 50 ms, the escaped string closest. The ratio is what tells one pass from two
    on any runner."""
    query = LATE_ERRORS[name]
    await error_of(http, query)  # warm: the first request builds what later ones reuse
    request = baseline = float("inf")
    for _ in range(7):
        request = min(request, await loop_seconds(lambda: error_of(http, query)))
        started = time.thread_time()
        plain_parse(query)
        baseline = min(baseline, time.thread_time() - started)
    assert request < 0.05, request
    assert request < ONE_PARSE * baseline, (request, baseline)


ERRORS: Final = {
    "unclosed": "{ quote",
    "after CRLF and CR": "{ quote }\r\n\r\n  }",  # \r\n and \r are breaks to graphql-core
    "after U+2028": '{\u2028 quote(text: "x) }',  # U+2028 is not, and the string never closes
    "after U+0085": "{ quote }\x85\n  ]",
    "number": "query { quote(text: 1.) }",
    "escape": '{ quote(text: "\\u{110000}") }',  # an escape past Unicode
    "blank": "   ",
    "token cap": "{ " + "quote " * (MAX_TOKENS + 10) + "}",  # the token cap's error
    **LATE_ERRORS,
}


@pytest.mark.parametrize("name", list(ERRORS))
async def test_a_syntax_error_is_parsed_once_and_answered_as_graphql_core_gives_it(
    http: httpx.AsyncClient, parses: list[str], name: str
) -> None:
    query = ERRORS[name]
    expected = graphql_cores_error(query)
    parses.clear()
    assert await error_of(http, query) == expected
    assert parses == [query]


@pytest.mark.parametrize("body", [{}, {"query": None}, {"query": ""}], ids=["missing", "null", "empty"])
async def test_a_request_without_a_document_is_answered_400_unparsed(
    http: httpx.AsyncClient, parses: list[str], body: dict[str, Any]
) -> None:
    response = await http.post("/graphql", json=body)
    assert response.status_code == 400, response.text
    assert "No GraphQL query found in the request" in response.text
    assert parses == []


@strawberry.type
class _Query:
    a: int = 1


class _Options(SchemaExtension):
    """Keeps `parse_options` as they are once the operation is done."""

    seen: ClassVar[list[dict[str, object]]] = []

    def on_operation(self) -> Iterator[None]:
        yield
        _Options.seen.append(dict(self.execution_context.parse_options))


@pytest.mark.parametrize("sync", [False, True], ids=["async", "sync"])
async def test_strawberrys_paths_answer_the_one_parse_and_drop_its_error(parses: list[str], sync: bool) -> None:
    """Strawberry's synchronous path parses as its asynchronous one does; Bast serves the latter only. The
    error `on_parse` left for `_parse` is gone once the parse is done."""
    shape = ShapeLimiter(max_tokens=MAX_TOKENS, max_selections=600, max_overlaps=1000, suggestions=False)
    schema = strawberry.Schema(_Query, extensions=[lambda: shape, _Options])
    _Options.seen.clear()
    expected = graphql_cores_error("{ a")
    parses.clear()
    result = schema.execute_sync("{ a") if sync else await schema.execute("{ a")
    assert result.errors is not None
    (error,) = result.errors
    assert {**error.formatted, "extensions": {"code": "bad_request"}} == expected
    assert parses == ["{ a"]
    assert _Options.seen == [{"max_tokens": MAX_TOKENS}]


def test_strawberry_parses_with_bast_s_parse_even_after_a_reimport() -> None:
    """Strawberry's `_parse_operation_document` calls the `parse` of its module: Bast's `_parse`, which keeps
    graphql-core's own (also when `bast._graphql_shape` is imported again) and gives it every other parse. The
    module, and the two functions it replaces, are put back afterwards: later tests see the module they imported."""
    import importlib
    import inspect

    import graphql.language.location as graphql_location
    import graphql.language.parser
    import strawberry.schema.schema as strawberry_schema

    import bast._graphql_shape as shape

    assert "parse(" in inspect.getsource(strawberry_schema._parse_operation_document)  # pyright: ignore[reportPrivateUsage]
    saved = dict(shape.__dict__)
    try:
        reloaded = importlib.reload(shape)
        assert strawberry_schema.parse is reloaded._parse  # pyright: ignore[reportPrivateImportUsage, reportPrivateUsage]
        assert reloaded._graphql_parse is graphql.language.parser.parse  # pyright: ignore[reportPrivateUsage]
        document = strawberry_schema.parse("{ a }", max_tokens=MAX_TOKENS)  # pyright: ignore[reportPrivateImportUsage]
        assert document == parse("{ a }")  # graphql-core's nodes compare by their fields
        with pytest.raises(GraphQLSyntaxError, match="Syntax Error: Expected Name, found <EOF>."):
            strawberry_schema.parse("{", max_tokens=MAX_TOKENS)  # pyright: ignore[reportPrivateImportUsage]
    finally:
        shape.__dict__.clear()
        shape.__dict__.update(saved)
        strawberry_schema.parse = saved["_parse"]  # pyright: ignore[reportPrivateImportUsage]
        graphql_location.get_locations = saved["_get_locations"]
    assert strawberry_schema.parse is shape._parse  # pyright: ignore[reportPrivateImportUsage, reportPrivateUsage]
    assert graphql_location.get_locations is shape._get_locations  # pyright: ignore[reportPrivateUsage]
