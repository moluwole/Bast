"""The bound on a GraphQL document's shape (`bast._graphql_shape`), checked before validation on both doors:
how selections and overlapping pairs are counted, and that the walk stays cheap whatever the document."""

import time
from collections.abc import AsyncIterator, Callable
from typing import Any, Final

import httpx
import pytest
from graphql import get_introspection_query, parse

from bast import Bast, Settings
from bast import graphql as graphql_door
from bast._graphql_shape import shape_error
from tests.support.crafted_documents import crafted
from tests.support.validations import Validations

BARE: Final = "tests.apps.bare"
HTTP_DOCUMENTS: Final = crafted("{ %s }", "Query", "__typename")

WIDE = 10**9  # a bound no test document reaches


def selections_error(query: str, limit: int) -> str | None:
    return shape_error(parse(query), max_selections=limit, max_overlaps=WIDE)


def overlaps_error(query: str, limit: int) -> str | None:
    return shape_error(parse(query), max_selections=WIDE, max_overlaps=limit)


def at_bound(check: Callable[[str, int], str | None], query: str, count: int) -> None:
    """`query` counts exactly `count`: allowed at `count`, refused at `count - 1`."""
    assert check(query, count) is None
    assert check(query, count - 1) is not None


# --- selections ------------------------------------------------------------------------------------


def test_fields_are_selections() -> None:
    at_bound(selections_error, "{ a b { c } }", 3)


def test_an_inline_fragment_and_its_fields_count() -> None:
    at_bound(selections_error, "{ ... on Query { a b } }", 3)


def test_a_fragment_counts_where_it_is_defined_and_again_at_every_spread() -> None:
    # x and y (2), the spreads (2), the fragment expanded at each (2 x 2), and its own definition (2)
    at_bound(selections_error, "{ x { ...F } y { ...F } } fragment F on T { a b }", 2 + 2 + 2 * 2 + 2)


def test_an_unused_fragment_still_counts() -> None:
    at_bound(selections_error, "{ a } fragment F on Query { b c }", 3)


def test_every_operation_counts() -> None:
    at_bound(selections_error, "query A { a } query B { b c }", 3)


def test_a_fragment_spread_inside_itself_is_not_expanded_again() -> None:
    # Validation's NoFragmentCycles reports the cycle; the walk only has to end.
    assert selections_error("{ ...A } fragment A on Query { a ...A }", 10) is None
    assert selections_error("{ ...A } fragment A on Query { x { ...B } } fragment B on T { y { ...A } }", 20) is None


def test_an_unknown_fragment_counts_its_spread_only() -> None:
    at_bound(selections_error, "{ a ...Missing }", 2)


def test_exponential_fragment_expansion_is_refused_quickly() -> None:
    # each fragment spreads the next under two fields: 2^40 selections once expanded
    chain = " ".join(f"fragment F{i} on T {{ a {{ ...F{i + 1} }} b {{ ...F{i + 1} }} }}" for i in range(40))
    query = "{ ...F0 } " + chain + " fragment F40 on T { z }"
    started = time.perf_counter()
    assert selections_error(query, 1000) is not None
    assert time.perf_counter() - started < 0.05


# --- overlaps -------------------------------------------------------------------------------------


def test_fields_sharing_a_response_name_are_pairs() -> None:
    at_bound(overlaps_error, "{ x: a x: b x: c }", 3)  # 3 fields, 3 pairs
    assert overlaps_error("{ a b c d }", 0) is None  # distinct names: nothing to compare


def test_an_alias_and_a_field_name_share_a_response_name() -> None:
    at_bound(overlaps_error, "{ a a: b }", 1)


def test_fields_from_fragments_overlap_at_the_place_they_are_spread() -> None:
    # at the root: x three times (3 pairs) and three spreads (3 pairs); each definition alone holds one x
    at_bound(overlaps_error, "{ ...A ...B ... on Query { ...C } } fragment A on Query { x } "
             "fragment B on Query { x } fragment C on Query { x }", 6)


