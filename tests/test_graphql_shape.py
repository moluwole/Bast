"""The bound on a GraphQL document's shape (`bast._graphql_shape`), checked before validation on both doors:
how selections and overlapping pairs are counted, and that the walk stays cheap whatever the document."""

import time
from collections.abc import AsyncIterator, Callable
from typing import Any, Final

import httpx
import pytest
from graphql import Source, build_schema, get_introspection_query, parse, specified_rules
from graphql.language.parser import Parser

from bast import Bast, Settings
from bast._graphql_shape import IndexedSource, shape_error, validate_document
from bast.errors import ConfigurationError
from tests.support.crafted_documents import crafted
from tests.support.validations import Validations

BARE: Final = "tests.apps.bare"
HTTP_DOCUMENTS: Final = crafted("{ %s }", "Query", "__typename")

WIDE = 10**9  # a bound no test document reaches


def selections_error(query: str, limit: int) -> str | None:
    return shape_error(parse(query), max_selections=limit, max_overlaps=WIDE)


def overlaps_error(query: str, limit: int) -> str | None:
    return shape_error(parse(query), max_selections=WIDE, max_overlaps=limit)


# On a CI runner under `pytest -n auto`, one document's thread CPU time spreads up to 2x from run to run (the
# workers share cores and caches), so a bound near the cost is read from the best of many runs (17tnw2btbzh).
BEST_OF: Final = 10


def cpu_seconds(run: Callable[[], object], runs: int = 3) -> float:
    """The best of `runs` runs of `run`, in CPU time of this thread: a busy machine slows a run, not the cost."""
    best = float("inf")
    for _ in range(runs):
        started = time.thread_time()
        run()
        best = min(best, time.thread_time() - started)
    return best


def at_bound(check: Callable[[str, int], str | None], query: str, count: int) -> None:
    """`query` counts exactly `count`: allowed at `count`, refused at `count - 1`."""
    assert check(query, count) is None
    assert check(query, count - 1) is not None


# --- selections ------------------------------------------------------------------------------------


def test_fields_are_selections() -> None:
    at_bound(selections_error, "{ a b { c } }", 4 + 3)  # the operation counts 4


def test_an_inline_fragment_and_its_fields_count() -> None:
    at_bound(selections_error, "{ ... on Query { a b } }", 4 + 3)


def test_a_fragment_counts_where_it_is_defined_and_again_at_every_spread() -> None:
    # two definitions (2 x 4), x and y (2), the spreads (2), the fragment expanded at each (2 x 2), and its own
    # definition's selections (2)
    at_bound(selections_error, "{ x { ...F } y { ...F } } fragment F on T { a b }", 2 * 4 + 2 + 2 + 2 * 2 + 2)


def test_an_unused_fragment_still_counts() -> None:
    at_bound(selections_error, "{ a } fragment F on Query { b c }", 2 * 4 + 3)


def test_every_operation_counts() -> None:
    at_bound(selections_error, "query A { a } query B { b c }", 2 * 4 + 3)


def test_a_fragment_spread_inside_itself_is_not_expanded_again() -> None:
    # Validation's NoFragmentCycles reports the cycle; the walk only has to end.
    assert selections_error("{ ...A } fragment A on Query { a ...A }", 18) is None
    assert selections_error("{ ...A } fragment A on Query { x { ...B } } fragment B on T { y { ...A } }", 32) is None


def test_an_unknown_fragment_counts_its_spread_only() -> None:
    at_bound(selections_error, "{ a ...Missing }", 4 + 2)


def test_exponential_fragment_expansion_is_refused_quickly() -> None:
    # each fragment spreads the next under two fields: 2^40 selections once expanded
    chain = " ".join(f"fragment F{i} on T {{ a {{ ...F{i + 1} }} b {{ ...F{i + 1} }} }}" for i in range(40))
    query = "{ ...F0 } " + chain + " fragment F40 on T { z }"
    assert selections_error(query, 1000) is not None
    assert cpu_seconds(lambda: selections_error(query, 1000)) < 0.05


def test_a_definition_counts_four_selections() -> None:
    """Validation visits a definition at about four times a selection's cost: 330 unused fragments took 22 ms."""
    unused = " ".join(f"fragment F{i} on Query {{ a }}" for i in range(330)) + " { a }"
    at_bound(selections_error, unused, 331 * 4 + 331)


