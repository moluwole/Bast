"""`BigInt` and `Decimal` on every door (tests/apps/typed_scalars.py): REST, GraphQL, the MCP tool door (its text item
and its structured content), the realtime WebSocket and calls from code answer the same values; a `Decimal` is never
written with an exponent, a `BigInt` is always a base-10 string; the MCP tool schemas name both formats."""

import dataclasses
import sys
from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, TypedDict

import pytest
from pydantic import BaseModel

from bast import Bast, BigInt
from bast.types import Int32
from bast.database import engine as bast_db
from bast.settings import Settings
from bast.testing import Result, TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import ALL_DOORS, Via

APP = "tests.apps.typed_scalars"
FEATURES = ("database", "mcp", "realtime")
TOP = 2**63 - 1
LOW = -(2**63)
DECIMAL = "12345678901234567.89"
DECIMAL_SCHEMA = {"type": "string", "format": "decimal"}


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(APP, None)
    app = Bast(
        modules=[APP], features=FEATURES, settings=settings.model_copy(update={"database_url": test_database_url(tmp_path)})
    )
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


def structured(result: Result) -> Any:
    """The MCP tool door's structured content (beside its text item, which `result.data` is)."""
    assert result.raw is not None
    return result.raw.json()["result"].get("structuredContent")


# --- Decimal never has an exponent ---------------------------------------------------------------------------------


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_rest_decimal_has_no_exponent(client: TestClient, via: Via) -> None:
    assert (await client.call("echo_decimal", {"value": "1E+3"}, via=via)).ok() == "1000"
    assert (await client.call("exponent_decimals", {}, via=via)).ok() == ["1000", "0.0000000000"]
    assert (await client.call("entry", {"item": {"minor": "1", "amount": "1E+3"}}, via=via)).ok() == {
        "minor": "1", "amount": "1000",
    }
    assert (await client.call("echo_decimal", {"value": "-0"}, via=via)).ok() == "-0"
    assert (await client.call("echo_decimal", {"value": "1.50"}, via=via)).ok() == "1.50"


async def test_mcp_structured_content_has_no_exponent(client: TestClient) -> None:
    result = await client.call("entry", {"item": {"minor": "1", "amount": "1E+3"}}, via="tool")
    assert structured(result) == {"minor": "1", "amount": "1000"}
    assert result.raw is not None
    assert "E+3" not in result.raw.text


async def test_rest_body_has_no_exponent(client: TestClient) -> None:
    result = await client.call("entry", {"item": {"minor": "1", "amount": "1E+3"}}, via="rest")
    assert result.raw is not None
    assert result.raw.content == b'{"minor":"1","amount":"1000"}'


# --- BigInt is a string, wherever it stands ------------------------------------------------------------------------


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_bigint_result_is_a_string(client: TestClient, via: Via) -> None:
    assert (await client.call("echo_bigint", {"value": str(TOP)}, via=via)).ok() == str(TOP)
    assert (await client.call("echo_bigints", {"values": ["1", str(LOW)]}, via=via)).ok() == ["1", str(LOW)]
    entry = await client.call("entry", {"item": {"minor": str(LOW), "amount": "1"}}, via=via)
    assert entry.ok() == {"minor": str(LOW), "amount": "1"}


async def test_bigint_in_mcp_text_and_structured_content(client: TestClient) -> None:
    result = await client.call("entry", {"item": {"minor": str(TOP), "amount": "1"}}, via="tool")
    assert structured(result) == {"minor": str(TOP), "amount": "1"}
    assert result.raw is not None
    text = result.raw.json()["result"]["content"][0]["text"]
    assert f'"{TOP}"' in text
    root = await client.call("echo_bigint", {"value": TOP}, via="tool")
    assert root.raw is not None
    assert root.raw.json()["result"]["content"][0]["text"] == f'"{TOP}"'


async def test_rest_bigint_body(client: TestClient) -> None:
    for action, inputs, body in [
        ("echo_bigint", {"value": TOP}, f'"{TOP}"'),
        ("echo_bigints", {"values": [1, LOW]}, f'["1","{LOW}"]'),
        ("entry", {"item": {"minor": TOP, "amount": "1"}}, f'{{"minor":"{TOP}","amount":"1"}}'),
    ]:
        result = await client.call(action, inputs, via="rest")
        assert result.raw is not None
        assert result.raw.text == body, action


# --- MCP tool schemas ----------------------------------------------------------------------------------------------


def _without_title(schema: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in schema.items() if key != "title"}


async def test_mcp_schemas(client: TestClient) -> None:
    tools = {tool["name"]: tool for tool in await client.tools()}
    assert _without_title(tools["echo_decimal"]["inputSchema"]["properties"]["value"]) == DECIMAL_SCHEMA
    bigint = _without_title(tools["echo_bigint"]["inputSchema"]["properties"]["value"])
    assert bigint["type"] == "string" and bigint["format"] == "int64"
    entry = tools["entry"]
    line_in = entry["inputSchema"]["$defs"]["LedgerLine"]["properties"]
    assert _without_title(line_in["amount"]) == DECIMAL_SCHEMA
    assert _without_title(line_in["minor"])["format"] == "int64"
    line_out = entry["outputSchema"]["properties"]
    assert _without_title(line_out["amount"]) == DECIMAL_SCHEMA
    assert _without_title(line_out["minor"])["format"] == "int64"
    create = tools["create_ledger"]["inputSchema"]
    created = create["$defs"]["LedgerInput"]["properties"] if "$defs" in create else create["properties"]
    assert _without_title(created["amount"]) == DECIMAL_SCHEMA
    int32 = {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1}
    assert _without_title(tools["echo_small"]["inputSchema"]["properties"]["value"]) == int32
    assert {key: created["small"][key] for key in ("minimum", "maximum")} == {"minimum": -(2**31), "maximum": 2**31 - 1}
    assert "outputSchema" not in tools["get_ledger"]  # a record is no object output: no structured content


def test_model_output_schema_names_decimal_format(client: TestClient) -> None:
    from bast.mcp.tools import ToolJsonSchema

    ledger = sys.modules[APP].Ledger
    schema = ledger.output_model().model_json_schema(mode="serialization", schema_generator=ToolJsonSchema)
    assert _without_title(schema["properties"]["amount"]) == DECIMAL_SCHEMA
    assert _without_title(schema["properties"]["minor"])["format"] == "int64"


