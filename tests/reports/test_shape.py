"""`shape`: a report's rows read by its columns, coerced to their types and laid out as rows or series."""

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from bast.auth import User
from bast.errors import ConfigurationError
from bast.reports import Column, ReportData, Series
from bast.reports.shape import ColumnType, shape
from bast.serialization import to_jsonable

AT = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
SALES = (
    Column("month", "Month", type="date"),
    Column("orders", "Orders", type="integer"),
    Column("revenue", "Revenue", type="decimal"),
)


def wire(data: ReportData) -> dict[str, Any]:
    """What the doors send: `to_jsonable`, as for any action result."""
    return cast(dict[str, Any], to_jsonable(data))


def test_label_defaults_to_the_key_in_words() -> None:
    assert Column("unit_price").label == "Unit price"
    assert Column("unit_price", "Price").label == "Price"
    assert Column("n").type == "string"


# --- rows ------------------------------------------------------------------------------------------


def test_rows_report_exact_output() -> None:
    rows = [
        {"month": date(2026, 10, 1), "orders": 9, "revenue": Decimal("980.50"), "extra": "dropped"},
        {"month": date(2026, 11, 1), "orders": 12, "revenue": Decimal("1520.00")},
    ]
    data = shape("sales_by_month", SALES, None, rows, False, generated_at=AT)
    assert wire(data) == {
        "report": "sales_by_month",
        "kind": "rows",
        "generated_at": "2026-12-06T09:00:00Z",
        "truncated": False,
        "columns": [
            {"key": "month", "label": "Month", "type": "date"},
            {"key": "orders", "label": "Orders", "type": "integer"},
            {"key": "revenue", "label": "Revenue", "type": "decimal"},
        ],
        "rows": [
            {"month": "2026-10-01", "orders": 9, "revenue": "980.50"},
            {"month": "2026-11-01", "orders": 12, "revenue": "1520.00"},
        ],
    }
    assert data.model_dump(mode="json") == wire(data)


def test_generated_at_defaults_to_now_in_utc() -> None:
    before = datetime.now(UTC)
    data = shape("r", SALES, None, [], False)
    assert data.generated_at.tzinfo is not None
    assert before <= data.generated_at <= datetime.now(UTC)


def test_truncated_is_carried() -> None:
    assert shape("r", SALES, None, [], True).truncated is True


def test_a_missing_key_is_refused_naming_report_and_column() -> None:
    with pytest.raises(ConfigurationError, match=r"sales_by_month.*'revenue'"):
        shape("sales_by_month", SALES, None, [{"month": date(2026, 1, 1), "orders": 1}], False)


def test_objects_are_read_by_attribute() -> None:
    row = SimpleNamespace(month=date(2026, 1, 1), orders=3, revenue=Decimal("7"), other="x")
    assert wire(shape("r", SALES, None, [row], False))["rows"] == [{"month": "2026-01-01", "orders": 3, "revenue": "7"}]


def test_an_object_without_the_attribute_is_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"r: .*'orders'"):
        shape("r", SALES, None, [SimpleNamespace(month=None, revenue=None)], False)


def test_a_model_row_is_read_by_attribute() -> None:
    user = User(email="ada@example.com", password_hash="secret-hash", name="Ada")
    columns = (Column("email"), Column("name"))
    assert wire(shape("people", columns, None, [user], False))["rows"] == [{"email": "ada@example.com", "name": "Ada"}]


def test_a_hidden_field_of_a_model_row_is_refused() -> None:
    user = User(email="ada@example.com", password_hash="secret-hash", name="Ada")
    with pytest.raises(ConfigurationError, match=r"people.*'password_hash'.*hidden") as caught:
        shape("people", (Column("email"), Column("password_hash")), None, [user], False)
    assert "secret-hash" not in str(caught.value)


