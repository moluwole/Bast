"""A `Decimal` field's declared digits and places on every door (17tnw2bu3a7, tests/apps/decimal_digits.py): a value
that fits round-trips exactly, sent back at the field's places (`"1.2000"`); one with more places or more whole digits
is refused alike on REST, GraphQL, the MCP tool door, the realtime WebSocket and calls from code, with Pydantic's
detail codes, and never rounded."""

import os
import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bast import Bast
from bast.database import engine as bast_db
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import ALL_DOORS, Via

APP = "tests.apps.decimal_digits"
FEATURES = ("database", "mcp", "realtime")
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


def _places(code: str, field_places: int) -> dict[str, Any]:
    return {"code": code, "message": f"Decimal input should have no more than {field_places} decimal places"}


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_a_value_that_fits_round_trips_at_its_field_s_places(client: TestClient, via: Via) -> None:
    made = (await client.call("create_stock", {"qty": "1.2345", "rate": "7.125", "shown": "-99.999"}, via=via)).ok()
    assert (made["qty"], made["rate"], made["shown"], made["plain"]) == ("1.2345", "7.125", "-99.999", "0.00")
    read = (await client.call("get_stock", {"stock_id": made["id"]}, via=via)).ok()
    assert (read["qty"], read["rate"], read["shown"]) == ("1.2345", "7.125", "-99.999")
    short = (await client.call("create_stock", {"qty": "1.2", "rate": "7"}, via=via)).ok()
    assert (short["qty"], short["rate"]) == ("1.2000", "7.000")
    zeros = (await client.call("update_stock", {"stock_id": made["id"], "qty": "2.23450"}, via=via)).ok()
    assert zeros["qty"] == "2.2345"


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_too_many_places_is_refused_alike_on_every_door(client: TestClient, via: Via) -> None:
    created = await client.call("create_stock", {"qty": "1.23456"}, via=via)
    created.assert_error("validation_error", details={"qty": [_places("decimal_max_places", 4)]})
    made = (await client.call("create_stock", {"qty": "1"}, via=via)).ok()
    updated = await client.call("update_stock", {"stock_id": made["id"], "rate": "7.1255"}, via=via)
    updated.assert_error("validation_error", details={"rate": [_places("decimal_max_places", 3)]})
    unchanged = (await client.call("get_stock", {"stock_id": made["id"]}, via=via)).ok()
    assert unchanged["rate"] == "0.000"


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_too_many_whole_digits_is_refused(client: TestClient, via: Via) -> None:
    result = await client.call("create_stock", {"qty": "1", "rate": "1000.0"}, via=via)
    result.assert_error(
        "validation_error",
        details={
            "rate": [
                {"code": "decimal_whole_digits", "message": "Decimal input should have no more than 3 digits before the decimal point"}
            ]
        },
    )


async def test_the_undeclared_field_keeps_two_places(client: TestClient) -> None:
    result = await client.call("create_stock", {"qty": "1", "plain": "1.234"})
    result.assert_error("validation_error", details={"plain": [_places("decimal_max_places", 2)]})


async def test_the_mcp_schemas_still_name_a_decimal_string(client: TestClient) -> None:
    tools = {tool["name"]: tool for tool in await client.tools()}
    create = tools["create_stock"]["inputSchema"]
    properties = create["$defs"]["StockInput"]["properties"] if "$defs" in create else create["properties"]
    assert {key: value for key, value in properties["qty"].items() if key != "title"} == DECIMAL_SCHEMA


def test_a_38_digit_value_is_written_out_at_its_places() -> None:
    from bast.models import registry
    from bast.models.base import Model
    from bast.models.fields import field
    from tests.conftest import ALL_FEATURES

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class DigitsWide(Model):
            wide: Decimal = field(max_digits=38, decimal_places=10)

            class Meta:
                global_model = True

        registry.configure(features=frozenset(ALL_FEATURES))
        output = DigitsWide.output_model()
        value = Decimal("1234567890123456789012345678.0123456789")
        record = {"id": 1, "wide": value, "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"}
        assert output.model_validate(record).model_dump(mode="json")["wide"] == "1234567890123456789012345678.0123456789"
        negative = {**record, "wide": Decimal("-9999999999999999999999999999.9999999999")}
        assert output.model_validate(negative).model_dump(mode="json")["wide"] == "-9999999999999999999999999999.9999999999"
        record["wide"] = Decimal("1E+5")
        assert output.model_validate(record).model_dump(mode="json")["wide"] == "100000.0000000000"