# --- a round trip on every door ------------------------------------------------------------------------------------


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_round_trip_every_door(client: TestClient, via: Via) -> None:
    assert (await client.call("echo_bigint", {"value": str(TOP)}, via=via)).ok() == str(TOP)
    assert (await client.call("echo_decimal", {"value": DECIMAL}, via=via)).ok() == DECIMAL
    for minor in (TOP, LOW):
        made = (await client.call("create_ledger", {"minor": str(minor), "amount": "1.25"}, via=via)).ok()
        assert made["minor"] == str(minor)
        assert made["amount"] == "1.25"
        got = (await client.call("get_ledger", {"ledger_id": made["id"]}, via=via)).ok()
        assert got["minor"] == str(minor)
        assert got["amount"] == "1.25"


async def test_realtime_model_change_spells_bigint_as_a_string(client: TestClient) -> None:
    made = (await client.call("create_ledger", {"minor": str(TOP), "amount": "1.25"})).ok()
    async with client.websocket() as ws:
        assert (await ws.subscribe(f"ledgers.{made['id']}"))["type"] == "subscribed"
        assert (await client.call("touch_ledger", {"ledger_id": made["id"]})).ok() is True
        message = await ws.next_message()
    assert message["data"]["minor"] == str(TOP)
    assert message["data"]["amount"] == "1.25"


async def test_graphql_subscription_spells_bigint_as_a_string(client: TestClient) -> None:
    made = (await client.call("create_ledger", {"minor": "1", "amount": "1.25"})).ok()
    async with client.graphql_socket() as socket:
        updates = await socket.subscribe(f'subscription {{ ledgerUpdated(id: {made["id"]}) {{ minor amount shown }} }}')
        assert (await client.call("update_ledger", {"ledger_id": made["id"], "minor": str(LOW)})).ok()["minor"] == str(LOW)
        payload = await updates.next()
    assert payload["data"]["ledgerUpdated"] == {"minor": str(LOW), "amount": "1.25", "shown": "0.00"}



# --- one writer per type: the typed-result paths agree -------------------------------------------------------------


def test_the_scan_sends_exactly_the_exponent_decimals_to_the_slow_path() -> None:
    from bast.output_types import shape_check

    check = shape_check(list[Decimal])
    assert check is not None
    texts = ["1E+3", "0E-10", "-0", "-0E+3", "0.000001", "0.0000001", "1.50", "123", "1E-7", "12345678901234567.89",
             "NaN", "-Infinity", "1000000", "1.0E+7"]
    for text in texts:
        try:
            check.scan([Decimal(text)])
            scanned = True
        except Exception:  # noqa: BLE001  (the scan's refusal: take the slow path)
            scanned = False
        assert scanned == (format(Decimal(text), "f") == str(Decimal(text))), text


@dataclasses.dataclass
class _Held:
    minor: BigInt
    maybe: BigInt | None
    many: list[BigInt]
    amount: Decimal
    amounts: list[Decimal]
    maybe_amount: Decimal | None


class _HeldDict(TypedDict):
    minor: BigInt
    amount: Decimal


class _HeldModel(BaseModel):
    minor: BigInt
    maybe: BigInt | None = None
    amount: Decimal
    inner: _HeldDict


_HELD = '{"minor":"%d","maybe":"-1","many":["1","2"],"amount":"1000","amounts":["0.0000000000","1.5"],"maybe_amount":null}'


@pytest.mark.parametrize(
    ("output_type", "value", "expected"),
    [
        (_Held, _Held(TOP, -1, [1, 2], Decimal("1E+3"), [Decimal("0E-10"), Decimal("1.5")], None), _HELD % TOP),
        (_HeldModel, _HeldModel(minor=LOW, amount=Decimal("1E+3"), inner={"minor": 5, "amount": Decimal("2")}),
         f'{{"minor":"{LOW}","maybe":null,"amount":"1000","inner":{{"minor":"5","amount":"2"}}}}'),
        (list[_HeldDict], [{"minor": 1, "amount": Decimal("1.25")}], '[{"minor":"1","amount":"1.25"}]'),
        (BigInt, TOP, f'"{TOP}"'),
        (BigInt | None, None, "null"),
        (list[BigInt], [1, LOW], f'["1","{LOW}"]'),
        (dict[str, BigInt], {"a": 1}, '{"a":"1"}'),
        (int | BigInt, 5, '"5"'),
        (BigInt | str | None, "s", '"s"'),
        (BigInt | bool, True, "true"),
        (list[BigInt] | str, [1, 2], '["1","2"]'),
        (BigInt | datetime, datetime(2026, 1, 2), '"2026-01-02T00:00:00Z"'),
        (BigInt | _HeldDict, {"minor": 3, "amount": Decimal("1E+3")}, '{"minor":"3","amount":"1000"}'),
        (tuple[BigInt, int, Decimal], (TOP, 7, Decimal("1E+3")), f'["{TOP}",7,"1000"]'),
        (list[tuple[BigInt, str]], [(1, "a")], '[["1","a"]]'),
    ],
    ids=["dataclass", "model", "typeddicts", "root", "optional-root", "list", "dict", "int-or-bigint", "or-text",
         "or-bool", "list-or-text", "or-datetime", "or-typeddict", "tuple", "list-of-tuples"],
)
def test_typed_result_paths_agree(output_type: Any, value: Any, expected: str) -> None:
    from bast.serialization import JsonRenderer, encode, renderer_for

    render = renderer_for(output_type)
    assert isinstance(render, JsonRenderer)
    assert render(value).decode() == expected  # the fast path where the scan lets it, else the Python-mode path
    assert render.slow(value).decode() == expected
    assert encode(render.values(value)).decode() == expected


# --- a BigInt in a union or a fixed tuple is a string too ----------------------------------------------------------

UNIONS: list[tuple[str, dict[str, Any], str, Any]] = [
    ("bigint_or_text", {}, f'"{TOP}"', str(TOP)),
    ("bigint_or_text", {"text": True}, '"x"', "x"),
    ("bigint_or_int", {}, f'"{TOP}"', str(TOP)),
    ("bigint_or_line", {}, f'"{LOW}"', str(LOW)),
    ("bigint_or_line", {"line": True}, f'{{"minor":"{LOW}","amount":"1"}}', {"minor": str(LOW), "amount": "1"}),
    ("bigint_pair", {}, f'["{TOP}",7]', [str(TOP), 7]),
    ("bigint_named", {}, f'["1000","{2**62}"]', ["1000", str(2**62)]),
]


