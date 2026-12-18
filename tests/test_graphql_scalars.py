"""The GraphQL `Decimal`, `BigInt` and `Int` scalars (tests/apps/typed_scalars.py, served over the GraphQL door)."""

import logging
import os
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Bast, Settings
from bast.graphql import _INT_WARNED, build_schema  # pyright: ignore[reportPrivateUsage]
from bast.database import engine as bast_db
from bast.models import registry
from tests.conftest import ALL_FEATURES

APP_MODULE = "tests.apps.typed_scalars"
SECRET = "graphql-scalars-tests-secret-key-at-least-32-bytes"


@pytest.fixture
async def client(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/scalars.db"
    sys.modules.pop(APP_MODULE, None)
    app = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=Settings(database_url=url, app_key=SECRET))  # pyright: ignore[reportArgumentType]
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def gql(client: httpx.AsyncClient, query: str, **variables: Any) -> dict[str, Any]:
    response = await client.post("/graphql", json={"query": query, "variables": variables})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_schema_has_decimal_scalar(client: httpx.AsyncClient) -> None:
    body = await gql(client, "{ __type(name: \"Decimal\") { kind description } }")
    assert body["data"]["__type"]["kind"] == "SCALAR"
    assert body["data"]["__type"]["description"]
    ledger = await gql(client, '{ __type(name: "Ledger") { fields { name type { kind ofType { name } } } } }')
    amount = next(f for f in ledger["data"]["__type"]["fields"] if f["name"] == "amount")
    assert amount["type"]["ofType"]["name"] == "Decimal"
    mutation = await gql(client, '{ __schema { mutationType { fields { name args { name type { kind ofType { name } } } } } } }')
    echo = next(f for f in mutation["data"]["__schema"]["mutationType"]["fields"] if f["name"] == "echoDecimal")
    assert echo["args"][0]["type"]["ofType"]["name"] == "Decimal"


async def test_decimal_round_trip(client: httpx.AsyncClient) -> None:
    literal = await gql(client, 'mutation { echoDecimal(value: "12345678901234567.89") }')
    assert literal["data"]["echoDecimal"] == "12345678901234567.89"
    variable = await gql(
        client, "mutation($v: Decimal!) { echoDecimal(value: $v) }", v="12345678901234567.89"
    )
    assert variable["data"]["echoDecimal"] == "12345678901234567.89"
    integer = await gql(client, "mutation { echoDecimal(value: 12) }")
    assert integer["data"]["echoDecimal"] == "12"


@pytest.mark.parametrize("sent", ["1.5", '"NaN"', '"-Infinity"', '"abc"', "true"])
async def test_decimal_refusals_literal(client: httpx.AsyncClient, sent: str) -> None:
    body = await gql(client, f"mutation {{ echoDecimal(value: {sent}) }}")
    assert body.get("data") is None
    assert [e["extensions"]["code"] for e in body["errors"]] == ["bad_request"]


@pytest.mark.parametrize("sent", [1.5, "NaN", "-Infinity", "abc", True])
async def test_decimal_refusals_variable(client: httpx.AsyncClient, sent: Any) -> None:
    body = await gql(client, "mutation($v: Decimal!) { echoDecimal(value: $v) }", v=sent)
    assert body.get("data") is None
    assert [e["extensions"]["code"] for e in body["errors"]] == ["bad_request"]


async def test_decimal_output_has_no_exponent(client: httpx.AsyncClient) -> None:
    body = await gql(client, "mutation { exponentDecimals }")
    assert body["data"]["exponentDecimals"] == ["1000", "0.0000000000"]


async def test_model_decimal_field(client: httpx.AsyncClient) -> None:
    made = await gql(
        client,
        'mutation { createLedger(minor: "1", amount: "1.25") { id amount } }',
    )
    assert made.get("errors") is None, made
    assert made["data"]["createLedger"]["amount"] == "1.25"


async def _fields(client: httpx.AsyncClient, type_name: str, kind: str = "fields") -> dict[str, Any]:
    body = await gql(
        client,
        f'{{ __type(name: "{type_name}") {{ {kind} {{ name type {{ kind name ofType {{ kind name ofType {{ kind name ofType {{ name }} }} }} }} }} }} }}',
    )
    return {item["name"]: item["type"] for item in body["data"]["__type"][kind]}