def test_an_empty_selection_set_is_refused() -> None:
    # Strawberry's depth limiter fails on one (`max()` of nothing), and GraphQL does not allow it
    assert selections_error("{ a { } }", WIDE) == "A selection set must select at least one field"
    assert selections_error("{ a } fragment F on Query { }", WIDE) is not None


# --- overlaps -------------------------------------------------------------------------------------


def test_fields_sharing_a_response_name_are_pairs() -> None:
    at_bound(overlaps_error, "{ x: a x: b x: c }", 3)  # 3 fields, 3 pairs
    assert overlaps_error("{ a b c d }", 0) is None  # distinct names: nothing to compare


def test_an_alias_and_a_field_name_share_a_response_name() -> None:
    at_bound(overlaps_error, "{ a a: b }", 1)


def test_fields_from_fragments_overlap_at_the_place_they_are_spread() -> None:
    # at the root: x three times (3 pairs), three spreads (3 pairs), and each x with each spread (9 pairs);
    # each definition alone holds one x
    query = (
        "{ ...A ...B ... on Query { ...C } } fragment A on Query { x } fragment B on Query { x } "
        "fragment C on Query { x }"
    )
    at_bound(overlaps_error, query, 3 + 3 + 9)


def test_fragment_spreads_at_one_place_are_pairs() -> None:
    query = "{ " + " ".join(f"...F{i}" for i in range(5)) + " } " + " ".join(
        f"fragment F{i} on Query {{ f{i} }}" for i in range(5)
    )
    at_bound(overlaps_error, query, 10 + 5 * 5)  # 10 pairs of spreads, and the 5 fields with each of the 5


def test_a_field_and_a_fragment_spread_at_one_place_are_a_pair() -> None:
    # validation compares a selection's fields with each fragment it spreads: a and b, each with ...F
    at_bound(overlaps_error, "{ a ...F } fragment F on Query { b }", 2)


def test_spreads_at_one_place_cap_near_the_square_root() -> None:
    """At the default of 1000, one place holds at most 25 spreads of one-field fragments: 25 x 24 / 2 pairs of
    spreads, and each of the 25 fields with each of the 25 spreads."""
    def spreads(count: int) -> str:
        return "{ " + "".join(f"...F{i}" for i in range(count)) + " } " + "".join(
            f"fragment F{i} on Query {{ f{i} }}" for i in range(count)
        )

    assert overlaps_error(spreads(25), 1000) is None
    assert overlaps_error(spreads(26), 1000) is not None


def test_sub_selections_of_overlapping_fields_merge() -> None:
    # x twice (1 pair), x.y twice (1 pair), x.y.z twice (1 pair)
    at_bound(overlaps_error, "{ x { y { z } } x { y { z } } }", 3)


def test_differently_named_parents_do_not_merge() -> None:
    assert overlaps_error("{ a: x { y y } b: x { y y } }", 2) is None
    assert overlaps_error("{ a: x { y y } b: x { y y } }", 1) is not None


def test_deep_merges_count_at_every_level() -> None:
    # 20 copies of one chain 10 deep: 190 pairs at each of its 12 places (x, the ten a, z)
    chain = "a { " * 10 + "z" + " }" * 10
    query = "{ " + " ".join(f"x: f {{ {chain} }}" for _ in range(20)) + " }"
    at_bound(overlaps_error, query, 190 * 12)


# --- the crafted documents -----------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(HTTP_DOCUMENTS))
def test_every_crafted_document_is_over_a_default_bound(name: str) -> None:
    query = HTTP_DOCUMENTS[name]
    defaults = Settings.model_fields
    document = parse(query)
    bounds = {
        "max_selections": defaults["graphql_max_selections"].default,
        "max_overlaps": defaults["graphql_max_overlaps"].default,
    }
    assert (shape_error(document, **bounds) is None) == (name == "token flood")
    assert cpu_seconds(lambda: shape_error(document, **bounds)) < 0.01  # it stops at the first bound it passes