@pytest.mark.parametrize(("action", "inputs", "body", "data"), UNIONS)
@pytest.mark.parametrize("via", ["rest", "tool"])
async def test_bigint_in_a_union_or_tuple_is_a_string(
    client: TestClient, via: Via, action: str, inputs: dict[str, Any], body: str, data: Any
) -> None:
    result = await client.call(action, inputs, via=via)
    assert result.ok() == data
    assert result.raw is not None
    text = result.raw.text if via == "rest" else result.raw.json()["result"]["content"][0]["text"]
    assert text == body


GRAPHQL_JSON_BIGINTS: list[tuple[str, str, Any, Any]] = [
    ("bigint_or_text", "{ bigintOrText }", {"bigintOrText": str(TOP)}, str(TOP)),
    ("bigint_by_name", "{ bigintByName }", {"bigintByName": {"top": str(TOP)}}, {"top": str(TOP)}),
    ("bigint_tallied", "{ bigintTallied { byName either } }",
     {"bigintTallied": {"byName": {"low": str(LOW)}, "either": str(TOP)}}, {"by_name": {"low": str(LOW)}, "either": str(TOP)}),
]


@pytest.mark.parametrize(("action", "document", "data", "rest"), GRAPHQL_JSON_BIGINTS, ids=["union", "dict", "result-fields"])
async def test_graphql_writes_a_bigint_in_a_json_value_as_a_string(
    client: TestClient, action: str, document: str, data: Any, rest: Any
) -> None:
    """Where GraphQL types a result `JSON` (a union, a dict, such a field of a result class), a `BigInt` in it is the
    base-10 string REST writes, never a JSON number."""
    body = await client.graphql(document)
    assert body.get("errors") is None, body
    assert body["data"] == data
    assert (await client.call(action, {}, via="rest")).ok() == rest


@pytest.mark.parametrize("via", ["websocket", "internal", "graphql"])
async def test_bigint_in_a_union_or_tuple_on_the_other_doors(client: TestClient, via: Via) -> None:
    for action, inputs, _, data in UNIONS:
        assert (await client.call(action, inputs, via=via)).ok() == data, action


# --- a BigInt result outside 64 bits, or None, is refused ----------------------------------------------------------


@pytest.mark.parametrize("via", ["rest", "tool", "websocket"])
async def test_bigint_result_past_64_bits_is_refused(client: TestClient, via: Via, caplog: pytest.LogCaptureFixture) -> None:
    result = await client.call("big_int_overflow", {}, via=via)
    result.assert_error("internal_error")
    shown = f"{result.message} {result.details} {result.raw.text if result.raw is not None else ''}"
    assert "9223372036854775808" not in shown
    assert "9223372036854775808" not in caplog.text


async def test_bigint_result_past_64_bits_is_refused_in_code(client: TestClient) -> None:
    from bast.serialization import ResultMismatch

    with pytest.raises(ResultMismatch) as caught:  # a call from code raises the mismatch, as for any typed result
        await client.call("big_int_overflow", {}, via="internal")
    assert "9223372036854775808" not in str(caught.value)


@pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket"])
async def test_bigint_result_none_is_refused(client: TestClient, via: Via) -> None:
    (await client.call("bigint_none", {}, via=via)).assert_error("internal_error")


async def test_bigint_result_none_is_refused_in_code(client: TestClient) -> None:
    from bast.serialization import ResultMismatch

    with pytest.raises(ResultMismatch):
        await client.call("bigint_none", {}, via="internal")


# --- stored state keeps `str(Decimal)` -----------------------------------------------------------------------------


def test_cache_value_form_keeps_the_decimal_spelling() -> None:
    from bast.cache.api import encode_value

    assert encode_value(Decimal("1E+3")) == (b'"1E+3"', "1E+3")
    assert encode_value({"a": [Decimal("0E-10")], "b": (Decimal("1.50"),)}) == (
        b'{"a":["0E-10"],"b":["1.50"]}', {"a": ["0E-10"], "b": ["1.50"]},
    )


def test_report_cache_key_keeps_the_decimal_spelling() -> None:
    import hashlib
    import json
    from types import SimpleNamespace

    from bast._context import Actor
    from bast.reports.cache import cache_key

    ctx: Any = SimpleNamespace(actor=Actor(type="user", id="7", roles=frozenset({"b", "a"})), organization_id=3)
    expected = json.dumps(["sales", 3, "user", "7", ["a", "b"], {"total": "1E+3"}], sort_keys=True, separators=(",", ":"))
    assert cache_key("sales", ctx, {"total": Decimal("1E+3")}) == hashlib.sha256(expected.encode()).hexdigest()
    assert cache_key("sales", ctx, {"total": Decimal("1E+3")}) != cache_key("sales", ctx, {"total": Decimal("1000")})


def test_report_split_key_keeps_the_decimal_spelling() -> None:
    from bast.reports.shape import _split_key  # pyright: ignore[reportPrivateUsage]

    assert _split_key(Decimal("1E+3")) == '"1E+3"'
    assert _split_key(Decimal("1000")) == '"1000"'


@pytest.mark.parametrize("output_type", [BigInt, list[BigInt], BigInt | str, tuple[BigInt, int], _HeldDict])
def test_typed_result_past_64_bits_is_refused_on_both_paths(output_type: Any) -> None:
    from bast.serialization import ResultMismatch, renderer_for

    value: Any = {"minor": 2**63, "amount": Decimal(1)} if output_type is _HeldDict else 2**63
    if output_type in (list[BigInt],):
        value = [2**63]
    if output_type == tuple[BigInt, int]:
        value = (-(2**63) - 1, 1)
    render: Any = renderer_for(output_type)
    for path in (render, render.slow, render.values):
        with pytest.raises(ResultMismatch) as caught:
            path(value)
        assert "922337203685477580" not in str(caught.value)


# --- REST and MCP read a decimal sent as a JSON number exactly (decision D1) ---------------------------------------