def test_an_unsaved_value_with_more_places_is_written_at_the_field_s_places() -> None:
    from bast.models import registry
    from bast.models.base import Model
    from bast.models.fields import field
    from tests.conftest import ALL_FEATURES

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class DigitsCarry(Model):
            total: Decimal
            small: Decimal = field(max_digits=4, decimal_places=0)

            class Meta:
                global_model = True

        registry.configure(features=frozenset(ALL_FEATURES))
        output = DigitsCarry.output_model()
        stamp = "2026-01-01T00:00:00Z"
        record = {"id": 1, "total": Decimal("9.999"), "small": Decimal("0.00001"), "created_at": stamp, "updated_at": stamp}
        dumped = output.model_validate(record).model_dump(mode="json")
        assert (dumped["total"], dumped["small"]) == ("10.00", "0")


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_a_field_of_only_places_takes_zero(client: TestClient, via: Via) -> None:
    for sent, shown in [("0", "0.000"), (0, "0.000"), ("-0", "-0.000"), ("0.5", "0.500"), ("-0.999", "-0.999")]:
        made = await client.call("create_stock", {"qty": "1", "frac": sent}, via=via)
        assert made.ok()["frac"] == shown, sent
    refused = await client.call("create_stock", {"qty": "1", "frac": "1"}, via=via)
    refused.assert_error(
        "validation_error",
        details={"frac": [{"code": "decimal_whole_digits", "message": "Decimal input should have no more than 0 digits before the decimal point"}]},
    )


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_more_edges_are_refused_or_kept_alike(client: TestClient, via: Via) -> None:
    negative = await client.call("create_stock", {"qty": "-1.23456"}, via=via)
    negative.assert_error("validation_error", details={"qty": [_places("decimal_max_places", 4)]})
    tiny = await client.call("create_stock", {"qty": "1E-5"}, via=via)
    tiny.assert_error("validation_error", details={"qty": [_places("decimal_max_places", 4)]})
    made = (await client.call("create_stock", {"qty": "-1E-4", "maybe": None}, via=via)).ok()
    assert (made["qty"], made["maybe"]) == ("-0.0001", None)
    touched = (await client.call("update_stock", {"stock_id": made["id"], "rate": "1.5"}, via=via)).ok()
    assert (touched["qty"], touched["rate"], touched["maybe"]) == ("-0.0001", "1.500", None)
    long = await client.call("create_stock", {"qty": "1.00000000000000000000000000001"}, via=via)
    long.assert_error(
        "validation_error",
        details={"qty": [{"code": "decimal_max_digits", "message": "Decimal input should have no more than 18 digits in total"}]},
    )


async def test_a_list_filter_takes_more_places_than_the_field(client: TestClient) -> None:
    (await client.call("create_stock", {"qty": "1", "maybe": "1.2345"})).ok()
    found = (await client.call("list_stocks", {"maybe": "1.23456"})).ok()
    assert found["items"] == [] if isinstance(found, dict) else found == []


WIDEST = "9999999999999999999999999999.9999999999"  # NUMERIC(38, 10)'s largest


async def test_a_38_digit_filter_is_taken(client: TestClient) -> None:
    found = (await client.call("list_stocks", {"wide": WIDEST})).ok()
    assert found["items"] == [] if isinstance(found, dict) else found == []


@pytest.mark.skipif(
    "sqlite" in (os.environ.get("TEST_DATABASE_URL") or "sqlite"),
    reason="SQLite keeps a decimal as a float (ticket 17tnw2bvrbh)",
)
@pytest.mark.parametrize("via", ALL_DOORS)
async def test_a_38_digit_value_round_trips_on_the_database(client: TestClient, via: Via) -> None:
    for sent in (WIDEST, "-" + WIDEST, "0.0000000001"):
        made = (await client.call("create_stock", {"qty": "1", "wide": sent}, via=via)).ok()
        assert made["wide"] == sent
        assert (await client.call("get_stock", {"stock_id": made["id"]}, via=via)).ok()["wide"] == sent
