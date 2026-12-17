"""What a report declares about its output (`Column`, `Series`), what it returns (`ReportData`), and
`shape`, which turns the rows a report's query produced into that.

Only declared columns leave a report, each value coerced to its column's type and spelled as every
Bast value is (`to_jsonable`: a Decimal as a string without an exponent, a date in ISO-8601). A value that does not fit
its column (NaN or infinity included: JSON has no spelling for them), or a row without one of the
columns, is a bug in the report: ConfigurationError, never a guess, and the message names the
report, the column and the value's type, never the value.
"""

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal, cast, get_args

from pydantic import BaseModel, ConfigDict, SerializerFunctionWrapHandler, model_serializer

from bast import _json
from bast._lazy import is_model_instance
from bast.errors import ConfigurationError
from bast.serialization import _datetime, decimal_text, stored_jsonable  # pyright: ignore[reportPrivateUsage]

type ColumnType = Literal["string", "integer", "number", "decimal", "boolean", "date", "datetime"]

COLUMN_TYPES: Final[frozenset[str]] = frozenset(get_args(ColumnType.__value__))


@dataclass(frozen=True)
class Column:
    """One column of a report: the key it is read by (a mapping's key or an object's attribute) and
    sent as, the label a dashboard shows ("unit_price" -> "Unit price" unless given), and its type."""

    key: str
    label: str | None = None
    """Never None once built: None gives the key in words."""
    type: ColumnType = "string"

    def __post_init__(self) -> None:
        if self.label is None:
            object.__setattr__(self, "label", self.key.replace("_", " ").capitalize())

    @property
    def title(self) -> str:
        """The label, typed as the `str` it always is."""
        return self.label if self.label is not None else self.key


@dataclass(frozen=True)
class Series:
    """A report drawn as series rather than rows: `x` is the column along the axis; `figures` the
    value columns (every column but `x` and `split_by` when not given); `split_by` a column whose
    values each become one series (then exactly one figure).

    A split series is keyed by its value as JSON spells it: a string stays as it is ("" stays ""), a
    boolean is `true` or `false`, a number its digits, and None is `null` (labelled "(none)"). Two
    values spelling the same key (None and the string "null") are refused: ConfigurationError."""

    x: str
    figures: tuple[str, ...] | None = None
    split_by: str | None = None

    def figures_of(self, columns: Sequence[Column]) -> tuple[str, ...]:
        """The value columns: `figures`, or every column but `x` and `split_by`."""
        if self.figures is not None:
            return self.figures
        return tuple(c.key for c in columns if c.key not in (self.x, self.split_by))


class ColumnOut(BaseModel):
    """A column as the client sees it."""

    model_config = ConfigDict(frozen=True)

    key: str
    label: str
    type: ColumnType


class SeriesOut(BaseModel):
    """One series: a figure (or one `split_by` value), its values aligned with `ReportData.labels`."""

    model_config = ConfigDict(frozen=True)

    key: str
    label: str
    type: ColumnType
    data: list[Any]


_ONE_KIND_ONLY: Final = frozenset({"rows", "x", "labels", "series"})


