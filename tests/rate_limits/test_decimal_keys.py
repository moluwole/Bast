"""A limit keyed on a `Decimal` input groups requests by the value, not by its spelling (owner's ruling, G39 round 5):
`12.5`, `12.50` and `1.25E+1`, as JSON numbers and as strings, count as one on every door that limits; so do `0`,
`-0` and `0E+5`; different values count apart. Else a client could dodge the limit by rewriting the number."""

from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest

from bast import Action, Bast, Context, RateLimit, Settings
from bast.testing import TestClient

COUNT = 6
TWELVE_AND_A_HALF = (b"12.5", b"12.50", b"1.25e1", b'"12.5"', b'"12.50"', b'"1.25E+1"', b'" 12.500 "')
ZERO = (b"0", b"-0", b"0.0", b'"0E+5"', b'"-0.00"', b"0e5", b'"0"')
OTHER = b'"12.51"'


@pytest.fixture
async def client(settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    class RlPriced(Action):
        """Answer, at most six times a minute per amount."""

        policy = "public"
        mutates = False
        tool = True
        rate_limits = (RateLimit(f"{COUNT}/minute", by="input:amount"),)

        async def handle(self, ctx: Context, amount: Decimal) -> dict[str, bool]:
            return {"ok": True}

    del RlPriced
    app = Bast(
        features=("rate_limits", "mcp", "realtime"),
        settings=settings.model_copy(update={"rate_limit_store": "memory"}),
    )
    async with TestClient(app) as running:
        yield running


async def _rest(client: TestClient, amount: bytes) -> bool:
    from bast.testing.doors import rest_routes

    route = rest_routes(client.app)["rl_priced"]
    body = b'{"amount": ' + amount + b"}"
    response = await client.rest.request(route.method, route.path, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code in (200, 429), response.text
    return response.status_code == 429


async def _tool(client: TestClient, amount: bytes) -> bool:
    from bast.mcp import PATH
    from bast.testing.doors import MCP_HEADERS

    body = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "rl_priced", "arguments": '
    response = await client.rest.post(PATH, content=body + b'{"amount": ' + amount + b"}}}", headers=MCP_HEADERS)
    assert response.status_code in (200, 429), response.text
    if response.status_code == 429:
        return True
    answer: dict[str, Any] = response.json()
    result: dict[str, Any] = answer.get("result") or {}
    assert "error" not in answer, answer
    if not result.get("isError"):
        return False
    assert '"code":"rate_limited"' in result["content"][0]["text"], answer
    return True


async def _graphql(client: TestClient, amount: bytes) -> bool:
    import json

    value = json.loads(amount)  # GraphQL's `Decimal` takes a string or an integer, never a float
    if not isinstance(value, str):
        value = str(value) if not isinstance(value, float) else amount.decode()
    body = await client.graphql("query ($amount: Decimal!) { rlPriced(amount: $amount) }", {"amount": value})
    errors: list[dict[str, Any]] = body.get("errors") or []
    if not errors:
        return False
    assert errors[0].get("extensions", {}).get("code") == "rate_limited", body
    return True


async def _websocket(client: TestClient, amount: bytes) -> bool:
    async with client.websocket() as socket:
        await socket.send_text('{"type": "call", "id": "w1", "action": "rl_priced", "input": {"amount": ' + amount.decode() + "}}")
        answer: dict[str, Any] = await socket._answer("w1")  # pyright: ignore[reportPrivateUsage]
    if answer["type"] == "result":
        return False
    assert answer["error"]["code"] == "rate_limited", answer
    return True


DOORS = {"rest": _rest, "tool": _tool, "graphql": _graphql, "websocket": _websocket}


@pytest.mark.parametrize("door", list(DOORS))
@pytest.mark.parametrize("spellings", [TWELVE_AND_A_HALF, ZERO], ids=["12.5", "zero"])
async def test_every_spelling_of_one_decimal_shares_one_bucket(client: TestClient, door: str, spellings: tuple[bytes, ...]) -> None:
    send = DOORS[door]
    limited = [await send(client, amount) for amount in spellings]
    assert limited == [False] * COUNT + [True] * (len(spellings) - COUNT), list(zip(spellings, limited, strict=True))
    assert await send(client, OTHER) is False  # another value counts apart


def test_the_key_is_compact_and_canonical() -> None:
    from bast.rate_limits.limiter import decimal_key

    assert decimal_key(Decimal("12.50")) == decimal_key(Decimal("1.25E+1")) == decimal_key(Decimal("12.5")) == "12.5"
    assert decimal_key(Decimal("-0")) == decimal_key(Decimal("0E+5")) == decimal_key(Decimal("0.000")) == "0"
    assert decimal_key(Decimal("1E+999")) == "1E+999"  # never written out
    assert decimal_key(Decimal("1" * 990)) == "1" * 990  # no rounding to the context's 28 digits
    assert decimal_key(Decimal("1" * 990 + "1")) != decimal_key(Decimal("1" * 990 + "2"))
    assert decimal_key(Decimal("1000")) == decimal_key(Decimal("1E+3"))
    assert decimal_key(Decimal("-12.50")) != decimal_key(Decimal("12.50"))


@pytest.mark.parametrize("raw", ["NaN", "sNaN", "Infinity", "-Infinity", "abc", "", True, None, [1], {"a": 1}, "1E+999999999999999999999"])
def test_what_is_not_a_finite_decimal_is_counted_as_any_value_is(raw: object) -> None:
    from bast.rate_limits.limiter import _as_decimal  # pyright: ignore[reportPrivateUsage]

    assert _as_decimal(raw) is None


def test_an_integer_a_float_and_a_string_of_one_value_share_its_key() -> None:
    from bast.rate_limits.limiter import _as_decimal, decimal_key  # pyright: ignore[reportPrivateUsage]

    keys = {decimal_key(value) for raw in (12, 12.0, "12", " 12.000 ", Decimal("1.2E+1")) if (value := _as_decimal(raw)) is not None}
    assert keys == {"12"}


def test_only_fields_that_take_just_a_decimal_are_counted_by_value() -> None:
    from typing import Annotated

    from pydantic import AliasChoices, Field, create_model

    from bast.rate_limits.table import decimal_input_keys

    model = create_model(
        "Input",
        amount=(Decimal, ...),
        maybe=(Decimal | None, None),
        bounded=(Annotated[Decimal, Field(gt=0)], ...),
        aliased=(Decimal, Field(validation_alias=AliasChoices("Aliased", "aka"))),
        either=(Decimal | str, ...),
        rate=(float, ...),
        note=(str, ...),
    )
    assert decimal_input_keys(model) == {"amount", "maybe", "bounded", "Aliased", "aka"}


async def test_an_optional_constrained_decimal_is_counted_by_value(settings: Settings, fresh_process: None) -> None:
    """`Optional[Annotated[Decimal, Field(...)]]` and `Optional[condecimal(...)]` take a `Decimal` too (review round
    5, Shadow L1): every spelling of 12.5 shares one counter."""
    from typing import Annotated, Optional

    from pydantic import Field, condecimal

    from bast.testing.doors import rest_routes

    class RlOptional(Action):
        """Answer, at most six times a minute per amount."""

        policy = "public"
        mutates = False
        rate_limits = (RateLimit(f"{COUNT}/minute", by="input:amount"), RateLimit(f"{COUNT}/minute", by="input:price"))

        async def handle(
            self,
            ctx: Context,
            amount: Optional[Annotated[Decimal, Field(gt=0)]] = None,
            price: Optional[condecimal(gt=0)] = None,  # pyright: ignore[reportInvalidTypeForm, reportUnknownParameterType]
        ) -> dict[str, bool]:
            return {"ok": True}

    del RlOptional
    app = Bast(features=("rate_limits",), settings=settings.model_copy(update={"rate_limit_store": "memory"}))
    async with TestClient(app) as client:
        route = rest_routes(client.app)["rl_optional"]
        for field in ("amount", "price"):
            codes: list[int] = []
            for amount in TWELVE_AND_A_HALF:
                body = b'{"' + field.encode() + b'": ' + amount + b"}"
                response = await client.rest.request(route.method, route.path, content=body, headers={"Content-Type": "application/json"})
                codes.append(response.status_code)
            assert codes == [200] * COUNT + [429] * (len(TWELVE_AND_A_HALF) - COUNT), (field, codes)


def test_the_optional_spellings_of_a_decimal_take_a_decimal() -> None:
    from typing import Annotated, Optional

    from pydantic import Field, condecimal, create_model

    from bast.rate_limits.table import decimal_input_keys

    positive: Any = Annotated[Decimal, Field(gt=0)]
    constrained: Any = condecimal(gt=0)
    optional_positive: Any = positive | None
    optional_constrained: Any = Optional[constrained]
    model = create_model(
        "Input",
        a=(Optional[Annotated[Decimal, Field(gt=0)]], None),
        b=(optional_positive, None),
        c=(optional_constrained, None),
        d=(Annotated[Decimal | None, Field(description="d")], None),
        e=(Optional[Annotated[Decimal | str, Field(description="e")]], None),
    )
    assert decimal_input_keys(model) == {"a", "b", "c", "d"}
