"""The cap on a GraphQL document's lines, `GRAPHQL_MAX_DOCUMENT_LINES`: counted as graphql-core counts them and
checked by the HTTP door before anything parses the document. graphql-core builds a block string a line at a time,
so 64 KiB of line breaks cost more than twice what 64 KiB of text does. The WebSocket door's tests are in
tests/subscriptions/test_lines.py."""

import itertools
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any, Final

import httpx
import pytest
from graphql import Lexer, Source, TokenKind

from bast import Bast, Settings
from bast._graphql_shape import line_count, lines_error
from bast.errors import ConfigurationError
from tests.support.parse_spy import spy_on_parses

BARE: Final = "tests.apps.bare"
CAP_BYTES: Final = 65536  # GRAPHQL_MAX_DOCUMENT_BYTES's default
CAP_LINES: Final = 5000  # GRAPHQL_MAX_DOCUMENT_LINES's default
HEAD: Final = '{ quote(symbol: """'
VALID: Final = '""", quantity: 2) { total } }'
LATE_ERROR: Final = '""") '  # the document ends where a name is expected
BREAKS: Final = {"LF": "\n", "CR": "\r", "CRLF": "\r\n"}

# --- counting --------------------------------------------------------------------------------------


def graphql_cores_lines(document: str) -> int:
    """The line graphql-core's lexer is on once it has read all of `document`."""
    lexer = Lexer(Source(document))
    while lexer.advance().kind is not TokenKind.EOF:
        pass
    return lexer.line


@pytest.mark.parametrize(
    ("document", "lines"),
    [
        ("", 1),
        ("{ a }", 1),
        ("{\n a\n}", 3),
        ("{\r a\r}", 3),
        ("{\r\n a\r\n}", 3),
        ("{\r\r\n a }", 3),
        ("{\n\r a }", 3),
        ("{ a }\n", 2),
        ("{ a }\r", 2),
        ("{ a }\r\n", 2),
        ('{ a(b: """\n\r\r\n\n\r""") }', 6),
        ('{\r\n a(b: """x\r\r\ny\n""")\n\r}\r', 8),
        ('{ a(b: """\\"""\n\\"""\r""") }', 3),
        ("# one\r# two\r\n\n{ a } # three\n", 5),
        ("{ a # \u2028 \x85 \x0b \x0c\n}", 2),  # Unicode's and `str.splitlines`'s other breaks are not GraphQL's
        ('{ a(b: """\u2028\x85\x0b\x0c""") }', 1),
    ],
)
def test_lines_are_counted_as_graphql_core_counts_them(document: str, lines: int) -> None:
    assert line_count(document) == lines
    assert graphql_cores_lines(document) == lines
    assert Source(document).get_location(len(document)).line == lines


@pytest.mark.parametrize("template", ["{{ a }}{0}", "{0}{{ a }}", '{{ a(b: """{0}""") }}', '{0}{{ a(b: """x{0}y""") }}{0}'])
def test_every_short_run_of_breaks_counts_the_same(template: str) -> None:
    """Every run of up to five of `\\n`, `\\r` and a space: a graphql-core that counted any differently fails here."""
    for length in range(6):
        for run in itertools.product("\n\r ", repeat=length):
            document = template.format("".join(run))
            assert line_count(document) == graphql_cores_lines(document), repr(document)


def test_the_error_names_the_cap() -> None:
    assert lines_error("a\nb", 2) is None
    assert lines_error("a\nb\n", 2) == "A GraphQL document may have at most 2 lines"


# --- the setting -----------------------------------------------------------------------------------


def test_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings.model_fields["graphql_max_document_lines"].default == CAP_LINES
    assert Settings(graphql_max_document_lines=1).graphql_max_document_lines == 1
    with pytest.raises(ConfigurationError):
        Settings(graphql_max_document_lines=0)
    monkeypatch.setenv("GRAPHQL_MAX_DOCUMENT_LINES", "7")
    assert Settings().graphql_max_document_lines == 7


# --- the HTTP door ---------------------------------------------------------------------------------


def filled(fill: str, tail: str, *, lines: int | None = None) -> str:
    """A document of exactly `CAP_BYTES` whose block string is `fill` over and over, or, given `lines`, text and
    just enough of `fill` for that many lines."""
    room = CAP_BYTES - len(HEAD) - len(tail)
    times = room // len(fill) if lines is None else lines - 1
    return HEAD + fill * times + "x" * (room - times * len(fill)) + tail