def _named(tp: dict[str, Any]) -> tuple[str, bool]:
    """(innermost name, whether the type is non-null at the top)."""
    top = tp["kind"] == "NON_NULL"
    while tp.get("name") is None:
        tp = tp["ofType"]
    return tp["name"], top


async def test_schema_has_bigint_scalar(client: httpx.AsyncClient) -> None:
    body = await gql(client, '{ __type(name: "BigInt") { kind description } }')
    assert body["data"]["__type"]["kind"] == "SCALAR"
    assert body["data"]["__type"]["description"]
    ledger = await _fields(client, "Ledger")
    assert _named(ledger["minor"]) == ("BigInt", True)
    assert _named(ledger["maybeMinor"]) == ("BigInt", False)
    assert _named(ledger["count"]) == ("Int", True)
    line = await _fields(client, "LedgerLineInput", "inputFields")
    assert _named(line["minor"]) == ("BigInt", True)
    body = await gql(
        client, '{ __schema { mutationType { fields { name type { kind name ofType { kind name ofType { name } } } '
        'args { name type { kind name ofType { kind name ofType { kind name ofType { name } } } } } } } } }'
    )
    fields = {f["name"]: f for f in body["data"]["__schema"]["mutationType"]["fields"]}
    echo = fields["echoBigints"]["args"][0]["type"]
    assert echo["kind"] == "NON_NULL"
    assert echo["ofType"]["kind"] == "LIST"
    assert echo["ofType"]["ofType"]["kind"] == "NON_NULL"
    assert echo["ofType"]["ofType"]["ofType"]["name"] == "BigInt"
    assert _named(fields["echoBigint"]["args"][0]["type"]) == ("BigInt", True)
    out = fields["echoBigints"]["type"]  # a root field is nullable: `[BigInt!]`
    assert out["kind"] == "LIST"
    assert out["ofType"]["kind"] == "NON_NULL"
    assert out["ofType"]["ofType"]["name"] == "BigInt"


async def test_as_string_field(client: httpx.AsyncClient) -> None:
    ledger = await _fields(client, "Ledger")
    assert _named(ledger["shown"]) == ("String", True)
    assert _named(ledger["amount"]) == ("Decimal", True)
    body = await gql(
        client, '{ __schema { mutationType { fields { name type { kind name ofType { name } } '
        'args { name type { kind name ofType { kind name ofType { name } } } } } } } }'
    )
    fields = {f["name"]: f for f in body["data"]["__schema"]["mutationType"]["fields"]}
    assert _named(fields["echoShown"]["args"][0]["type"]) == ("String", True)
    assert _named(fields["echoShown"]["type"]) == ("String", False)
    create = {a["name"]: a["type"] for a in fields["createLedger"]["args"]}
    assert _named(create["shown"])[0] == "String"
    made = await gql(client, 'mutation { createLedger(minor: "1", amount: "1", shown: "2.5") { shown } }')
    assert made.get("errors") is None, made
    assert made["data"]["createLedger"]["shown"] == "2.50"
    echoed = await gql(client, 'mutation { echoShown(value: "1E+3") }')
    assert echoed.get("errors") is None, echoed
    assert echoed["data"]["echoShown"] == "1000"


async def test_list_filter_uses_bigint(client: httpx.AsyncClient) -> None:
    body = await gql(
        client,
        '{ __schema { queryType { fields { name args { name type { kind name ofType { name } } } } } } }',
    )
    fields = {f["name"]: f for f in body["data"]["__schema"]["queryType"]["fields"]}
    args = {a["name"]: a["type"] for a in fields["ledgers"]["args"]}
    assert args["minor"]["name"] == "BigInt"


async def test_list_filter_types_follow_the_field(client: httpx.AsyncClient) -> None:
    body = await gql(
        client,
        '{ __schema { queryType { fields { name args { name type { kind name ofType { name } } } } } } }',
    )
    fields = {f["name"]: f for f in body["data"]["__schema"]["queryType"]["fields"]}
    args = {a["name"]: a["type"]["name"] for a in fields["ledgers"]["args"]}
    assert args["shown"] == "String"  # `AsString`: one field, one GraphQL type
    assert args["minor"] == "BigInt"
    assert args["small"] == "Int"
    assert args["amount"] == "Decimal"