# --- coercion --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "value", "expected"),
    [
        ("integer", 3, 3),
        ("integer", Decimal("4"), 4),
        ("integer", Decimal("4.000"), 4),
        ("integer", 5.0, 5),
        ("number", 3, 3.0),
        ("number", 2.5, 2.5),
        ("number", Decimal("1.25"), 1.25),
        ("decimal", 3, "3"),
        ("decimal", Decimal("1.50"), "1.50"),
        ("decimal", "2.75", "2.75"),
        ("decimal", 0.1, "0.1"),
        ("decimal", Decimal("1E+3"), "1000"),  # a response never carries an exponent
        ("decimal", "1E+3", "1000"),
        ("decimal", Decimal("0E-10"), "0.0000000000"),
        ("boolean", True, True),
        ("boolean", 0, False),
        ("boolean", 1, True),
        ("date", date(2026, 2, 3), "2026-02-03"),
        ("datetime", datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC), "2026-02-03T04:05:06Z"),
        ("string", "pending", "pending"),
    ],
)
def test_values_are_coerced_to_the_column_type(kind: ColumnType, value: object, expected: object) -> None:
    rows = wire(shape("r", (Column("v", type=kind),), None, [{"v": value}], False))["rows"]
    assert rows == [{"v": expected}]
    assert type(rows[0]["v"]) is type(expected)


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("integer", True),
        ("integer", Decimal("1.5")),
        ("integer", 2.5),
        ("integer", "3"),
        ("number", True),
        ("number", "1.5"),
        ("number", float("nan")),
        ("number", float("inf")),
        ("number", float("-inf")),
        ("number", Decimal("NaN")),
        ("number", Decimal("Infinity")),
        ("number", Decimal("sNaN")),
        ("number", 10**400),
        ("decimal", True),
        ("decimal", "not a number"),
        ("decimal", date(2026, 1, 1)),
        ("decimal", float("nan")),
        ("decimal", float("inf")),
        ("decimal", Decimal("NaN")),
        ("decimal", Decimal("-Infinity")),
        ("decimal", "NaN"),
        ("decimal", "Infinity"),
        ("boolean", 2),
        ("boolean", "true"),
        ("date", datetime(2026, 1, 1, tzinfo=UTC)),
        ("date", "2026-01-01"),
        ("datetime", date(2026, 1, 1)),
        ("string", 5),
        ("string", Decimal("5")),
    ],
)
def test_a_value_that_does_not_fit_is_refused_without_showing_it(kind: ColumnType, value: object) -> None:
    with pytest.raises(ConfigurationError, match=rf"^r: column 'v' expects {kind}, got {type(value).__name__}$") as caught:
        shape("r", (Column("v", type=kind),), None, [{"v": value}], False)
    if isinstance(value, str):
        assert value not in str(caught.value)


@pytest.mark.parametrize("kind", ["string", "integer", "number", "decimal", "boolean", "date", "datetime"])
def test_none_passes_for_every_type(kind: ColumnType) -> None:
    assert wire(shape("r", (Column("v", type=kind),), None, [{"v": None}], False))["rows"] == [{"v": None}]


# --- series ----------------------------------------------------------------------------------------


def test_series_without_split_one_per_figure_in_label_order() -> None:
    rows = [
        {"month": date(2026, 11, 1), "orders": 12, "revenue": Decimal("1520.00")},
        {"month": date(2026, 10, 1), "orders": 9, "revenue": Decimal("980.50")},
    ]
    data = wire(shape("sales_by_month", SALES, Series(x="month"), rows, False, generated_at=AT))
    assert data == {
        "report": "sales_by_month",
        "kind": "series",
        "generated_at": "2026-12-06T09:00:00Z",
        "truncated": False,
        "columns": [
            {"key": "month", "label": "Month", "type": "date"},
            {"key": "orders", "label": "Orders", "type": "integer"},
            {"key": "revenue", "label": "Revenue", "type": "decimal"},
        ],
        "x": "month",
        "labels": ["2026-11-01", "2026-10-01"],
        "series": [
            {"key": "orders", "label": "Orders", "type": "integer", "data": [12, 9]},
            {"key": "revenue", "label": "Revenue", "type": "decimal", "data": ["1520.00", "980.50"]},
        ],
    }


def test_series_figures_choose_the_value_columns() -> None:
    rows = [{"month": date(2026, 1, 1), "orders": 1, "revenue": Decimal("2")}]
    data = wire(shape("r", SALES, Series(x="month", figures=("revenue",)), rows, False))
    assert [s["key"] for s in data["series"]] == ["revenue"]


def test_series_rows_with_the_same_x_last_wins() -> None:
    rows = [{"month": date(2026, 1, 1), "orders": 1, "revenue": None}, {"month": date(2026, 1, 1), "orders": 2, "revenue": None}]
    data = wire(shape("r", SALES, Series(x="month", figures=("orders",)), rows, False))
    assert data["labels"] == ["2026-01-01"]
    assert data["series"][0]["data"] == [2]


def test_series_split_by_one_series_per_value_with_gaps_as_null() -> None:
    columns = (Column("month", type="date"), Column("status"), Column("orders", "Orders", type="integer"))
    rows = [
        {"month": date(2026, 10, 1), "status": "pending", "orders": 4},
        {"month": date(2026, 10, 1), "status": "approved", "orders": 2},
        {"month": date(2026, 11, 1), "status": "approved", "orders": 5},
        {"month": date(2026, 11, 1), "status": None, "orders": 1},
    ]
    data = wire(shape("by_status", columns, Series(x="month", split_by="status"), rows, False))
    assert data["x"] == "month"
    assert data["labels"] == ["2026-10-01", "2026-11-01"]
    assert data["series"] == [
        {"key": "pending", "label": "pending", "type": "integer", "data": [4, None]},
        {"key": "approved", "label": "approved", "type": "integer", "data": [2, 5]},
        {"key": "null", "label": "(none)", "type": "integer", "data": [None, 1]},
    ]
    assert "rows" not in data