async def _rest_raw(client: TestClient, action: str, body: bytes) -> Any:
    from bast.testing.doors import rest_routes

    route = rest_routes(client.app)[action]
    response = await client.rest.request(route.method, route.path, content=body, headers={"Content-Type": "application/json"})
    return response


async def _tool_raw(client: TestClient, name: str, arguments: bytes) -> Any:
    from bast.mcp import PATH
    from bast.testing.doors import MCP_HEADERS

    body = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "' + name.encode() + b'", "arguments": '
    return await client.rest.post(PATH, content=body + arguments + b"}}", headers=MCP_HEADERS)


def _tool_answer(response: Any) -> Any:
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert not result.get("isError"), result
    import json

    return json.loads(result["content"][0]["text"])


EXACT_CASES = [
    ("echo_decimal", b'{"value": 12345678901234567.89}', DECIMAL),
    ("echo_decimal", b'{"value": 1.50}', "1.50"),
    ("echo_decimal", b'{"value": 1E+3}', "1000"),
    ("echo_decimal", b'{"value": 18446744073709551616123}', "18446744073709551616123"),
    ("entry", b'{"item": {"minor": "1", "amount": 12345678901234567.89}}', {"minor": "1", "amount": DECIMAL}),
    ("echo_decimals", b'{"values": [12345678901234567.89, 0.10, 7]}', [DECIMAL, "0.10", "7"]),
    ("echo_shown", b'{"value": 12345678901234567.89}', DECIMAL),
    ("echo_shown", b'{"value": 1.50}', "1.50"),
]


@pytest.mark.parametrize(("action", "body", "expected"), EXACT_CASES)
async def test_rest_decimal_number_exact(client: TestClient, action: str, body: bytes, expected: Any) -> None:
    response = await _rest_raw(client, action, body)
    assert response.status_code == 200, response.text
    assert response.json() == expected


@pytest.mark.parametrize(("action", "body", "expected"), EXACT_CASES)
async def test_mcp_decimal_number_exact(client: TestClient, action: str, body: bytes, expected: Any) -> None:
    assert _tool_answer(await _tool_raw(client, action, body)) == expected


async def test_rest_create_ledger_decimal_number_exact(client: TestClient) -> None:
    response = await _rest_raw(client, "create_ledger", b'{"minor": "1", "amount": 1234567.89}')
    assert response.status_code in (200, 201), response.text
    assert response.json()["amount"] == "1234567.89"


@pytest.mark.parametrize(
    "body", [b'{"value": NaN}', b'{"value": Infinity}', b'{"value": 1e400}', b'{"value": "\\ud800"}', b'{"value": 1.5,}']
)
async def test_exact_path_refusals_on_rest(client: TestClient, body: bytes) -> None:
    response = await _rest_raw(client, "echo_decimal", body)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["message"] == "The request body is not valid JSON"


@pytest.mark.parametrize("body", [b'{"value": NaN}', b'{"value": 1e400}', b'{"value": "\\ud800"}'])
async def test_mcp_envelope_refuses_what_loads_refuses_before_the_exact_read(client: TestClient, body: bytes) -> None:
    """The MCP door reads every body with `loads` first (the envelope check): a body it refuses never reaches the
    exact read, for a decimal-taking tool as for any other."""
    response = await _tool_raw(client, "echo_decimal", body)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == -32700


@pytest.mark.parametrize("action", ["echo_decimal", "echo_int"])
async def test_a_body_too_deep_is_refused_before_either_decode(client: TestClient, action: str) -> None:
    body = b'{"value": 1, "deep": ' + b"[" * 300 + b"]" * 300 + b"}"
    rest = await _rest_raw(client, action, body)
    assert rest.status_code == 422, rest.text
    assert "nested more deeply" in rest.json()["error"]["message"]
    tool = await _tool_raw(client, action, b'{"value": 1, "deep": ' + b"[" * 300 + b"]" * 300 + b"}")
    assert tool.status_code == 400 and tool.json()["error"]["data"]["max_depth"] > 0, tool.text


FLOAT_KINDS = b'{"value": 1.10, "extra": {"x": 2.50, "more": [3.25]}, "amount": 12345678901234567.89}'
FLOAT_KINDS_ANSWER = {"value": "float", "extra": "float", "nested": "float", "amount": DECIMAL}


async def test_float_fields_unchanged(client: TestClient) -> None:
    response = await _rest_raw(client, "float_kinds", FLOAT_KINDS)
    assert response.status_code == 200, response.text
    assert response.json() == FLOAT_KINDS_ANSWER
    assert _tool_answer(await _tool_raw(client, "float_kinds", FLOAT_KINDS)) == FLOAT_KINDS_ANSWER


def test_only_decimal_actions_take_it(client: TestClient) -> None:
    from bast.testing.doors import find_spec

    takes = {name: find_spec(client.app, name).takes_decimal for name in (
        "echo_decimal", "echo_decimals", "entry", "float_kinds", "create_ledger", "update_ledger", "echo_shown",
        "echo_int", "echo_bigint", "echo_bigints", "big_int_result", "touch_ledger", "get_ledger",
    )}
    assert takes == {
        "echo_decimal": True, "echo_decimals": True, "entry": True, "float_kinds": True, "create_ledger": True,
        "update_ledger": True, "echo_shown": True, "echo_int": False, "echo_bigint": False, "echo_bigints": False,
        "big_int_result": False, "touch_ledger": False, "get_ledger": False,
    }