async def test_list_filter_on_an_as_string_field(client: httpx.AsyncClient) -> None:
    for shown in ("2.5", "3"):
        made = await gql(client, f'mutation {{ createLedger(minor: "1", amount: "1", shown: "{shown}") {{ id }} }}')
        assert made.get("errors") is None, made
    found = await gql(client, '{ ledgers(shown: "2.50") { items { shown } } }')
    assert found.get("errors") is None, found
    assert found["data"]["ledgers"]["items"] == [{"shown": "2.50"}]


async def test_bigint_round_trip(client: httpx.AsyncClient) -> None:
    top = await gql(client, 'mutation { echoBigint(value: "9223372036854775807") }')
    assert top["data"]["echoBigint"] == "9223372036854775807"
    low = await gql(client, "mutation($v: BigInt!) { echoBigint(value: $v) }", v=-(2**63))
    assert low["data"]["echoBigint"] == "-9223372036854775808"
    many = await gql(client, 'mutation { echoBigints(values: ["1", 2, "9223372036854775807"]) }')
    assert many["data"]["echoBigints"] == ["1", "2", "9223372036854775807"]
    entry = await gql(client, 'mutation { entry(item: {minor: "9223372036854775807", amount: "1.5"}) { minor amount } }')
    assert entry.get("errors") is None, entry
    assert entry["data"]["entry"] == {"minor": "9223372036854775807", "amount": "1.5"}
    made = await gql(client, 'mutation { createLedger(minor: "9223372036854775807", amount: "1") { id minor maybeMinor } }')
    assert made["data"]["createLedger"]["minor"] == "9223372036854775807"
    listed = await gql(client, "{ ledgers { items { minor } } }")
    assert listed["data"]["ledgers"]["items"][0]["minor"] == "9223372036854775807"
    filtered = await gql(client, '{ ledgers(minor: "9223372036854775807") { items { minor } } }')
    assert [row["minor"] for row in filtered["data"]["ledgers"]["items"]] == ["9223372036854775807"]
    small = await gql(client, 'mutation { createLedger(minor: 1, amount: "1") { minor } }')
    assert small.get("errors") is None, small
    assert small["data"]["createLedger"]["minor"] == "1"


@pytest.mark.parametrize("sent", ['"9223372036854775808"', "1.5", '"1.0"', '"1e3"', "true"])
async def test_bigint_refusals_literal(client: httpx.AsyncClient, sent: str) -> None:
    body = await gql(client, f"mutation {{ echoBigint(value: {sent}) }}")
    assert body.get("data") is None
    assert [e["extensions"]["code"] for e in body["errors"]] == ["bad_request"]


@pytest.mark.parametrize("sent", ["9223372036854775808", 1.5, "1.0", "1e3", True, 2**63])
async def test_bigint_refusals_variable(client: httpx.AsyncClient, sent: Any) -> None:
    body = await gql(client, "mutation($v: BigInt!) { echoBigint(value: $v) }", v=sent)
    assert body.get("data") is None
    assert [e["extensions"]["code"] for e in body["errors"]] == ["bad_request"]


def test_bigint_scalar_refusal_holds_no_value() -> None:
    from bast.graphql import ScalarRefused, _parse_bigint  # pyright: ignore[reportPrivateUsage]

    with pytest.raises(ScalarRefused) as caught:
        _parse_bigint("98765432109876543210")
    assert "98765432109876543210" not in caught.value.reason
    assert caught.value.scalar == "BigInt"


_INT_RULE = "an Int is a whole number from -2147483648 to 2147483647"
_DECIMAL_RULE = "a Decimal is a decimal string or an integer"
_BIGINT_RULE = "a BigInt is a whole number from -9223372036854775808 to 9223372036854775807, as a string or an integer"


def _only_error(body: dict[str, Any]) -> dict[str, Any]:
    assert body.get("data") is None, body
    assert len(body["errors"]) == 1, body
    error: dict[str, Any] = body["errors"][0]
    assert error["extensions"]["code"] == "bad_request"
    return error