def test_messages_name_the_bound() -> None:
    assert selections_error("{ a b c }", 2) == "This document has more than 2 selections once its fragments are expanded"
    assert overlaps_error("{ x: a x: b }", 0) == (
        "This document has more than 0 pairs of overlapping selections to compare (fields with one response name, "
        "fragment spreads, or a field and a fragment spread, at one place once its fragments are expanded)"
    )


def test_the_default_bounds() -> None:
    fields = Settings.model_fields
    assert fields["graphql_max_document_bytes"].default == 65536
    assert fields["graphql_max_tokens"].default == 1000
    assert fields["graphql_max_selections"].default == 600
    assert fields["graphql_max_overlaps"].default == 1000


# --- the HTTP door --------------------------------------------------------------------------------


@pytest.fixture
def validations(monkeypatch: pytest.MonkeyPatch) -> Validations:
    return Validations(monkeypatch)


def bare(**overrides: Any) -> Bast:
    """The kernel app: one public query (`quote`), no database."""
    return Bast(modules=[BARE], features=[], settings=Settings(**overrides))


@pytest.fixture
async def http(fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bare()), base_url="http://test") as client:
        yield client


async def post(client: httpx.AsyncClient, query: str, operation_name: str | None = None) -> dict[str, Any]:
    response = await client.post("/graphql", json={"query": query, "operationName": operation_name})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def refused(body: dict[str, Any]) -> str:
    """The message of a document refused before it ran: data null, one `bad_request` error."""
    assert body["data"] is None, body
    (error,) = body["errors"]
    assert error["extensions"] == {"code": "bad_request"}, error
    message: str = error["message"]
    return message


TOKENS_RAISED: Final = 100_000
"""`GRAPHQL_MAX_TOKENS` raised past every crafted document, to show the walk refuses those the parser now does."""

CRAFTED_CASES: Final = [(name, None) for name in sorted(HTTP_DOCUMENTS)] + [
    (name, TOKENS_RAISED) for name in sorted(HTTP_DOCUMENTS) if name != "token flood"
]


@pytest.mark.parametrize(("name", "tokens"), CRAFTED_CASES)
async def test_a_crafted_document_is_refused_over_http_unvalidated(
    fresh_process: None, validations: Validations, name: str, tokens: int | None
) -> None:
    """At the defaults most crafted documents are over the token cap; with it raised, the walk refuses them."""
    app = bare() if tokens is None else bare(graphql_max_tokens=tokens)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        message = refused(await post(http, HTTP_DOCUMENTS[name]))
    assert validations.seconds == []  # refused before graphql-core validated it
    if name == "token flood":
        assert "Document contains more than 1000 tokens" in message
    elif tokens is None:
        assert message.startswith("This document has more than") or "more than 1000 tokens" in message, message
    else:
        assert message.startswith("This document has more than"), message