@pytest.mark.parametrize("via", ["rest", "tool"])
async def test_only_decimal_actions_decode_exactly(client: TestClient, via: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import _json

    exact: list[bool] = []
    loads = _json.loads

    def spy(data: Any, *, exact_fractions: bool = False) -> Any:
        exact.append(exact_fractions)
        return loads(data, exact_fractions=exact_fractions)

    monkeypatch.setattr(_json, "loads", spy)
    send = _rest_raw if via == "rest" else _tool_raw
    await send(client, "echo_int", b'{"value": 7}')
    assert True not in exact
    exact.clear()
    await send(client, "echo_decimal", b'{"value": 1.5}')
    assert True in exact


# A body holding fractions that would cost the exact read too much (tests/test_json_cost.py): refused, never read
# through a float.
COSTLY = b'{"value": 1.5, "extra": {"x": [' + b",".join([b"[[0.5]]"] * 70000) + b']}, "amount": 1.5}'


async def test_rest_refuses_a_body_too_costly_to_read_exactly(client: TestClient) -> None:
    response = await _rest_raw(client, "float_kinds", COSTLY)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["message"] == "The request body holds too many values to read its decimals exactly"


async def test_mcp_refuses_a_body_too_costly_to_read_exactly(client: TestClient) -> None:
    response = await _tool_raw(client, "float_kinds", COSTLY)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == -32602
    assert error["message"] == "The request body holds too many values to read its decimals exactly"


@pytest.mark.parametrize(
    ("via", "walked"), [("rest", True), ("tool", True), ("websocket", True), ("graphql", True), ("internal", False)]
)
async def test_only_client_doors_walk_a_decimal_input(
    client: TestClient, via: Via, walked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REST, MCP and the WebSocket walk for `JsonNumber`s, and every client door for a `Decimal` past the limit
    (GraphQL's `AsString` is a `String` its scalar does not check); a call from code is the app's own input."""
    from bast import pipeline

    calls: list[object] = []
    walk = pipeline._plain_floats  # pyright: ignore[reportPrivateUsage]

    def spy(value: Any) -> Any:
        calls.append(value)
        return walk(value)

    monkeypatch.setattr(pipeline, "_plain_floats", spy)
    result = await client.call("echo_decimal", {"value": "1.5"}, via=via)
    assert result.ok() == "1.5"
    assert bool(calls) is walked


SECRET = b"987654.321987"
COSTLY_SECRET = b'{"value": ' + SECRET + b', "extra": {"x": [' + b",".join([b"[[0.5]]"] * 70000) + b']}, "amount": 1.5}'


async def test_the_too_costly_refusal_repeats_no_value(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    """The refusal names no value of the body, on REST and MCP: message, details, body and log (the owner's ruling)."""
    from bast._json import TOO_COSTLY_MESSAGE

    caplog.set_level("DEBUG")
    rest = await _rest_raw(client, "float_kinds", COSTLY_SECRET)
    assert rest.status_code == 422
    assert rest.json()["error"]["message"] == TOO_COSTLY_MESSAGE
    assert rest.json()["error"]["details"] in (None, {})
    tool = await _tool_raw(client, "float_kinds", COSTLY_SECRET)
    assert tool.status_code == 400
    assert tool.json()["error"]["message"] == TOO_COSTLY_MESSAGE
    for answer in (rest, tool):
        assert b"987654" not in answer.content
    assert "987654" not in caplog.text


async def test_the_mcp_too_costly_refusal_echoes_the_request_id(client: TestClient) -> None:
    from bast.mcp import PATH
    from bast.testing.doors import MCP_HEADERS

    head = b'{"jsonrpc": "2.0", "id": "call-7", "method": "tools/call", "params": {"name": "float_kinds", "arguments": '
    response = await client.rest.post(PATH, content=head + COSTLY + b"}}", headers=MCP_HEADERS)
    assert response.status_code == 400, response.text
    assert response.json()["id"] == "call-7"
    assert response.json()["error"]["code"] == -32602
    notification = head.replace(b'"id": "call-7", ', b"")
    assert (await client.rest.post(PATH, content=notification + COSTLY + b"}}", headers=MCP_HEADERS)).json()["id"] is None


async def test_mcp_answers_a_body_the_exact_read_refuses_with_the_parse_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Should the exact read ever refuse a body the envelope's `loads` read, the answer is the parse error, not a 500."""
    from bast import _json

    loads = _json.loads

    def refusing(data: Any, *, exact_fractions: bool = False) -> Any:
        if exact_fractions:
            raise _json.JSONDecodeError("The text is not valid JSON")
        return loads(data)

    monkeypatch.setattr(_json, "loads", refusing)
    response = await _tool_raw(client, "echo_decimal", b'{"value": 1.5}')
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == -32700


def _at_the_cap(extra: int, *, outer: int) -> bytes:
    """`"values": [...]` of `1.10`s whose containers (`outer` of them around the list) and fractions come to
    `_EXACT_MOST + extra`."""
    from bast import _json

    count = _json._EXACT_MOST + extra - outer  # pyright: ignore[reportPrivateUsage]
    return b'{"values": [' + b",".join([b"1.10"] * count) + b"]}"


async def test_the_cap_at_a_door(client: TestClient) -> None:
    from bast._json import TOO_COSTLY_MESSAGE

    at = await _rest_raw(client, "echo_decimals", _at_the_cap(0, outer=2))
    assert at.status_code == 200, at.text[:200]
    assert set(at.json()) == {"1.10"}
    past = await _rest_raw(client, "echo_decimals", _at_the_cap(1, outer=2))
    assert past.status_code == 422
    assert past.json()["error"]["message"] == TOO_COSTLY_MESSAGE


STRING_DECIMALS = b'{"values": [' + b",".join([b'"1.10"'] * 140000) + b"]}"
MIXED = b'{"values": [' + b",".join([b'"1.10"'] * 140000) + b", 12345678901234567.89, 0.10]}"


@pytest.mark.parametrize("via", ["rest", "tool"])
async def test_decimals_sent_as_strings_past_the_cap_are_read(client: TestClient, via: str) -> None:
    """Decimals sent as strings need no exact read: past the cap they are read, each exact (fix round 3)."""
    if via == "rest":
        response = await _rest_raw(client, "echo_decimals", STRING_DECIMALS)
        assert response.status_code == 200, response.text[:300]
        values = response.json()
    else:
        values = _tool_answer(await _tool_raw(client, "echo_decimals", STRING_DECIMALS))
    assert len(values) == 140000 and set(values) == {"1.10"}


@pytest.mark.parametrize("via", ["rest", "tool"])
async def test_strings_past_the_cap_beside_number_fractions_are_read_exactly(client: TestClient, via: str) -> None:
    if via == "rest":
        response = await _rest_raw(client, "echo_decimals", MIXED)
        assert response.status_code == 200, response.text[:300]
        values = response.json()
    else:
        values = _tool_answer(await _tool_raw(client, "echo_decimals", MIXED))
    assert len(values) == 140002 and set(values[:-2]) == {"1.10"}
    assert values[-2:] == [DECIMAL, "0.10"]


# --- the realtime WebSocket's `call` reads a decimal sent as a number exactly too (fix round 4) --------------------


@pytest.fixture
async def roomy(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    """`client`, with realtime frames of up to 4 MiB: room for a frame at the exact read's cap."""
    sys.modules.pop(APP, None)
    update = {"database_url": test_database_url(tmp_path), "realtime_max_message_bytes": 4 * 1024 * 1024}
    app = Bast(modules=[APP], features=FEATURES, settings=settings.model_copy(update=update))
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


def _frame(action: str, input: bytes, id: str = "w1") -> str:
    return '{"type": "call", "id": "' + id + '", "action": "' + action + '", "input": ' + input.decode() + "}"


async def _ws_answer(socket: Any, action: str, input: bytes, id: str = "w1") -> dict[str, Any]:
    await socket.send_text(_frame(action, input, id))
    return await socket._answer(id)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(("action", "body", "expected"), EXACT_CASES)
async def test_websocket_decimal_number_exact(client: TestClient, action: str, body: bytes, expected: Any) -> None:
    async with client.websocket() as socket:
        answer = await _ws_answer(socket, action, body)
    assert answer["type"] == "result", answer
    assert answer["data"] == expected


async def test_websocket_float_fields_unchanged(client: TestClient) -> None:
    async with client.websocket() as socket:
        answer = await _ws_answer(socket, "float_kinds", FLOAT_KINDS)
    assert answer["data"] == FLOAT_KINDS_ANSWER


async def test_websocket_only_decimal_calls_decode_exactly(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every frame is read by `loads`; only a call of an action taking a `Decimal` is read again exactly."""
    from bast import _json

    exact: list[bool] = []
    loads = _json.loads

    def spy(data: Any, *, exact_fractions: bool = False) -> Any:
        exact.append(exact_fractions)
        return loads(data, exact_fractions=exact_fractions)

    async with client.websocket() as socket:
        monkeypatch.setattr(_json, "loads", spy)
        assert (await _ws_answer(socket, "echo_int", b'{"value": 7}'))["data"] == 7
        assert (await socket.ping("p1"))["type"] == "pong"
        assert True not in exact
        assert (await _ws_answer(socket, "echo_decimal", b'{"value": 1.5}', "w2"))["data"] == "1.5"
        assert True in exact


async def test_websocket_cap(roomy: TestClient) -> None:
    """The frame's outer object, `input` and the list: 3 containers; the rest fractions."""
    from bast import _json
    from bast._json import TOO_COSTLY_MESSAGE

    count = _json._EXACT_MOST - 3  # pyright: ignore[reportPrivateUsage]
    async with roomy.websocket() as socket:
        at = await _ws_answer(socket, "echo_decimals", b'{"values": [' + b",".join([b"1.10"] * count) + b"]}")
        assert at["type"] == "result" and len(at["data"]) == count and set(at["data"]) == {"1.10"}
        past = await _ws_answer(socket, "echo_decimals", b'{"values": [' + b",".join([b"1.10"] * (count + 1)) + b"]}", "w2")
        assert past["type"] == "error"
        assert past["error"]["message"] == TOO_COSTLY_MESSAGE


async def test_websocket_too_costly_is_a_call_error_and_repeats_no_value(
    roomy: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    from bast._json import TOO_COSTLY_MESSAGE

    caplog.set_level("DEBUG")
    async with roomy.websocket() as socket:
        await socket.send_text(_frame("float_kinds", COSTLY_SECRET, "w1"))
        text = await socket.receive_text()
        answer = _json_of(text)
        assert answer == {
            "type": "error", "id": "w1", "error": {"code": "validation_error", "message": TOO_COSTLY_MESSAGE, "details": None}
        }
        assert "987654" not in text
        again = await _ws_answer(socket, "echo_decimal", b'{"value": 1.25}', "w2")  # the connection stays open
        assert again["type"] == "result" and again["data"] == "1.25"
    assert "987654" not in caplog.text


def _json_of(text: str) -> Any:
    import json

    return json.loads(text)


async def test_rest_query_parameter_decimal_is_text(client: TestClient) -> None:
    """A query parameter is text: a decimal there was never read through a float (`list_ledgers`' `amount` filter)."""
    for amount in ("1.25", "1.26"):
        assert (await client.call("create_ledger", {"minor": "1", "amount": amount}, via="rest")).ok()
    response = await client.rest.get("/api/ledgers", params={"amount": "1.250"})
    assert response.status_code == 200, response.text
    assert [item["amount"] for item in response.json()["items"]] == ["1.25"]


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_list_filter_on_an_as_string_field_every_door(client: TestClient, via: Via) -> None:
    for shown in ("2.5", "3"):
        (await client.call("create_ledger", {"minor": "1", "amount": "1", "shown": shown}, via=via)).ok()
    found = (await client.call("list_ledgers", {"shown": "2.50"}, via=via)).ok()
    assert [row["shown"] for row in found["items"]] == ["2.50"]


# --- a Decimal is at most 1,000 characters written out -------------------------------------------------------------

CLIENT_DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "websocket")
AT_LIMIT = ["1" * 1000, "1E+999", "-1E+998", "0." + "1" * 998, "-0." + "0" * 996 + "1"]
PAST_LIMIT = ["9876543210" * 100 + "1", "9876543210E+991", "-9876543210E+990", "0." + "9876543210" * 99 + "987654321",
              "9876543210E+999999999", "-9876543210E-999999999"]


def _refused_naming_no_value(result: Result, via: Via) -> None:
    result.assert_error("bad_request" if via == "graphql" else "validation_error")
    shown = f"{result.message} {result.details} {result.raw.text if result.raw is not None else ''}"
    assert "9876543210" not in shown and "E+99" not in shown


@pytest.mark.parametrize("via", CLIENT_DOORS)
async def test_a_decimal_input_at_the_limit_is_read(client: TestClient, via: Via) -> None:
    for text in AT_LIMIT:
        assert len(format(Decimal(text), "f")) == 1000
        assert (await client.call("echo_decimal", {"value": text}, via=via)).ok() == format(Decimal(text), "f"), text


@pytest.mark.parametrize("via", CLIENT_DOORS)
async def test_a_decimal_input_past_the_limit_is_refused_naming_no_value(
    client: TestClient, via: Via, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused on its length, computed from its digits and exponent: no door writes it out (`format`), so
    `1E+999999999` costs what `1` does."""
    import builtins

    from bast.serialization import decimal_text_length

    written: list[int] = []
    real = builtins.format

    def spy(value: Any, spec: str = "") -> str:
        if isinstance(value, Decimal) and value.is_finite() and decimal_text_length(value) > 1000:
            written.append(decimal_text_length(value))
        return real(value, spec)

    monkeypatch.setattr(builtins, "format", spy)
    caplog.set_level("DEBUG")
    for text in PAST_LIMIT:
        _refused_naming_no_value(await client.call("echo_decimal", {"value": text}, via=via), via)
    assert written == []
    assert "9876543210" not in caplog.text


@pytest.mark.parametrize("via", CLIENT_DOORS)
async def test_a_long_decimal_is_refused_in_a_list_a_nested_model_and_as_a_string(client: TestClient, via: Via) -> None:
    long, fits = PAST_LIMIT[0], AT_LIMIT[0]
    assert (await client.call("echo_decimals", {"values": ["1", fits]}, via=via)).ok() == ["1", fits]
    _refused_naming_no_value(await client.call("echo_decimals", {"values": ["1", long]}, via=via), via)
    assert (await client.call("entry", {"item": {"minor": "1", "amount": fits}}, via=via)).ok()["amount"] == fits
    _refused_naming_no_value(await client.call("entry", {"item": {"minor": "1", "amount": long}}, via=via), via)
    assert (await client.call("echo_shown", {"value": fits}, via=via)).ok() == fits
    shown = await client.call("echo_shown", {"value": long}, via=via)  # GraphQL `String`: refused by the action's input
    shown.assert_error("validation_error")
    assert "9876543210" not in f"{shown.message} {shown.details} {shown.raw.text if shown.raw is not None else ''}"


@pytest.mark.parametrize("via", ["rest", "tool", "websocket"])
@pytest.mark.parametrize("where", ["keyed", "pair", "queued"])
async def test_a_long_decimal_is_refused_as_a_dict_key_in_a_named_tuple_and_in_a_deque(
    client: TestClient, via: Via, where: str
) -> None:
    """Every container the input walk meets is walked: a `Decimal` past the limit there is a `validation_error`
    naming where it is and no part of it, as anywhere else (not an `internal_error` when it is written)."""
    long, fits = PAST_LIMIT[0], AT_LIMIT[0]

    def sent(text: str) -> dict[str, Any]:
        return {where: {"keyed": {text: 1}, "pair": [text, "1"], "queued": ["1", text]}[where]}

    assert (await client.call("decimal_shapes", sent(fits), via=via)).ok() in (1, 2)
    refused = await client.call("decimal_shapes", sent(long), via=via)
    _refused_naming_no_value(refused, via)
    assert refused.details is not None and all(path.split(".")[0] == where for path in refused.details), refused.details


@pytest.mark.parametrize("via", CLIENT_DOORS)
@pytest.mark.parametrize("text", ["NaN", "-NaN", "sNaN", "Infinity", "-Infinity", "inf"])
async def test_a_decimal_that_is_not_finite_is_refused(client: TestClient, via: Via, text: str) -> None:
    (await client.call("echo_decimal", {"value": text}, via=via)).assert_error(
        "bad_request" if via == "graphql" else "validation_error"
    )
    (await client.call("echo_shown", {"value": text}, via=via)).assert_error("validation_error")


@pytest.mark.parametrize(
    "body", [b'{"value": 0.' + b"1" * 998 + b"}", b'{"value": -0.' + b"0" * 996 + b"1}"], ids=["fraction", "negative"]
)
async def test_a_decimal_number_at_the_limit_is_read_on_rest_mcp_and_the_websocket(client: TestClient, body: bytes) -> None:
    """A JSON number reaches the limit with a fraction only: an integer of 1,000 digits is past a float's range, which
    the JSON reader refuses before (`bast._json`)."""
    text = body.decode().removeprefix('{"value": ').removesuffix("}")
    response = await _rest_raw(client, "echo_decimal", body)
    assert response.status_code == 200, response.text[:300]
    assert response.json() == text
    assert _tool_answer(await _tool_raw(client, "echo_decimal", body)) == text
    async with client.websocket() as socket:
        assert (await _ws_answer(socket, "echo_decimal", body))["data"] == text


async def test_a_decimal_number_past_the_limit_is_refused_on_rest_mcp_and_the_websocket(client: TestClient) -> None:
    body = b'{"value": 0.' + b"9876543210" * 99 + b"987654321}"
    response = await _rest_raw(client, "echo_decimal", body)
    assert response.status_code == 422, response.text[:300]
    assert "9876543210" not in response.text
    tool = await _tool_raw(client, "echo_decimal", body)
    assert "9876543210" not in tool.text and tool.json()["result"]["isError"]
    async with client.websocket() as socket:
        answer = await _ws_answer(socket, "echo_decimal", body)
    assert answer["type"] == "error" and answer["error"]["code"] == "validation_error"
    assert "9876543210" not in str(answer)


async def test_a_decimal_query_parameter_past_the_limit_is_refused(client: TestClient) -> None:
    """A query parameter (`list_ledgers`' `amount` filter) is read as text, then checked as any input."""
    fits = await client.rest.get("/api/ledgers", params={"amount": "1.25"})
    assert fits.status_code == 200, fits.text
    for text in PAST_LIMIT:
        past = await client.rest.get("/api/ledgers", params={"amount": text})
        assert past.status_code == 422, past.text[:300]
        assert "9876543210" not in past.text


async def test_a_graphql_decimal_literal_past_the_limit_is_refused(client: TestClient) -> None:
    import json

    at = await client.graphql(f'mutation {{ echoDecimal(value: "{AT_LIMIT[1]}") }}')
    assert at["data"]["echoDecimal"] == "1" + "0" * 999
    for literal in (f'"{PAST_LIMIT[1]}"', "1" + "0" * 1000):
        past = await client.graphql(f"mutation {{ echoDecimal(value: {literal}) }}")
        assert past.get("data") is None
        assert [e["extensions"]["code"] for e in past["errors"]] == ["bad_request"]
        assert "9876543210" not in json.dumps(past) and "0" * 50 not in json.dumps(past)


@pytest.mark.parametrize("action", ["computed_decimal", "computed_line"])
@pytest.mark.parametrize("digits", [False, True], ids=["exponent", "digits"])
@pytest.mark.parametrize("via", CLIENT_DOORS)
async def test_a_computed_decimal_past_the_limit_is_an_internal_error(
    client: TestClient, via: Via, action: str, digits: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    at = (await client.call(action, {"length": 1000, "digits": digits}, via=via)).ok()
    assert len(at if action == "computed_decimal" else at["amount"]) == 1000
    past = await client.call(action, {"length": 1001, "digits": digits}, via=via)
    past.assert_error("internal_error")
    shown = f"{past.message} {past.details} {past.raw.text if past.raw is not None else ''}"
    assert "1" * 50 not in shown and "0" * 50 not in shown and "E+1000" not in shown
    assert "1" * 50 not in caplog.text and "0" * 50 not in caplog.text and "E+1000" not in caplog.text


@pytest.mark.parametrize("action", ["computed_decimal", "computed_line"])
async def test_a_computed_decimal_past_the_limit_is_refused_in_code(client: TestClient, action: str) -> None:
    from bast.serialization import ResultMismatch

    with pytest.raises(ResultMismatch):
        await client.call(action, {"length": 1001}, via="internal")


# --- an Int32 refuses a value outside 32 bits on every input door ---------------------------------------------------

INT32_LIMITS = (-(2**31), 2**31 - 1)
INT32_PAST = (-(2**31) - 1, 2**31)


def _repeats(text: str, value: int) -> bool:
    """Whether `text` holds `value` as a number of its own (the rule's `-2147483648` does not hold `2147483648`)."""
    import re

    return re.search(rf"(?<![\d-]){re.escape(str(value))}(?!\d)", text) is not None


def _int32_refused(result: Result, via: Via, value: int) -> None:
    result.assert_error("bad_request" if via == "graphql" else "validation_error")
    shown = f"{result.message} {result.details} {result.raw.text if result.raw is not None else ''}"
    assert not _repeats(shown, value), shown


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_an_int32_parameter_takes_its_limits_and_refuses_past_them(client: TestClient, via: Via) -> None:
    for value in INT32_LIMITS:
        assert (await client.call("echo_small", {"value": value}, via=via)).ok() == value
    for value in INT32_PAST:
        _int32_refused(await client.call("echo_small", {"value": value}, via=via), via, value)


@pytest.mark.parametrize("via", ["rest", "tool", "websocket"])
@pytest.mark.parametrize(
    ("action", "value", "entry"),
    [
        ("echo_small", 2**31, {"code": "int32_range", "message": "An Int32 is a whole number from -2147483648 to 2147483647"}),
        ("echo_bigint", "12a", {"code": "bigint_type", "message": "A BigInt is an integer, or a string of base-10 digits"}),
        ("echo_bigint", True, {"code": "bigint_type", "message": "A BigInt is an integer, not a boolean"}),
        ("echo_bigint", str(2**63), {"code": "bigint_range", "message": "A BigInt fits 64 bits, as a signed integer"}),
        ("echo_decimal", "9876543210" * 100 + "1", {"code": "decimal_too_long", "message": "A Decimal is at most 1000 characters written out, without an exponent"}),
    ],
)
async def test_a_bast_number_type_refuses_with_its_own_code(client: TestClient, via: Via, action: str, value: Any, entry: dict[str, str]) -> None:
    (await client.call(action, {"value": value}, via=via)).assert_error("validation_error", details={"value": [entry]})


@pytest.mark.parametrize("via", ["rest", "tool", "websocket", "internal"])
async def test_an_int32_model_field_takes_its_limits_and_refuses_past_them(client: TestClient, via: Via) -> None:
    made: dict[str, Any] = {}
    for value in INT32_LIMITS:
        made = (await client.call("create_ledger", {"minor": "1", "amount": "1", "small": value}, via=via)).ok()
        assert made["small"] == value
    for value in INT32_PAST:
        created = await client.call("create_ledger", {"minor": "1", "amount": "1", "small": value}, via=via)
        _int32_refused(created, via, value)
        updated = await client.call("update_ledger", {"ledger_id": made["id"], "small": value}, via=via)
        _int32_refused(updated, via, value)
    assert (await client.call("get_ledger", {"ledger_id": made["id"]}, via=via)).ok()["small"] == INT32_LIMITS[1]


async def test_an_int32_job_input_is_refused_past_its_limits(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job's inputs are validated when it is queued (`bast.jobs.job._prepare`), by the same input model."""
    from bast.errors import InvalidInput
    from bast.jobs import job as jobs
    from bast.jobs.job import Job

    class SmallJob(Job):
        """Take an `Int32`."""

        policy = "public"

        async def handle(self, ctx: Any, value: Annotated[int, Int32]) -> None: ...

    def runs(spec: Any, features: Any) -> bool:
        return True

    monkeypatch.setattr(jobs, "runs_with", runs)
    for value in INT32_LIMITS:
        validated: Any = jobs._prepare(SmallJob, {"value": value})[1]  # pyright: ignore[reportPrivateUsage]
        assert validated.value == value
    for value in INT32_PAST:
        with pytest.raises(InvalidInput) as caught:
            jobs._prepare(SmallJob, {"value": value})  # pyright: ignore[reportPrivateUsage]
        assert not _repeats(f"{caught.value} {caught.value.details}", value)


# --- a JSON integer past 64 bits is refused for not fitting, on REST as on MCP -------------------------------------


@pytest.mark.parametrize("number", [b"-9223372036854775809", b"9223372036854775808", b"99999999999999999999"])
@pytest.mark.parametrize("via", ["rest", "tool"])
async def test_a_json_integer_past_64_bits_is_refused_for_not_fitting(
    client: TestClient, number: bytes, via: Via
) -> None:
    """REST reads such an integer as a float (`bast._json.loads`): the refusal still says why, as MCP's does, not that
    a BigInt is an integer. No part of the number is repeated."""
    arguments = b'{"value": ' + number + b"}"
    if via == "rest":
        headers = {"content-type": "application/json"}
        response = await client.rest.post("/api/echo-bigint", content=arguments, headers=headers)
        assert response.status_code == 422, response.text
        text = response.text
    else:
        response = await _tool_raw(client, "echo_bigint", arguments)
        text = response.text
    assert "A BigInt fits 64 bits, as a signed integer" in text, text
    assert "is an integer, or a string" not in text
    assert number.lstrip(b"-")[:12].decode() not in text