LINE_HEAVY: Final = {
    f"{name}, {kind}": filled(fill, tail)
    for name, fill in BREAKS.items()
    for kind, tail in (("valid", VALID), ("late error", LATE_ERROR))
}


def client_of(**settings: Any) -> httpx.AsyncClient:
    app = Bast(modules=[BARE], features=[], settings=Settings(**settings))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def http(fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    async with client_of() as client:
        yield client


async def post(client: httpx.AsyncClient, query: str) -> dict[str, Any]:
    response = await client.post("/graphql", json={"query": query})
    assert response.status_code == 200, response.text
    return response.json()


def refusal(cap: int) -> dict[str, Any]:
    message = f"A GraphQL document may have at most {cap} lines"
    return {"data": None, "errors": [{"message": message, "extensions": {"code": "bad_request"}}]}


@pytest.mark.parametrize("name", sorted(LINE_HEAVY))
async def test_a_line_heavy_document_is_refused_unparsed(
    http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    query = LINE_HEAVY[name]
    assert len(query.encode()) == CAP_BYTES  # the byte cap lets it through
    parses = spy_on_parses(monkeypatch)
    with caplog.at_level(logging.DEBUG, logger="bast"):
        assert await post(http, query) == refusal(CAP_LINES)
    assert parses == []
    assert [record for record in caplog.records if record.name.startswith("bast")] == []


async def test_the_schema_never_sees_a_refused_document(
    http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused by the door, as a document over the byte cap is: no schema extension's hook runs, so none parses it."""
    import strawberry

    async def never(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the schema was given a refused document")

    monkeypatch.setattr(strawberry.Schema, "execute", never)
    assert await post(http, LINE_HEAVY["LF, valid"]) == refusal(CAP_LINES)


@pytest.mark.parametrize("fill", BREAKS.values(), ids=list(BREAKS))
async def test_the_cap_follows_its_setting(fresh_process: None, fill: str) -> None:
    query = f'{{ quote(symbol: "TEA", quantity: 2) {{{fill}total{fill}}} }}{fill}'  # four lines, the last one empty
    async with client_of(graphql_max_document_lines=3) as client:
        assert await post(client, query) == refusal(3)
    async with client_of(graphql_max_document_lines=4) as client:
        assert await post(client, query) == {"data": {"quote": {"total": "5.00"}}}


async def test_a_document_over_both_caps_is_answered_the_byte_cap(fresh_process: None) -> None:
    async with client_of(graphql_max_document_bytes=10, graphql_max_document_lines=1) as client:
        body = await post(client, "{\n __typename }")
    assert body["errors"][0]["message"] == "A GraphQL document may be at most 10 bytes"


async def test_a_lone_surrogate_does_not_break_the_count(fresh_process: None) -> None:
    async with client_of(graphql_max_document_lines=2) as client:
        content = json.dumps({"query": "{ a } # \ud800\n\n"})
        response = await client.post("/graphql", content=content, headers={"content-type": "application/json"})
    assert response.json() == refusal(2)


BEST_OF: Final = 10
"""Timed requests per document. The best is kept: a busy machine slows a run, not the cost."""

AT_THE_CAP: Final = {f"{name}, at the cap": filled(fill, VALID, lines=CAP_LINES) for name, fill in BREAKS.items()}


@pytest.mark.serial  # measures loop time: run it with the CPU to itself
@pytest.mark.parametrize("name", sorted(LINE_HEAVY | AT_THE_CAP))
async def test_the_costliest_documents_take_little_loop_time(http: httpx.AsyncClient, name: str) -> None:
    """Refused, or let through with as many lines as the cap allows: in either case far under 50 ms, the best of
    `BEST_OF` in CPU time of the loop's thread. About 0.5 ms and 6 ms on a laptop, where CI takes some four times as
    long: the bound guards gross cost, and the parse counts above say whether a document was parsed."""
    query = (LINE_HEAVY | AT_THE_CAP)[name]
    if name in AT_THE_CAP:
        assert line_count(query) == CAP_LINES and len(query.encode()) == CAP_BYTES
    best = float("inf")
    for _ in range(BEST_OF):
        started = time.thread_time()
        body = await post(http, query)
        best = min(best, time.thread_time() - started)
        assert (body == refusal(CAP_LINES)) is (name in LINE_HEAVY)
    assert best < 0.05, best
