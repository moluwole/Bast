"""`BigInt` and `Decimal` on every door (tests/apps/typed_scalars.py): REST, GraphQL, the MCP tool door (its text item
and its structured content), the realtime WebSocket and calls from code answer the same values; a `Decimal` is never
written with an exponent, a `BigInt` is always a base-10 string; the MCP tool schemas name both formats."""

import dataclasses
import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any, TypedDict

import pytest
from pydantic import BaseModel

from bast import Bast, BigInt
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


def test_exponent_rule_matches_python() -> None:
    from bast.output_types import _exponent  # pyright: ignore[reportPrivateUsage]

    texts = ["1E+3", "0E-10", "-0", "-0E+3", "0.000001", "0.0000001", "1.50", "123", "1E-7", "12345678901234567.89",
             "NaN", "-Infinity", "1000000", "1.0E+7"]
    for text in texts:
        assert _exponent(Decimal(text)) == ("E" in str(Decimal(text))), text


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
    ],
    ids=["dataclass", "model", "typeddicts", "root", "optional-root", "list", "dict"],
)
def test_typed_result_paths_agree(output_type: Any, value: Any, expected: str) -> None:
    from bast.serialization import JsonRenderer, encode, renderer_for

    render = renderer_for(output_type)
    assert isinstance(render, JsonRenderer)
    assert render(value).decode() == expected  # the fast path where the scan lets it, else the Python-mode path
    assert render.slow(value).decode() == expected
    assert encode(render.values(value)).decode() == expected