class ReportData(BaseModel):
    """What a report returns. A rows report carries `rows` (one dict per row, keyed by column); a
    series report carries `x`, `labels` (the x values, first seen first) and `series`. The fields
    of the other kind are left out of the JSON, not sent as null. Values are already JSON values."""

    model_config = ConfigDict(frozen=True)

    report: str
    kind: Literal["rows", "series"]
    generated_at: datetime
    truncated: bool
    columns: list[ColumnOut]
    rows: list[dict[str, Any]] | None = None
    x: str | None = None
    labels: list[Any] | None = None
    series: list[SeriesOut] | None = None

    @model_serializer(mode="wrap")
    def _without_other_kind(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # The doors write a result with `model_dump(mode="json")`: drop here, not with exclude_none,
        # so every caller sees the same JSON (and a null inside a row stays).
        data = cast(dict[str, Any], handler(self))
        return {key: value for key, value in data.items() if not (key in _ONE_KIND_ONLY and value is None)}


def shape(
    report_name: str,
    columns: Sequence[Column],
    series: Series | None,
    rows: list[Any],
    truncated: bool,
    *,
    generated_at: datetime | None = None,
) -> ReportData:
    """`rows` (mappings, model instances or other objects) as the report's `ReportData`.

    In a series without `split_by`, rows with the same x value: the last one wins."""
    table = _Table(report_name, columns)
    values = [table.read(row) for row in rows]
    common: dict[str, Any] = {
        "report": report_name,
        "generated_at": generated_at if generated_at is not None else datetime.now(UTC),
        "truncated": truncated,
        "columns": [ColumnOut(key=c.key, label=c.title, type=c.type) for c in columns],
    }
    if series is None:
        return ReportData(kind="rows", rows=values, **common)
    return ReportData(kind="series", **common, **_pivot(report_name, columns, series, values))


def _pivot(report: str, columns: Sequence[Column], series: Series, values: list[dict[str, Any]]) -> dict[str, Any]:
    by_key = {c.key: c for c in columns}
    labels: list[Any] = []
    position: dict[bytes, int] = {}
    at: list[int] = []  # each row's label position, worked out once and reused by every figure
    for row in values:
        spelling = _spell(row[series.x])
        index = position.get(spelling)
        if index is None:
            index = position[spelling] = len(labels)
            labels.append(row[series.x])
        at.append(index)
    figures = series.figures_of(columns)

    out: list[SeriesOut] = []
    if series.split_by is None:
        for key in figures:
            data: list[Any] = [None] * len(labels)
            for index, row in zip(at, values, strict=True):
                data[index] = row[key]
            column = by_key[key]
            out.append(SeriesOut(key=key, label=column.title, type=column.type, data=data))
    else:
        figure = by_key[figures[0]]
        splits: dict[bytes, tuple[Any, list[Any]]] = {}
        for index, row in zip(at, values, strict=True):
            value = row[series.split_by]
            spelling = _spell(value)
            entry = splits.get(spelling)
            if entry is None:  # a new split: only now its row of gaps
                entry = splits[spelling] = (value, [None] * len(labels))
            entry[1][index] = row[figure.key]
        keys: set[str] = set()
        for value, data in splits.values():
            key = _split_key(value)
            if key in keys:  # distinct values, one key: a client could not tell the series apart
                raise ConfigurationError(
                    f"{report}: split column {series.split_by!r} has two values that spell the same series key"
                )
            keys.add(key)
            out.append(SeriesOut(key=key, label="(none)" if value is None else key, type=figure.type, data=data))
    return {"x": series.x, "labels": labels, "series": out}


def _spell(value: Any) -> bytes:
    """A JSON value's spelling, to tell labels and splits apart (`1` and `1.0` and `true` stay distinct).
    An integer past 64 bits is its digits; a lone surrogate, which JSON cannot hold, goes through the standard
    library's encoder (it escapes it)."""
    try:
        return _json.dumps(value)
    except _json.JSONEncodeError:
        return json.dumps(value).encode()


def _split_key(value: Any) -> str:
    """A split value's series key: a string as it is, anything else spelled as JSON (see `Series`), a `Decimal` by
    `str` (`stored_jsonable`), so `Decimal("1E+3")` and `Decimal("1000")` stay two series, as they always were."""
    if isinstance(value, str):
        return value
    return _json.dumps(stored_jsonable(value)).decode()


_ABSENT: Final = object()


class _Table:
    """Reads rows by a report's columns (the hidden fields of each model met looked up once), each value
    written by its column's emitter, chosen once here rather than worked out again for every value."""

    def __init__(self, report: str, columns: Sequence[Column]) -> None:
        self.report = report
        self.columns = [(column, _EMITTERS.get(column.type, _as_is)) for column in columns]
        self.hidden: dict[type, set[str]] = {}

    def read(self, row: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for column, emit in self.columns:
            value = _coerce(self.report, column, self._value(row, column.key))
            out[column.key] = None if value is None else emit(value)
        return out

    def _value(self, row: Any, key: str) -> Any:
        if isinstance(row, Mapping):
            value = cast(Mapping[str, Any], row).get(key, _ABSENT)
        else:
            if is_model_instance(row):
                from bast._redaction import _hidden_names_of  # pyright: ignore[reportPrivateUsage]

                model = type(row)
                hidden = self.hidden.get(model)
                if hidden is None:
                    hidden = self.hidden[model] = _hidden_names_of(model)
                if key in hidden:
                    raise ConfigurationError(
                        f"{self.report}: column {key!r} is a hidden field of {model.__name__}; a report never reads one"
                    )
            value = getattr(row, key, _ABSENT)
        if value is _ABSENT:
            raise ConfigurationError(f"{self.report}: a row has no value for column {key!r}")
        return value


def _as_is(value: Any) -> Any:
    return value


def _decimal(value: Decimal) -> str:
    return decimal_text(value)  # as every door writes a Decimal: never an exponent


def _date(value: date) -> str:
    return value.isoformat()


_EMITTERS: Final[Mapping[str, Callable[[Any], Any]]] = {
    "decimal": _decimal,
    "date": _date,
    "datetime": _datetime,
}
"""How a coerced value of each column type is written, as a door writes it (a Decimal by
`serialization.decimal_text`, never with an exponent; a datetime by `serialization._datetime`); a type not here
(integer, number, boolean, string) is already a JSON value."""


def _coerce(report: str, column: Column, value: Any) -> Any:
    if value is None:
        return None
    kind = column.type
    result: Any = _ABSENT
    if kind == "integer":
        if isinstance(value, int) and not isinstance(value, bool):
            result = value
        elif isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
            result = int(value)
        elif isinstance(value, float) and value.is_integer():
            result = int(value)
    elif kind == "number":
        if isinstance(value, Decimal) and not value.is_finite():
            pass  # NaN (sNaN cannot even be converted) and infinity have no JSON spelling
        elif isinstance(value, int | float | Decimal) and not isinstance(value, bool):
            try:
                number = float(value)
            except OverflowError:  # an int too large for a float
                number = math.inf
            if math.isfinite(number):  # NaN and infinity have no JSON spelling
                result = number
    elif kind == "decimal":
        if isinstance(value, Decimal):
            result = value
        elif isinstance(value, int) and not isinstance(value, bool):
            result = Decimal(value)
        elif isinstance(value, float):
            result = Decimal(str(value))
        elif isinstance(value, str):
            try:
                result = Decimal(value)
            except InvalidOperation:
                pass
        if isinstance(result, Decimal) and not result.is_finite():  # "NaN" and "Infinity" are not amounts
            result = _ABSENT
    elif kind == "boolean":
        if isinstance(value, bool):
            result = value
        elif isinstance(value, int) and value in (0, 1):
            result = bool(value)
    elif kind == "date":
        if isinstance(value, date) and not isinstance(value, datetime):
            result = value
    elif kind == "datetime":
        if isinstance(value, datetime):
            result = value
    elif isinstance(value, str):  # string
        result = value
    if result is _ABSENT:
        raise ConfigurationError(f"{report}: column {column.key!r} expects {kind}, got {type(value).__name__}")
    return result