def test_split_keys_are_the_json_spelling_of_the_value() -> None:
    columns = (Column("day", type="integer"), Column("tag"), Column("n", type="integer"))
    rows = [{"day": 1, "tag": None, "n": 1}, {"day": 1, "tag": "", "n": 2}, {"day": 2, "tag": "vip", "n": 3}]
    data = wire(shape("r", columns, Series(x="day", split_by="tag"), rows, False))
    assert [(s["key"], s["label"], s["data"]) for s in data["series"]] == [
        ("null", "(none)", [1, None]),
        ("", "", [2, None]),
        ("vip", "vip", [None, 3]),
    ]

    flags = (Column("day", type="integer"), Column("paid", type="boolean"), Column("n", type="integer"))
    rows = [{"day": 1, "paid": True, "n": 1}, {"day": 1, "paid": False, "n": 2}]
    data = wire(shape("r", flags, Series(x="day", split_by="paid"), rows, False))
    assert [(s["key"], s["label"]) for s in data["series"]] == [("true", "true"), ("false", "false")]

    clash = [{"day": 1, "tag": None, "n": 1}, {"day": 1, "tag": "null", "n": 2}]
    with pytest.raises(
        ConfigurationError, match=r"^r: split column 'tag' has two values that spell the same series key$"
    ) as caught:
        shape("r", columns, Series(x="day", split_by="tag"), clash, False)
    assert "null" not in str(caught.value)

    numbers = (Column("day", type="integer"), Column("tier", type="integer"), Column("n", type="integer"))
    data = wire(shape("r", numbers, Series(x="day", split_by="tier"), [{"day": 1, "tier": 3, "n": 1}], False))
    assert [s["key"] for s in data["series"]] == ["3"]


def test_series_labels_are_distinct_by_json_spelling() -> None:
    columns = (Column("flag", type="boolean"), Column("n", type="integer"))
    rows = [{"flag": True, "n": 1}, {"flag": 1, "n": 2}, {"flag": False, "n": 3}]
    data = wire(shape("r", columns, Series(x="flag"), rows, False))
    assert data["labels"] == [True, False]
    assert data["series"][0]["data"] == [2, 3]


def test_empty_rows_report() -> None:
    data = wire(shape("r", SALES, None, [], False))
    assert data["rows"] == []
    assert "series" not in data and "labels" not in data and "x" not in data


def test_empty_series_report() -> None:
    data = wire(shape("r", SALES, Series(x="month"), [], False))
    assert data["labels"] == []
    assert data["series"] == [
        {"key": "orders", "label": "Orders", "type": "integer", "data": []},
        {"key": "revenue", "label": "Revenue", "type": "decimal", "data": []},
    ]
    assert "rows" not in data


def test_empty_split_series_report() -> None:
    columns = (Column("month", type="date"), Column("status"), Column("orders", type="integer"))
    data = wire(shape("r", columns, Series(x="month", split_by="status"), [], False))
    assert data["labels"] == [] and data["series"] == []


def test_report_data_is_frozen() -> None:
    data = shape("r", SALES, None, [], False)
    with pytest.raises(Exception):  # noqa: B017, PT011  (pydantic's ValidationError for a frozen model)
        data.report = "other"  # pyright: ignore[reportAttributeAccessIssue]


# --- many labels ----------------------------------------------------------------------------------


def test_five_thousand_labels_with_one_split() -> None:
    columns = (Column("day", type="integer"), Column("branch"), Column("sales", type="integer"))
    rows = [{"day": i, "branch": "north", "sales": i * 2} for i in range(5000)]
    rows.append({"day": 4999, "branch": "south", "sales": 1})  # a second split, seen last, at the last label
    data = shape("r", columns, Series(x="day", split_by="branch"), rows, False, generated_at=AT)
    assert data.labels == list(range(5000))
    assert data.series is not None
    north, south = data.series
    assert north.key == "north" and north.data == [i * 2 for i in range(5000)]
    assert south.key == "south" and south.data == [None] * 4999 + [1]


def test_an_integer_label_past_64_bits_is_still_a_label() -> None:
    columns = (Column("n", type="integer"), Column("v", type="integer"))
    big = 2**70
    data = shape("r", columns, Series(x="n"), [{"n": big, "v": 1}, {"n": 1, "v": 2}, {"n": big, "v": 3}], False)
    assert data.labels == [big, 1]
    assert data.series is not None and data.series[0].data == [3, 2]


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("decimal", Decimal("1.50")),
        ("date", date(2026, 1, 2)),
        ("datetime", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)),
        ("datetime", datetime(2026, 1, 2, 3, 4, 5)),  # naive: taken to be UTC
        ("integer", 7),
        ("number", 1.25),
        ("boolean", True),
        ("string", "x"),
    ],
)
def test_each_value_is_spelled_as_to_jsonable_spells_it(kind: ColumnType, value: object) -> None:
    data = shape("r", (Column("v", type=kind),), None, [{"v": value}, {"v": None}], False)
    assert data.rows == [{"v": to_jsonable(value)}, {"v": None}]
