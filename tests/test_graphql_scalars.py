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
        'mutation { createLedger(minor: 1, amount: "1.25") { id amount } }',
    )
    assert made.get("errors") is None, made
    assert made["data"]["createLedger"]["amount"] == "1.25"