@pytest.mark.parametrize(
    ("field", "scalar", "literal", "variable", "rule", "secret"),
    [
        ("echoInt", "Int!", "3000000000", 3000000000, _INT_RULE, "3000000000"),
        ("echoDecimal", "Decimal!", "1.5", 1.5, _DECIMAL_RULE, "1.5"),
        ("echoBigint", "BigInt!", '"98765432109876543210"', "98765432109876543210", _BIGINT_RULE, "98765432109876543210"),
    ],
)
async def test_int_refusals_name_argument(
    client: httpx.AsyncClient, field: str, scalar: str, literal: str, variable: Any, rule: str, secret: str
) -> None:
    sent = await gql(client, f"mutation {{ {field}(value: {literal}) }}")
    error = _only_error(sent)
    assert error["message"] == f"Argument 'value': {rule}"
    assert secret not in str(sent)
    sent = await gql(client, f"mutation($v: {scalar}) {{ {field}(value: $v) }}", v=variable)
    error = _only_error(sent)
    assert error["message"] == f"Variable '$v': {rule}"
    assert secret not in str(sent)


async def test_refusal_in_input_object_names_argument(client: httpx.AsyncClient) -> None:
    sent = await gql(client, 'mutation { entry(item: {minor: "98765432109876543210", amount: "1"}) { minor } }')
    assert _only_error(sent)["message"] == f"Argument 'item': {_BIGINT_RULE}"
    assert "98765432109876543210" not in str(sent)
    sent = await gql(client, 'mutation { echoBigints(values: ["1", "98765432109876543210"]) }')
    assert _only_error(sent)["message"] == f"Argument 'values': {_BIGINT_RULE}"
    sent = await gql(
        client,
        "mutation($i: LedgerLineInput!) { entry(item: $i) { minor } }",
        i={"minor": "98765432109876543210", "amount": "1"},
    )
    assert _only_error(sent)["message"] == f"Variable '$i': {_BIGINT_RULE}"
    assert "98765432109876543210" not in str(sent)
    sent = await gql(client, 'mutation { createLedger(amount: "1", minor: "98765432109876543210") { id } }')
    assert _only_error(sent)["message"] == f"Argument 'minor': {_BIGINT_RULE}"
    sent = await gql(client, "mutation($v: Int! = 3000000000) { echoInt(value: $v) }")
    assert _only_error(sent)["message"] == f"Variable '$v': {_INT_RULE}"
    assert "3000000000" not in str(sent)


async def test_int_refusal_beside_other_arguments(client: httpx.AsyncClient) -> None:
    sent = await gql(client, 'mutation { createLedger(minor: "1", amount: "1", count: 3000000000) { id } }')
    assert _only_error(sent)["message"] == f"Argument 'count': {_INT_RULE}"
    assert "3000000000" not in str(sent)


async def test_int_refusal_of_a_list_names_no_argument(client: httpx.AsyncClient) -> None:
    """graphql-core coerces a list or object literal for a scalar from a copy that has no location: the message is
    the rule alone, still without the value."""
    sent = await gql(client, "mutation { echoInt(value: [3000000000]) }")
    assert _only_error(sent)["message"] == _INT_RULE[:1].upper() + _INT_RULE[1:]
    assert "3000000000" not in str(sent)


async def test_refused_variable_used_twice(client: httpx.AsyncClient) -> None:
    sent = await gql(client, "mutation($v: Int!) { a: echoInt(value: $v) b: echoInt(value: $v) }", v=3000000000)
    assert _only_error(sent)["message"] == f"Variable '$v': {_INT_RULE}"
    assert "3000000000" not in str(sent)


