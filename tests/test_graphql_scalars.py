"""The GraphQL `Decimal` scalar (tests/apps/typed_scalars.py, served over the GraphQL door)."""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Bast, Settings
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
        client, '{ __schema { mutationType { fields { name args { name type { kind name ofType { kind name ofType { kind name ofType { name } } } } } } } } }'
    )
    fields = {f["name"]: f for f in body["data"]["__schema"]["mutationType"]["fields"]}
    echo = fields["echoBigints"]["args"][0]["type"]
    assert echo["kind"] == "NON_NULL"
    assert echo["ofType"]["kind"] == "LIST"
    assert echo["ofType"]["ofType"]["kind"] == "NON_NULL"
    assert echo["ofType"]["ofType"]["ofType"]["name"] == "BigInt"
    assert _named(fields["echoBigint"]["args"][0]["type"]) == ("BigInt", True)


async def test_list_filter_uses_bigint(client: httpx.AsyncClient) -> None:
    body = await gql(
        client,
        '{ __schema { queryType { fields { name args { name type { kind name ofType { name } } } } } } }',
    )
    fields = {f["name"]: f for f in body["data"]["__schema"]["queryType"]["fields"]}
    args = {a["name"]: a["type"] for a in fields["ledgers"]["args"]}
    assert args["minor"]["name"] == "BigInt"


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
