"""A number `Decimal` cannot hold (`1e-99999999999999999999`) is invalid input where the input takes a union holding a
`Decimal`, even when another arm would take it (owner's ruling, final wave; Shadow round 6 Low: `Decimal | int` took
it as the integer 0): no type conversion the client did not ask for. A validation error naming the field, with no
value, on every door. A number `Decimal` holds keeps Pydantic's choice of arm."""

import json
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

import pytest

from bast import Action, Bast, Context, Settings
from bast.testing import TestClient, TestFile
from bast.uploads import Upload

TINY = "1e-99999999999999999999"
DIGITS = "99999999999999999999"
# (field, the number sent, the JSON for it)
REFUSED = [
    pytest.param("either", TINY, id="Decimal | int"),
    pytest.param("ratio", TINY, id="float | Decimal"),
    pytest.param("eithers", f"[1.5, {TINY}]", id="list[Decimal | int]"),
    pytest.param("ratios", f"[1.5, {TINY}]", id="list[float | Decimal]"),
    pytest.param("maybe", TINY, id="Optional[Decimal | int]"),
]


def _define() -> None:
    class RxUnions(Action):
        """Echo the values with their types."""

        policy = "public"
        mutates = False
        tool = True

        async def handle(
            self,
            ctx: Context,
            either: Decimal | int = 0,
            ratio: float | Decimal = 0.0,
            eithers: list[Decimal | int] | None = None,
            ratios: list[float | Decimal] | None = None,
            maybe: Optional[Decimal | int] = None,  # noqa: UP045
        ) -> dict[str, str]:
            return {"either": type(either).__name__, "ratio": type(ratio).__name__, "maybe": type(maybe).__name__}

    class RxUnionUpload(Action):
        """Say which types arrived with the file."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context, file: Upload, either: Decimal | int = 0, ratio: float | Decimal = 0.0) -> dict[str, str]:
            return {"either": type(either).__name__, "ratio": type(ratio).__name__}

    del RxUnions, RxUnionUpload


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    _define()
    update = {"storage_root": str(tmp_path / "store")}
    async with TestClient(Bast(features=("mcp", "realtime", "storage"), settings=settings.model_copy(update=update))) as running:
        yield running


async def _rest(client: TestClient, body: str) -> Any:
    from bast.testing.doors import rest_routes

    route = rest_routes(client.app)["rx_unions"]
    return await client.rest.request(route.method, route.path, content=body, headers={"Content-Type": "application/json"})


def _field_named(details: Any, field: str) -> None:
    assert details, details
    assert all(path.split(".")[0] == field for path in details), details


@pytest.mark.parametrize(("field", "number"), REFUSED)
async def test_rest_refuses_it(client: TestClient, field: str, number: str) -> None:
    response = await _rest(client, '{"' + field + '": ' + number + "}")
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"
    _field_named(response.json()["error"]["details"], field)
    assert DIGITS not in response.text


@pytest.mark.parametrize(("field", "number"), REFUSED)
async def test_mcp_refuses_it(client: TestClient, field: str, number: str) -> None:
    from bast.mcp import PATH
    from bast.testing.doors import MCP_HEADERS

    head = '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "rx_unions", "arguments": '
    response = await client.rest.post(PATH, content=head + '{"' + field + '": ' + number + "}}}", headers=MCP_HEADERS)
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()["result"]
    assert result.get("isError"), result
    assert '"code":"validation_error"' in result["content"][0]["text"], result
    assert DIGITS not in response.text


@pytest.mark.parametrize(("field", "number"), REFUSED)
async def test_the_websocket_refuses_it_and_stays_open(client: TestClient, field: str, number: str) -> None:
    async with client.websocket() as socket:
        await socket.send_text('{"type": "call", "id": "w1", "action": "rx_unions", "input": {"' + field + '": ' + number + "}}")
        answer: dict[str, Any] = await socket.receive_json()
        assert (answer["type"], answer["id"], answer["error"]["code"]) == ("error", "w1", "validation_error"), answer
        _field_named(answer["error"]["details"], field)
        assert DIGITS not in json.dumps(answer)
        await socket.send_text('{"type": "call", "id": "w2", "action": "rx_unions", "input": {"either": 1.5}}')
        assert (await socket.receive_json())["type"] == "result"


@pytest.mark.parametrize("field", ["either", "ratio"])
@pytest.mark.parametrize("part", ["_json", "field"])
async def test_multipart_refuses_it(client: TestClient, field: str, part: str) -> None:
    from bast.testing.doors import multipart_body, rest_routes

    route = rest_routes(client.app)["rx_union_upload"]
    fields = [("_json", '{"' + field + '": ' + TINY + "}")] if part == "_json" else [(field, TINY)]
    body, content_type = multipart_body(fields, [("file", TestFile(b"a", "text/plain", "a.txt"))])
    response = await client.rest.request(route.method, route.path, content=body, headers={"Content-Type": content_type})
    assert response.status_code == 422, response.text
    _field_named(response.json()["error"]["details"], field)
    assert DIGITS not in response.text


async def test_a_number_decimal_holds_keeps_pydantics_choice_of_arm(client: TestClient) -> None:
    response = await _rest(client, '{"either": 1.5, "ratio": 1.5, "maybe": 2.5}')
    assert response.status_code == 200, response.text
    assert response.json() == {"either": "Decimal", "ratio": "float", "maybe": "Decimal"}
    small = await _rest(client, '{"either": 1.000000000000000000000005, "ratio": 1.000000000000000000000005e-300}')  # long, held
    assert small.status_code == 200, small.text
    assert small.json() == {"either": "Decimal", "ratio": "float", "maybe": "NoneType"}