async def test_int_output_past_32_bits(client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        body = await gql(client, "{ bigIntResult }")
    assert body["data"] == {"bigIntResult": None}
    assert len(body["errors"]) == 1, body
    error = body["errors"][0]
    assert error["extensions"]["code"] == "internal_error"
    assert error["message"] == "The value of Query.bigIntResult does not fit Int"
    assert str(2**40) not in str(body)
    warnings = [r for r in caplog.records if r.name == "bast.graphql" and r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "Query.bigIntResult" in warnings[0].getMessage()
    assert str(2**40) not in caplog.text


async def test_resolver_error_mentioning_int_is_left_alone(client: httpx.AsyncClient) -> None:
    body = await gql(client, "{ ownIntError }")
    assert len(body["errors"]) == 1, body
    error = body["errors"][0]
    assert error["message"] == "Int cannot represent a thing of mine"
    assert error["extensions"]["code"] == "validation_error"


async def test_bigint_output_past_64_bits(client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        body = await gql(client, "{ bigIntOverflow }")
    assert body["data"] == {"bigIntOverflow": None}
    assert len(body["errors"]) == 1, body
    error = body["errors"][0]
    assert error["extensions"]["code"] == "internal_error"
    assert error["message"] == "The value of Query.bigIntOverflow does not fit BigInt"
    assert str(2**63) not in str(body)
    assert "Query.bigIntOverflow" in caplog.text
    assert str(2**63) not in caplog.text


async def test_int_input_coercions_unchanged(client: httpx.AsyncClient) -> None:
    for sent in ("1", "-1", "2147483647", "-2147483648"):
        body = await gql(client, f"mutation {{ echoInt(value: {sent}) }}")
        assert body.get("errors") is None, body
        assert body["data"]["echoInt"] == int(sent)
    body = await gql(client, "mutation($v: Int!) { echoInt(value: $v) }", v=2147483647)
    assert body["data"]["echoInt"] == 2147483647
    error = _only_error(await gql(client, "mutation { echoInt(value: 1.0) }"))
    assert error["message"] == f"Argument 'value': {_INT_RULE}"
    error = _only_error(await gql(client, 'mutation { echoInt(value: "1") }'))
    assert error["message"] == f"Argument 'value': {_INT_RULE}"


async def test_int_stays_built_in(client: httpx.AsyncClient) -> None:
    body = await gql(client, '{ __type(name: "Int") { kind name description specifiedByURL } }')
    assert body["data"]["__type"] == {
        "kind": "SCALAR",
        "name": "Int",
        "description": (
            "The `Int` scalar type represents non-fractional signed whole numeric values. "
            "Int can represent values between -(2^31) and 2^31 - 1."
        ),
        "specifiedByURL": None,
    }
    transport: Any = client._transport  # pyright: ignore[reportPrivateUsage]
    sdl: str = transport.app.graphql_schema.as_str()
    assert "scalar Int" not in sdl
    assert "count: Int!" in sdl


def test_graphql_core_int_wording_is_pinned() -> None:
    """Bast recognises graphql-core's `Int` refusals by their opening words (`_INT_REFUSED`): an upgrade that
    rewords them fails here, not silently in the doors."""
    from graphql import GraphQLError, GraphQLInt, parse_const_value

    from bast.graphql import _INT_REFUSED  # pyright: ignore[reportPrivateUsage]

    coerce_input = GraphQLInt.coerce_input_value
    coerce_literal = GraphQLInt.coerce_input_literal
    coerce_output = GraphQLInt.coerce_output_value
    assert coerce_input is not None and coerce_literal is not None and coerce_output is not None
    refusals = [
        lambda: coerce_input(3000000000),
        lambda: coerce_input(1.5),
        lambda: coerce_input("1"),
        lambda: coerce_literal(parse_const_value("3000000000")),
        lambda: coerce_literal(parse_const_value("1.0")),
        lambda: coerce_literal(parse_const_value('"1"')),
        lambda: coerce_output(2**40),
        lambda: coerce_output("abc"),
    ]
    for refuse in refusals:
        with pytest.raises(GraphQLError) as caught:
            refuse()
        assert caught.value.message.startswith(_INT_REFUSED), caught.value.message
        assert caught.value.original_error is None


# --- the start-up check of a plain `int` field shown as Int ---------------------------------------------------------

INT_WARNING = (
    "{} is a 64-bit int shown as GraphQL Int (32 bits): declare it bast.types.BigInt, or Int32 to accept the limit"
)


@pytest.fixture
def warned_once() -> Iterator[None]:
    """The process-wide set of fields already warned about, empty for the test and restored after it."""
    saved = set(_INT_WARNED)
    _INT_WARNED.clear()
    try:
        yield
    finally:
        _INT_WARNED.clear()
        _INT_WARNED.update(saved)


def _build(module: str, tmp_path: Path, doors: list[str] | None = None) -> Bast:
    sys.modules.pop(module, None)
    url = f"sqlite+aiosqlite:///{tmp_path}/startup.db"
    return Bast(modules=[module], features=ALL_FEATURES, doors=doors, settings=Settings(database_url=url, app_key=SECRET))  # pyright: ignore[reportArgumentType]


def _graphql_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "bast.graphql" and r.levelno == logging.WARNING]


async def test_startup_warns_for_int_field(
    tmp_path: Path, fresh_process: None, warned_once: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        app = _build(APP_MODULE, tmp_path)
    try:
        assert _graphql_warnings(caplog) == [INT_WARNING.format("Ledger.count")]
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


async def test_no_warning_for_bigint_int32_keys(
    tmp_path: Path, fresh_process: None, warned_once: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        app = _build("tests.apps.int_keys", tmp_path)
    try:
        assert _graphql_warnings(caplog) == [INT_WARNING.format("Crate.count")]  # not id, organization_id, rack_id
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


async def test_no_warning_for_bigint_int32(
    tmp_path: Path, fresh_process: None, warned_once: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        app = _build(APP_MODULE, tmp_path)
    try:
        text = " ".join(_graphql_warnings(caplog))
        assert "minor" not in text
        assert "small" not in text
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


async def test_warning_once_per_process(
    tmp_path: Path, fresh_process: None, warned_once: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        app = _build(APP_MODULE, tmp_path)
        build_schema(app.specs)
    try:
        assert _graphql_warnings(caplog) == [INT_WARNING.format("Ledger.count")]
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


async def test_no_warning_for_unserved_model_or_hidden_field(
    tmp_path: Path, fresh_process: None, warned_once: None, caplog: pytest.LogCaptureFixture
) -> None:
    """A model served on no door has no GraphQL type, and a hidden field is not in the type that is."""
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        app = _build("tests.apps.int_keys", tmp_path)
    try:
        text = " ".join(_graphql_warnings(caplog))
        assert "Unserved" not in text
        assert "Secret" not in text
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


async def test_no_warning_with_graphql_door_off(
    tmp_path: Path, fresh_process: None, warned_once: None, caplog: pytest.LogCaptureFixture
) -> None:
    """`doors=["rest"]` serves no GraphQL, so a plain `int` is not shown as `Int` to anyone."""
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        app = _build(APP_MODULE, tmp_path, doors=["rest"])
    try:
        assert _graphql_warnings(caplog) == []
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


async def test_warning_with_only_graphql_door(
    tmp_path: Path, fresh_process: None, warned_once: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        app = _build(APP_MODULE, tmp_path, doors=["graphql"])
    try:
        assert _graphql_warnings(caplog) == [INT_WARNING.format("Ledger.count")]
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


async def test_a_decimal_variable_integer_past_64_bits_is_read_exactly(client: httpx.AsyncClient) -> None:
    """The GraphQL door decodes a request with the standard library's `json` (Strawberry's), which keeps an integer
    past 64 bits exact: a `Decimal` variable reads it as the integer it is, as a string and a literal are."""
    big = 123456789012345678901234
    for sent in (big, str(big)):
        variable = await gql(client, "mutation($v: Decimal!) { echoDecimal(value: $v) }", v=sent)
        assert variable["data"]["echoDecimal"] == str(big)
    literal = await gql(client, f"mutation {{ echoDecimal(value: {big}) }}")
    assert literal["data"]["echoDecimal"] == str(big)


@pytest.mark.parametrize("sent", [10**999, -(10**998)], ids=["1000-digits", "minus-999-digits"])
async def test_a_decimal_variable_integer_at_the_limit_is_read(client: httpx.AsyncClient, sent: int) -> None:
    body = await gql(client, "mutation($v: Decimal!) { echoDecimal(value: $v) }", v=sent)
    assert body["data"]["echoDecimal"] == str(sent)


@pytest.mark.parametrize("sent", [10**1000, -(10**999), 7 * 10**4000], ids=["1001-digits", "minus-1000-digits", "4001-digits"])
async def test_a_decimal_variable_integer_past_the_limit_is_refused(client: httpx.AsyncClient, sent: int) -> None:
    body = await gql(client, "mutation($v: Decimal!) { echoDecimal(value: $v) }", v=sent)
    assert body.get("data") is None
    assert [e["message"] for e in body["errors"]] == [
        "Variable '$v': a Decimal is at most 1000 characters written out, without an exponent"
    ]
    assert "0" * 50 not in str(body)


async def test_many_values_past_int_cost_about_what_graphql_itself_spends_on_them(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """300 aliases of an optional `Int` over 100 rows past 32 bits: 30,000 refused values, each named by its field
    at the same cost (one walk of the document for the whole result, never one per value), and one warning for
    the field with the count, not one per value.

    The bound is against graphql-core's own handling of the same 30,000 errors (`process_errors` left out), which
    Bast cannot make cheaper: each refused value is a located `GraphQLError`, about 30 µs, against about 2 µs for
    a value in range. Before, each error walked the whole document: 28.5 s and 30,000 warnings."""
    import time

    from bast import graphql as door

    aliases = " ".join(f"c{n}: count" for n in range(300))

    async def timed(big: bool) -> float:
        """This process's CPU time for the query (the app runs in it), so time spent waiting for a CPU is not counted."""
        started = time.process_time()
        await gql(client, f"{{ countRows(big: {'true' if big else 'false'}) {{ {aliases} }} }}")
        return time.process_time() - started

    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        caplog.clear()
        past = await gql(client, f"{{ countRows(big: true) {{ {aliases} }} }}")
        warnings = [record.getMessage() for record in caplog.records if "does not fit" in record.getMessage()]
    assert len(past["errors"]) == 30_000
    assert {error["message"] for error in past["errors"]} == {"The value of CountRow.count does not fit Int"}
    assert {error["extensions"]["code"] for error in past["errors"]} == {"internal_error"}
    assert str(2**40) not in str(past)
    assert warnings == ["The value of CountRow.count does not fit Int (30000 values)"]
    assert str(2**40) not in caplog.text

    def unnamed(self: Any, errors: Any, context: Any = None) -> None:
        """graphql-core's errors as they are: no coordinate, no warning."""

    named = door._Schema.process_errors  # pyright: ignore[reportPrivateUsage]
    plain: list[float] = []  # best of three, the three timed in turn so that load falls on each
    refused: list[float] = []
    floor: list[float] = []
    for _ in range(3):
        plain.append(await timed(False))
        refused.append(await timed(True))
        monkeypatch.setattr(door._Schema, "process_errors", unnamed)  # pyright: ignore[reportPrivateUsage]
        floor.append(await timed(True))
        monkeypatch.setattr(door._Schema, "process_errors", named)  # pyright: ignore[reportPrivateUsage]
    ratio = min(refused) / min(floor)
    print(
        f"GraphQL 30,000 Int refusals: {min(refused):.3f}s; graphql-core alone {min(floor):.3f}s (ratio {ratio:.2f}); "
        f"the same values in range {min(plain):.3f}s (ratio {min(refused) / min(plain):.1f})"
    )
    assert ratio < 2, f"30,000 Int refusals cost {ratio:.2f} times what graphql-core spends on them ({min(refused):.3f}s)"


def test_two_models_of_one_name_each_warn(warned_once: None, caplog: pytest.LogCaptureFixture) -> None:
    """The once-per-process key is the model's module and qualified name: a second `Ledger` elsewhere is warned
    about too, and each only once."""
    from bast.graphql import _warn_plain_int  # pyright: ignore[reportPrivateUsage]

    first = type("Ledger", (), {"__module__": "shop.books"})
    second = type("Ledger", (), {"__module__": "shop.archive"})
    with caplog.at_level(logging.WARNING, logger="bast.graphql"):
        for model in (first, second, first, second):
            _warn_plain_int(model, "count")  # pyright: ignore[reportArgumentType]
    assert _graphql_warnings(caplog) == [INT_WARNING.format("Ledger.count")] * 2