def test_fragment_spreads_at_one_place_are_pairs() -> None:
    query = "{ " + " ".join(f"...F{i}" for i in range(5)) + " } " + " ".join(
        f"fragment F{i} on Query {{ f{i} }}" for i in range(5)
    )
    at_bound(overlaps_error, query, 10)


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
    started = time.perf_counter()
    error = shape_error(
        document,
        max_selections=defaults["graphql_max_selections"].default,
        max_overlaps=defaults["graphql_max_overlaps"].default,
    )
    assert error is not None or name == "token flood"
    assert time.perf_counter() - started < 0.01  # the walk stops at the first bound it passes


def test_messages_name_the_bound() -> None:
    assert selections_error("{ a b c }", 2) == "This document has more than 2 selections once its fragments are expanded"
    assert overlaps_error("{ x: a x: b }", 0) == (
        "This document has more than 0 pairs of overlapping selections to compare (fields with one response name, "
        "or fragment spreads, at one place once its fragments are expanded)"
    )


def test_the_default_bounds() -> None:
    fields = Settings.model_fields
    assert fields["graphql_max_tokens"].default == 5000
    assert fields["graphql_max_selections"].default == 1000
    assert fields["graphql_max_overlaps"].default == 2000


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


async def post(client: httpx.AsyncClient, query: str) -> dict[str, Any]:
    response = await client.post("/graphql", json={"query": query})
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


@pytest.mark.parametrize("name", sorted(HTTP_DOCUMENTS))
async def test_a_crafted_document_is_refused_over_http_unvalidated(
    http: httpx.AsyncClient, validations: Validations, name: str
) -> None:
    message = refused(await post(http, HTTP_DOCUMENTS[name]))
    assert validations.seconds == []  # refused before graphql-core validated it
    if name == "token flood":
        assert "Document contains more than 5000 tokens" in message
    else:
        assert message.startswith("This document has more than")


async def test_the_token_cap_also_bounds_the_subscription_check(
    http: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A document naming `subscription` is parsed once more to tell a subscription (`_is_subscription`).
    caps: list[object] = []
    original = graphql_door.parse

    def spy(source: str, **options: Any) -> Any:
        caps.append(options.get("max_tokens"))
        return original(source, **options)

    monkeypatch.setattr(graphql_door, "parse", spy)
    flood = "subscription S { " + " ".join(f"x{i}: __typename" for i in range(2600)) + " }"
    assert "Document contains more than 5000 tokens" in refused(await post(http, flood))
    assert caps and set(caps) == {5000}  # each pre-parse (Strawberry's view calls it twice) stops there too


async def test_documents_at_the_bounds_are_validated_quickly(http: httpx.AsyncClient, validations: Validations) -> None:
    wide = "{ " + " ".join(f"x{i}: __typename" for i in range(1000)) + " }"  # 1000 selections
    repeated = "{ " + " ".join("x: __typename" for _ in range(63)) + " }"  # 1953 pairs
    merged = "{ " + " ".join("x: __schema { t: types { n: name } }" for _ in range(37)) + " }"  # 3 x 666 pairs
    for query in (wide, repeated, merged):
        assert shape_error(parse(query), max_selections=1000, max_overlaps=2000) is None
        validations.seconds.clear()
        for _ in range(3):  # the best of three: a busy machine slows one run, not the cost
            body = await post(http, query)
            assert "errors" not in body or all("root fields" in error["message"] for error in body["errors"])
        assert len(validations.seconds) == 3
        assert min(validations.seconds) < 0.05, validations.seconds


async def test_ordinary_documents_are_served(http: httpx.AsyncClient, validations: Validations) -> None:
    body = await post(http, '{ quote(symbol: "TEA", quantity: 2) }')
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
        ("graphql_max_tokens", 7, "{ a: __typename b: __typename }"),  # 8 tokens
        ("graphql_max_selections", 2, "{ a: __typename b: __typename c: __typename }"),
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