@pytest.fixture
def parses(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The length of every document graphql-core parses from now on."""
    seen: list[int] = []
    original = Parser.parse_document

    def spy(self: Parser) -> Any:
        seen.append(len(self._lexer.source.body))  # pyright: ignore[reportPrivateUsage]
        return original(self)

    monkeypatch.setattr(Parser, "parse_document", spy)
    return seen


async def test_a_document_over_the_size_cap_is_refused_unparsed(http: httpx.AsyncClient, parses: list[int]) -> None:
    for text in ("#" + "x" * (1 << 19), '"' + "x" * (1 << 19) + '"'):  # 512 KiB in one comment, in one string
        assert refused(await post(http, "{ __typename } " + text)) == "A GraphQL document may be at most 65536 bytes"
    assert parses == []


async def test_a_document_at_the_size_cap_is_served(http: httpx.AsyncClient) -> None:
    query = "{ __typename }"
    body = await post(http, query + " " * (65536 - len(query)))
    assert body == {"data": {"__typename": "Query"}}


async def test_a_subscription_over_http_is_parsed_once(http: httpx.AsyncClient, parses: list[int]) -> None:
    """Strawberry finds the operation type from its own parse: no parse before it to tell a subscription."""
    assert refused(await post(http, "subscription { x }")) == "Subscriptions are served over WebSocket at /graphql."
    text = "#" + "subscription " * 4000  # the word, many times, in one comment (one token)
    query = "{ __typename } " + text
    assert await post(http, query) == {"data": {"__typename": "Query"}}
    assert parses == [len("subscription { x }"), len(query)]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({}, "No GraphQL query found in the request"),
        ({"query": "{ __typename }", "operationName": "Nope"}, 'Unknown operation named "Nope".'),
        ({"query": 5}, "The GraphQL operation's `query` must be a string or null, if provided."),
    ],
)
async def test_a_request_without_a_document_to_run_is_answered_400(
    http: httpx.AsyncClient, body: dict[str, Any], message: str
) -> None:
    """As Strawberry answers them: `execute_single` keeps its error mapping."""
    response = await http.post("/graphql", json=body)
    assert response.status_code == 400
    assert response.json()["error"] == {"code": "bad_request", "message": message, "details": None}


async def test_a_query_over_get_is_not_served(http: httpx.AsyncClient) -> None:
    response = await http.get("/graphql", params={"query": "{ __typename }"})
    assert response.status_code == 405


def type_chain(levels: int) -> str:
    """`__type` and `levels` of `ofType` below it, five scalars at each: six selections for eight tokens a level,
    the most selections a document's tokens buy (distinct names need no alias, and no pair overlaps)."""
    inner = ""
    for _ in range(levels):
        inner = f"ofType {{ name kind description specifiedByURL isOneOf {inner} }}"
    return f'__type(name: "Query") {{ name kind description specifiedByURL isOneOf {inner} }}'


def quantities(count: int) -> str:
    """A list literal of `count` tokens (commas are none) that validation reads value by value."""
    return 'quote(symbol: "TEA", quantity: [' + ",".join("1" for _ in range(count)) + "])"


@pytest.mark.serial  # times validation against a bound: run it with the CPU to itself
async def test_documents_at_the_bounds_are_validated_quickly(fresh_process: None, validations: Validations) -> None:
    """Each document is within the default shape bounds and close to one of them; the first is the slowest found
    (about 7 ms on an Apple M-series laptop). `GRAPHQL_MAX_DOCUMENT_LINES` is raised: the documents padded with
    newlines are over its default, and show that locating an error costs no more in a long document."""
    chained = "{ " + type_chain(98) + " " + quantities(186) + " }"  # 599 selections, 995 tokens
    wide = "{ " + " ".join(f"x{i}: __typename" for i in range(331)) + " }"  # 4 + 331 selections, 995 tokens
    repeated = "{ " + " ".join("x: __typename" for _ in range(45)) + " }"  # 990 pairs
    merged = "{ " + " ".join("x: __schema { t: types { n: name } }" for _ in range(26)) + " }"  # 3 x 325 pairs
    literals = "{ " + quantities(985) + " }"  # 997 tokens
    # Up to 100 errors, each located in the document: newlines are not tokens, and unused fragments are cheap ones.
    padded = "{ " + "\n" * 60000 + " ".join(f"n{i}" for i in range(110)) + " }"
    unused = "\n" * 50000 + " ".join(f"fragment F{i} on Query {{ a }}" for i in range(118)) + " { __typename }"
    # errors at two nodes each (a name defined twice), located by `get_locations`; named, or it is refused unvalidated
    operations = "\n" * 50000 + " ".join("query Q { __typename }" for _ in range(119))  # 595 selections
    directives = "{ __typename" + "\n" * 60000 + " @skip(if: false)" * 140 + " }"  # 983 tokens
    expected = (
        "root fields", "Int is a whole number", "Cannot query field", "error limit reached", "only one", "can only be used",
        "must have a selection of subfields",  # `quote` answers a `QuoteOut` object: no tokens are left to select into it
    )
    transport = httpx.ASGITransport(app=bare(graphql_max_document_lines=65536))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        for query in (chained, wide, repeated, merged, literals, padded, unused, operations, directives):
            assert shape_error(parse(query, max_tokens=1000), max_selections=600, max_overlaps=1000) is None
            validations.seconds.clear()
            for _ in range(BEST_OF):  # a busy machine slows a run, not the cost
                body = await post(http, query, "Q" if query is operations else None)
                assert all(any(text in e["message"] for text in expected) for e in body.get("errors", []))
            assert len(validations.seconds) == BEST_OF
            assert min(validations.seconds) < 0.05, validations.seconds


async def test_an_error_is_located_as_graphql_core_locates_it(http: httpx.AsyncClient) -> None:
    # graphql-core's breaks are \r\n, \n and \r; the others `str.splitlines` takes are not breaks to it
    for body in ("{ a }\r\n\r{\n b \r\n}\n\n  c #\r", "{ a }\n b", "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029{ a }\n\x85b", ""):
        indexed, plain = IndexedSource(body), Source(body)
        assert [indexed.get_location(at) for at in range(len(body) + 1)] == [
            plain.get_location(at) for at in range(len(body) + 1)
        ], repr(body)
    answer = await post(http, "{\n\r\n  __typename\r  nope }")
    assert answer["errors"][0]["locations"] == [{"line": 4, "column": 3}]


@pytest.mark.parametrize("debug", [False, True])
async def test_suggestions_are_given_only_with_debug_on(fresh_process: None, debug: bool) -> None:
    """A "Did you mean" compares the unknown name with every name of its type, up to 100 times a document."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bare(debug=debug)), base_url="http://t") as http:
        (error,) = (await post(http, "{ quot }"))["errors"]
    assert error["message"].startswith("Cannot query field 'quot' on type 'Query'.")
    assert ("Did you mean 'quote'?" in error["message"]) is debug


def near_misses(count: int) -> str:
    """`count` unknown fields, each a near miss of every field of a 100-field type."""
    return "{ " + " ".join(f"fieldnumbe{i}" for i in range(count)) + " }"


@pytest.mark.serial  # times validation against a bound: run it with the CPU to itself
def test_many_near_misses_on_a_wide_type_are_validated_quickly() -> None:
    """The most near misses the default bounds let reach validation: one more is refused before it."""
    fields = Settings.model_fields
    tokens, selections, overlaps = (
        fields[f"graphql_max_{bound}"].default for bound in ("tokens", "selections", "overlaps")
    )
    # each near miss is one token and one selection; `{ }` is two tokens, and the operation counts four selections
    count = min(tokens - 2, selections - 4)

    def refusal(query: str) -> str | None:
        document = parse(query, max_tokens=tokens)
        return shape_error(document, max_selections=selections, max_overlaps=overlaps)

    assert refusal(near_misses(count)) is None
    assert refusal(near_misses(count + 1)) is not None
    schema = build_schema("type Query { " + " ".join(f"field_number_{i}: Int" for i in range(100)) + " }")
    document = parse(near_misses(count))
    rules = tuple(specified_rules)
    seconds = cpu_seconds(lambda: validate_document(schema, document, rules, hide_suggestions=True), runs=BEST_OF)
    assert seconds < 0.05, seconds  # with suggestions computed, it is several times over


@pytest.mark.parametrize("hidden", [True, False])
def test_hidden_suggestions_are_never_computed(monkeypatch: pytest.MonkeyPatch, hidden: bool) -> None:
    """Counted, not timed: with suggestions hidden, nothing compares a name with the names it could have meant.
    Shown, every place graphql-core suggests from is reached, so no count is empty because its place was missed."""
    from importlib import import_module

    rules = ("fields_on_correct_type", "known_argument_names", "known_type_names")
    names = (*(f"graphql.validation.rules.{rule}" for rule in rules), "graphql.utilities.validate_input_value")
    places = tuple(import_module(name) for name in (*names, "graphql.type.definition"))
    calls: dict[str, list[str]] = {place.__name__: [] for place in places}
    for place in places:
        original = place.suggestion_list

        def counted(name: str, options: Any, seen: list[str] = calls[place.__name__], original: Any = original) -> Any:
            seen.append(name)
            return original(name, options)

        monkeypatch.setattr(place, "suggestion_list", counted)
    schema = build_schema("input Limit { most: Int } enum Colour { RED } type Query { f(limit: Limit, colour: Colour): Int }")
    # an unknown field, argument, type, input field and enum value, each a near miss
    document = parse("{ g f(limt: null) ...on Quer { f } f(limit: { mots: 1 }) f(colour: RDE) }")
    validate_document(schema, document, tuple(specified_rules), hide_suggestions=hidden)
    if hidden:
        assert all(seen == [] for seen in calls.values()), calls
    else:
        assert all(seen != [] for seen in calls.values()), calls


async def test_a_lone_surrogate_is_a_syntax_error(http: httpx.AsyncClient) -> None:
    response = await http.post(
        "/graphql", content=b'{"query": "{ __typename } \\ud800"}', headers={"content-type": "application/json"}
    )
    assert response.status_code == 200, response.text
    assert refused(response.json()).startswith("Syntax Error")


def test_documents_are_validated_with_strawberrys_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """`validate_document` is Strawberry's, with suggestions hidden: a Strawberry that adds a rule fails here."""
    import strawberry.schema.schema as strawberry_schema

    import bast._graphql_shape as shape

    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(strawberry_schema, "validate", lambda *args, **kwargs: seen.append(args[2]) or [])
    monkeypatch.setattr(shape, "validate", lambda *args, **kwargs: seen.append(args[2]) or [])
    schema, document = build_schema("type Query { a: Int }"), parse("{ a }")
    strawberry_schema.validate_document(schema, document, tuple(specified_rules))
    shape.validate_document(schema, document, tuple(specified_rules), hide_suggestions=True)
    assert seen[0] == seen[1] and len(seen[0]) > len(specified_rules)


def test_errors_at_several_nodes_are_located_as_graphql_core_locates_them() -> None:
    from graphql.language.location import get_locations

    import bast._graphql_shape as shape

    assert get_locations is shape._get_locations  # pyright: ignore[reportPrivateUsage]
    assert shape._graphql_get_locations.__module__ == "graphql.language.location"  # pyright: ignore[reportPrivateUsage]
    body = "{ a }\r\n\r{\n b \r\n}\n\n  c #\r"
    positions = list(range(len(body) + 1))
    indexed = [(IndexedSource(body), at) for at in reversed(positions)]
    plain = [(Source(body), at) for at in reversed(positions)]
    assert get_locations(indexed) == get_locations(plain) == [Source(body).get_location(at) for at in reversed(positions)]


async def test_ordinary_documents_are_served(http: httpx.AsyncClient, validations: Validations) -> None:
    body = await post(http, '{ quote(symbol: "TEA", quantity: 2) { symbol total } }')
    assert body == {"data": {"quote": {"symbol": "TEA", "total": "5.00"}}}
    full = get_introspection_query(
        descriptions=True, specified_by_url=True, directive_is_repeatable=True, schema_description=True,
        input_value_deprecation=True,
    )
    body = await post(http, full)  # what GraphiQL sends
    assert "errors" not in body and body["data"]["__schema"]["queryType"]["name"] == "Query"
    assert len(validations.seconds) == 2


@pytest.mark.parametrize(
    ("setting", "value", "query"),
    [
        ("graphql_max_document_bytes", 30, "{ a: __typename b: __typename }"),  # 31 bytes
        ("graphql_max_tokens", 7, "{ a: __typename b: __typename }"),  # 8 tokens
        ("graphql_max_selections", 6, "{ a: __typename b: __typename c: __typename }"),  # 4 + 3
        ("graphql_max_overlaps", 2, "{ x: __typename x: __typename x: __typename }"),  # 3 pairs
    ],
)
async def test_each_bound_follows_its_setting(fresh_process: None, setting: str, value: int, query: str) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bare(**{setting: value})), base_url="http://t") as c:
        refused(await post(c, query))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bare(**{setting: value + 1})), base_url="http://t"
    ) as c:
        assert "errors" not in await post(c, query)


async def test_raised_bounds_let_the_crafted_case_through_to_validation(
    fresh_process: None, validations: Validations
) -> None:
    app = bare(
        graphql_max_tokens=10**6, graphql_max_selections=10**6, graphql_max_overlaps=10**6, graphql_max_root_fields=10**6
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        body = await post(client, HTTP_DOCUMENTS["263 fragments of one alias"])
    assert body == {"data": {"x": "Query"}}
    assert len(validations.seconds) == 1


@pytest.mark.parametrize(
    ("setting", "lowest"),
    [("graphql_max_document_bytes", 1), ("graphql_max_tokens", 1), ("graphql_max_selections", 1),
     ("graphql_max_overlaps", 0)],
)
def test_each_bound_has_a_floor(setting: str, lowest: int) -> None:
    assert getattr(Settings(**{setting: lowest}), setting) == lowest
    with pytest.raises(ConfigurationError):
        Settings(**{setting: lowest - 1})
