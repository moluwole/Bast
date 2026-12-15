"""`Report`: declaring a report class, what it refuses, the action it becomes, and the `reports` feature."""

import dataclasses
import inspect
from collections.abc import AsyncIterator, Iterator
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal, NewType, TypedDict, cast

import pytest
from pydantic import BaseModel, ConfigDict, Field, RootModel, Secret, SecretBytes, SecretStr, model_serializer
from pydantic.dataclasses import dataclass as pydantic_dataclass

from bast import Context, Settings, actions
from bast.actions import spec_for
from bast.errors import ConfigurationError
from bast.modules import FEATURES, resolve
from bast.reports import Column, Count, Day, Max, Min, Month, Report, ReportData, Series, Sum, Year
from bast.uploads import Upload
from tests.support.shop_models import Customer

GOOD = (Column("month", type="date"), Column("orders", type="integer"), Column("revenue", type="decimal"))
MISSING: Any = object()


@pytest.fixture(autouse=True)
def _forget_reports() -> Iterator[None]:
    with actions._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


async def _query(self: Any, ctx: Context, start: date, end: date, status: str | None = None) -> list[dict[str, Any]]:
    return []


def declare(class_name: str = "SalesByMonth", base: type[Report] = Report, **body: Any) -> type[Report]:
    """A report class built from `body` (MISSING drops an entry), as a class statement would."""
    namespace: dict[str, Any] = {
        "__doc__": "Revenue and order count per month.",
        "__module__": __name__,
        "policy": "reports.sales",
        "columns": GOOD,
        "query": _query,
    } | body
    return cast(type[Report], type(class_name, (base,), {k: v for k, v in namespace.items() if v is not MISSING}))


def test_aggregate_names_are_re_exported() -> None:
    from bast.models import aggregate

    assert (Count, Sum, Day, Month, Year, Min, Max) == (
        aggregate.Count, aggregate.Sum, aggregate.Day, aggregate.Month, aggregate.Year, aggregate.Min, aggregate.Max,
    )


# --- refusals --------------------------------------------------------------------------------------


async def _handle(self: Any, ctx: Context) -> ReportData:
    raise AssertionError


def _sync_query(self: Any, ctx: Context) -> list[Any]:
    return []


async def _upload_query(self: Any, ctx: Context, file: Upload) -> list[Any]:
    return []


async def _ctx_only(self: Any) -> list[Any]:
    return []


REFUSED: list[tuple[str, dict[str, Any], str]] = [
    ("handle", {"handle": _handle}, "handle"),
    ("no query", {"query": MISSING}, "query"),
    ("sync query", {"query": _sync_query}, "query"),
    ("query without ctx", {"query": _ctx_only}, "query"),
    ("mutates", {"mutates": True}, "mutates"),
    ("columns missing", {"columns": MISSING}, "columns"),
    ("columns empty", {"columns": ()}, "columns"),
    ("columns a list", {"columns": list(GOOD)}, "columns"),
    ("column not a Column", {"columns": (Column("a"), "b")}, "columns"),
    ("duplicate keys", {"columns": (Column("a"), Column("a", "A again"))}, "'a'"),
    ("key not an identifier", {"columns": (Column("unit price"),)}, "'unit price'"),
    ("unknown column type", {"columns": (Column("a", type=cast(Any, "money")),)}, "'money'"),
    ("series not a Series", {"series": "month"}, "series"),
    ("series x unknown", {"series": Series(x="week")}, "'week'"),
    ("series figure unknown", {"series": Series(x="month", figures=("profit",))}, "'profit'"),
    ("series figures empty", {"series": Series(x="month", figures=())}, "figure"),
    ("series figure is x", {"series": Series(x="month", figures=("month",))}, "'month'"),
    ("split_by unknown", {"series": Series(x="month", split_by="branch")}, "'branch'"),
    ("split_by with two figures", {"series": Series(x="month", split_by="orders", figures=("revenue", "month"))}, "figure"),
    (
        "split_by with two default figures",
        {"columns": (*GOOD, Column("status")), "series": Series(x="month", split_by="status")},
        "figure",
    ),
    ("x is split_by", {"series": Series(x="month", split_by="month", figures=("orders",))}, "split_by"),
    ("max_rows zero", {"max_rows": 0}, "max_rows"),
    ("max_rows bool", {"max_rows": True}, "max_rows"),
    ("max_rows str", {"max_rows": "10"}, "max_rows"),
    ("cache_ttl zero", {"cache_ttl": 0}, "cache_ttl"),
    ("cache_ttl too long", {"cache_ttl": 3601}, "cache_ttl"),
    ("cache_ttl bool", {"cache_ttl": True}, "cache_ttl"),
    ("cache_ttl float", {"cache_ttl": 1.5}, "cache_ttl"),
    ("upload parameter", {"query": _upload_query}, "Upload"),
]


@pytest.mark.parametrize(("body", "match"), [(body, match) for _, body, match in REFUSED], ids=[c[0] for c in REFUSED])
def test_a_bad_declaration_is_refused_naming_the_class(body: dict[str, Any], match: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        declare(**body)
    assert "SalesByMonth" in str(caught.value)
    assert match in str(caught.value)
    assert "sales_by_month" not in actions.registry


def test_an_abstract_report_base_is_not_checked_or_registered() -> None:
    class Base(Report, abstract=True):
        max_rows = 10

    assert all(spec.action_cls is not Base for spec in actions.registry.values())
    declare(base=Base)


# --- the action it becomes -------------------------------------------------------------------------


def test_the_spec_of_a_valid_report() -> None:
    report = declare(series=Series(x="month"), cache_ttl=60)
    spec = spec_for(report)
    assert spec.name == "sales_by_month"
    assert spec.mutates is False
    assert "reports" in spec.requires
    assert spec.path == "/reports/sales-by-month"
    assert set(spec.input_model.model_fields) == {"start", "end", "status"}
    assert spec.input_model.model_fields["status"].default is None
    assert spec.output_type is ReportData
    assert spec.record_params == {}


def test_handle_has_self_ctx_then_the_query_parameters() -> None:
    report = declare()
    signature = inspect.signature(report.handle)  # pyright: ignore[reportAttributeAccessIssue]
    assert list(signature.parameters) == ["self", "ctx", "start", "end", "status"]
    assert signature.return_annotation is ReportData


async def _customer_query(self: Any, ctx: Context, customer: Customer, since: date | None = None) -> list[Any]:
    return []


def test_a_record_parameter_is_a_record_parameter() -> None:
    spec = spec_for(declare("CustomerSales", query=_customer_query))
    assert spec.record_params == {"customer": Customer}
    assert set(spec.input_model.model_fields) == {"customer_id", "since"}


def test_a_class_that_sets_path_or_name_keeps_it() -> None:
    assert spec_for(declare(path="/custom")).path == "/custom"
    spec = spec_for(declare("Other", name="monthly_sales"))
    assert spec.path == "/reports/monthly-sales"


def test_a_subclass_of_a_report_inherits_query_and_gets_its_own_path() -> None:
    parent = declare()
    child = declare("SalesByMonthApproved", base=parent)
    spec = spec_for(child)
    assert spec.path == "/reports/sales-by-month-approved"
    assert set(spec.input_model.model_fields) == {"start", "end", "status"}


def test_a_path_the_parent_sets_is_not_inherited() -> None:
    parent = declare(path="/custom")
    assert spec_for(declare("SalesByMonthApproved", base=parent)).path == "/reports/sales-by-month-approved"


def test_requires_keeps_the_report_s_own_features() -> None:
    assert spec_for(declare(requires=("jobs",))).requires == ("reports", "jobs")


# --- running handle (no database: rows already in hand) --------------------------------------------


def rows(n: int) -> list[dict[str, Any]]:
    return [{"month": date(2026, 1, i + 1), "orders": i, "revenue": Decimal(i)} for i in range(n)]


async def run(report: type[Report]) -> ReportData:
    handle = report().handle  # pyright: ignore[reportAttributeAccessIssue]
    return await handle(cast(Context, None), start=date(2026, 1, 1), end=date(2026, 2, 1))


@pytest.mark.parametrize("returned", ["list", "generator", "async generator"])
async def test_handle_reads_at_most_max_rows_and_marks_truncation(returned: str) -> None:
    async def query(self: Any, ctx: Context, start: date, end: date) -> Any:
        if returned == "list":
            return rows(5)
        if returned == "generator":
            return (row for row in rows(5))

        async def agen() -> AsyncIterator[dict[str, Any]]:
            for row in rows(5):
                yield row

        return agen()

    data = await run(declare(query=query, max_rows=3))
    assert data.truncated is True
    assert data.rows is not None and [r["orders"] for r in data.rows] == [0, 1, 2]
    assert data.report == "sales_by_month"

    exact = await run(declare("Exact", query=query, max_rows=5))
    assert exact.truncated is False and exact.rows is not None and len(exact.rows) == 5


async def test_handle_refuses_a_query_result_that_is_not_rows() -> None:
    async def query(self: Any, ctx: Context, start: date, end: date) -> Any:
        return 42

    with pytest.raises(ConfigurationError, match=r"SalesByMonth.query.*int"):
        await run(declare(query=query))


# --- the feature -----------------------------------------------------------------------------------


def test_reports_comes_just_before_ai_and_search() -> None:
    assert FEATURES[-3:] == ("reports", "ai", "search")


def test_reports_needs_the_database_feature() -> None:
    with pytest.raises(ConfigurationError, match="'reports' needs 'database'"):
        resolve(["reports"], Settings(app_key=SecretStr("reports-tests-secret-key-at-least-32-bytes")))


# --- cache_ttl and inputs the key cannot hold ------------------------------------------------------


async def _secret_query(self: Any, ctx: Context, token: SecretStr) -> list[Any]:
    return []


async def _optional_secret_query(self: Any, ctx: Context, start: date, token: SecretBytes | None = None) -> list[Any]:
    return []


async def _generic_secret_query(self: Any, ctx: Context, pin: Secret[int]) -> list[Any]:
    return []


async def _excluded_query(self: Any, ctx: Context, note: Annotated[str, Field(exclude=True)] = "") -> list[Any]:
    return []


LOSSY = [
    ("SecretStr", _secret_query, "token"),
    ("optional SecretBytes", _optional_secret_query, "token"),
    ("Secret[int]", _generic_secret_query, "pin"),
    ("exclude=True", _excluded_query, "note"),
]


@pytest.mark.parametrize(("query", "param"), [(q, p) for _, q, p in LOSSY], ids=[c[0] for c in LOSSY])
def test_cache_ttl_is_refused_on_an_input_the_key_cannot_hold(query: Any, param: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        declare(query=query, cache_ttl=60)
    message = str(caught.value)
    assert "SalesByMonth" in message and "cache_ttl" in message and repr(param) in message
    assert "sales_by_month" not in actions.registry
    declare("Uncached", query=query)  # without cache_ttl the same parameter is fine


class Credentials(BaseModel):
    user: str
    token: SecretStr


class Hidden(BaseModel):
    shown: str
    note: str = Field(default="", exclude=True)


class Wrapper(BaseModel):
    label: str
    credentials: Credentials


class Outer(BaseModel):
    wrapper: Wrapper


class Node(BaseModel):
    """A model that refers to itself, with nothing secret in it."""

    name: str
    children: list["Node"] = []


class SecretNode(BaseModel):
    """A model that refers to itself, with a secret two levels down."""

    name: str
    child: "SecretNode | None" = None
    pins: dict[str, Secret[int]] = {}


class Plain(BaseModel):
    region: str
    limit: int = 10


async def _nested_secret_query(self: Any, ctx: Context, credentials: Credentials) -> list[Any]:
    return []


async def _nested_excluded_query(self: Any, ctx: Context, filters: Hidden) -> list[Any]:
    return []


async def _two_levels_query(self: Any, ctx: Context, outer: Outer) -> list[Any]:
    return []


async def _list_of_models_query(self: Any, ctx: Context, logins: list[Credentials]) -> list[Any]:
    return []


async def _optional_model_query(self: Any, ctx: Context, filters: Hidden | None = None) -> list[Any]:
    return []


async def _recursive_secret_query(self: Any, ctx: Context, tree: SecretNode) -> list[Any]:
    return []


async def _recursive_plain_query(self: Any, ctx: Context, tree: Node, where: Plain, also: Plain | None = None) -> list[Any]:
    return []


NESTED_LOSSY = [
    ("model with a SecretStr", _nested_secret_query, "credentials"),
    ("model with an excluded field", _nested_excluded_query, "filters"),
    ("two levels down", _two_levels_query, "outer"),
    ("list of models", _list_of_models_query, "logins"),
    ("Optional model", _optional_model_query, "filters"),
    ("self-referencing model with a secret", _recursive_secret_query, "tree"),
]


@pytest.mark.parametrize(("query", "param"), [(q, p) for _, q, p in NESTED_LOSSY], ids=[c[0] for c in NESTED_LOSSY])
def test_cache_ttl_is_refused_on_a_secret_inside_a_model_parameter(query: Any, param: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        declare(query=query, cache_ttl=60)
    message = str(caught.value)
    assert "SalesByMonth" in message and "cache_ttl" in message and repr(param) in message
    assert "sales_by_month" not in actions.registry
    declare("Uncached", query=query)


def test_cache_ttl_is_accepted_on_models_with_nothing_secret_even_self_referencing() -> None:
    report = declare(query=_recursive_plain_query, cache_ttl=60)
    assert report.cache_ttl == 60


# Every shape a parameter's value may take that dumps without all of itself. Each is checked through the
# report's input model (as the doors validate with), so a secret or an excluded field is found wherever it is.


@dataclasses.dataclass
class StdlibLogin:
    user: str
    token: SecretStr


@pydantic_dataclass
class PydanticLogin:
    user: str
    token: SecretStr


class LoginDict(TypedDict):
    user: str
    token: SecretStr


Token = NewType("Token", SecretStr)
type TokenAlias = SecretStr
type TokenList = list[SecretStr]


class MyToken(SecretStr):
    pass


class Pin(Secret[int]):
    pass


class WithNewType(BaseModel):
    token: Token


class WithAlias(BaseModel):
    token: TokenAlias


class WithExcludeIf(BaseModel):
    shown: str
    hidden: str = Field(default="", exclude_if=lambda value: True)


@pydantic_dataclass
class DataclassExcluded:
    shown: str
    hidden: str = Field(default="", exclude=True)


@dataclasses.dataclass
class StdlibExcludeIf:
    shown: str
    hidden: Annotated[str, Field(exclude_if=lambda value: True)] = ""


class DictExcluded(TypedDict):
    shown: str
    hidden: Annotated[str, Field(exclude=True)]


class SecretRoot(RootModel[SecretStr]):
    pass


class LoginsRoot(RootModel[list[Credentials]]):
    pass


@dataclasses.dataclass
class SecretChain:
    """A dataclass that refers to itself, with a secret in it."""

    pin: Secret[int]
    next: "SecretChain | None" = None


@dataclasses.dataclass
class PlainChain:
    """A dataclass that refers to itself, with nothing secret in it."""

    name: str
    next: "PlainChain | None" = None


@pydantic_dataclass
class PydanticInitOnly:
    """An `InitVar` is taken by `__init__` and never kept, so it is left out of the dump."""

    region: str
    token: dataclasses.InitVar[str] = ""


@dataclasses.dataclass
class StdlibInitOnly:
    region: str
    token: dataclasses.InitVar[str] = ""


class ByCard(BaseModel):
    kind: Literal["card"]
    last4: str


class ByToken(BaseModel):
    kind: Literal["token"]
    token: SecretStr


Payment = Annotated[ByCard | ByToken, Field(discriminator="kind")]


class Summarised(BaseModel):
    """A model that writes its own dump: what it leaves out is its author's to know (see the docs)."""

    region: str
    limit: int

    @model_serializer
    def _summary(self) -> dict[str, Any]:
        return {"region": self.region}


class PlainDict(TypedDict):
    region: str
    limit: int


Region = NewType("Region", str)
type Limit = int


class Pending(BaseModel):
    """A model whose field names a class not defined when the report is: pydantic cannot build it yet."""

    inner: "NotYetDefined"  # pyright: ignore[reportUndefinedVariable]  # noqa: F821


def _taking(annotation: object) -> Any:
    """A query whose one parameter, `param`, is typed `annotation`."""

    async def query(self: Any, ctx: Context, param: Any) -> list[Any]:
        return []

    query.__annotations__ = query.__annotations__ | {"param": annotation}
    return query


SHAPES_LOSSY: list[tuple[str, object]] = [
    ("stdlib dataclass with a SecretStr", StdlibLogin),
    ("pydantic dataclass with a SecretStr", PydanticLogin),
    ("TypedDict with a SecretStr", LoginDict),
    ("list of TypedDicts", list[LoginDict]),
    ("tuple holding a SecretStr", tuple[str, SecretStr]),
    ("dict of lists of SecretStr", dict[str, list[SecretStr]]),
    ("set of SecretStr", set[SecretStr]),
    ("frozenset of SecretBytes", frozenset[SecretBytes]),
    ("union with a secret-bearing dataclass", int | StdlibLogin),
    ("Optional pydantic dataclass", PydanticLogin | None),
    ("Annotated model", Annotated[Credentials, Field(description="who")]),
    ("NewType of SecretStr", Token),
    ("model with a NewType field", WithNewType),
    ("PEP 695 alias of SecretStr", TokenAlias),
    ("PEP 695 alias of a list of SecretStr", TokenList),
    ("model with a PEP 695 alias field", WithAlias),
    ("subclass of SecretStr", MyToken),
    ("subclass of Secret[int]", Pin),
    ("RootModel of SecretStr", SecretRoot),
    ("RootModel of a list of models", LoginsRoot),
    ("model field with exclude_if", WithExcludeIf),
    ("pydantic dataclass field with exclude=True", DataclassExcluded),
    ("stdlib dataclass field with exclude_if", StdlibExcludeIf),
    ("TypedDict field with exclude=True", DictExcluded),
    ("self-referencing dataclass with a secret", SecretChain),
    ("pydantic dataclass with an InitVar", PydanticInitOnly),
    ("stdlib dataclass with an InitVar", StdlibInitOnly),
    ("discriminated union with a secret in one member", Payment),
]


@pytest.mark.parametrize("annotation", [a for _, a in SHAPES_LOSSY], ids=[c[0] for c in SHAPES_LOSSY])
def test_cache_ttl_is_refused_on_a_secret_or_excluded_field_in_any_shape(annotation: object) -> None:
    with pytest.raises(ConfigurationError) as caught:
        declare(query=_taking(annotation), cache_ttl=60)
    message = str(caught.value)
    assert "SalesByMonth" in message and "cache_ttl" in message and "'param'" in message
    assert "secret or excluded" in message
    assert "sales_by_month" not in actions.registry
    declare("Uncached", query=_taking(annotation))


@pytest.mark.parametrize("annotation", [Pending, list[Pending]], ids=["model", "list of models"])
def test_cache_ttl_is_refused_on_a_parameter_whose_type_cannot_be_checked(annotation: object) -> None:
    """Fail closed: a model pydantic cannot build yet (a name not defined) may hold anything, alone or nested."""
    with pytest.raises(ConfigurationError) as caught:
        declare(query=_taking(annotation), cache_ttl=60)
    message = str(caught.value)
    assert "SalesByMonth" in message and "cache_ttl" in message and "'param'" in message
    assert "could not be checked" in message
    assert "sales_by_month" not in actions.registry


def test_cache_ttl_is_accepted_on_a_model_that_writes_its_own_dump() -> None:
    """A `model_serializer` is not looked into: what it leaves out of the key is its author's responsibility,
    as the docs say (like custom serializers, `Any` and `SerializeAsAny`)."""
    report = declare(query=_taking(Summarised), cache_ttl=60)
    assert report.cache_ttl == 60


def test_an_unbuildable_input_it_cannot_pin_on_a_field_is_not_blamed_on_the_first() -> None:
    """When pydantic cannot build the input model but every field builds on its own, no field is named."""
    from bast.reports.report import _unbuildable  # pyright: ignore[reportPrivateUsage]

    class Deferred(BaseModel):
        model_config = ConfigDict(defer_build=True)
        first: int
        second: str

    assert not Deferred.__pydantic_complete__
    assert _unbuildable(Deferred) is None
    assert _unbuildable(Pending) == "inner"


def test_cache_ttl_is_refused_when_pydantic_s_secret_serializers_are_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed: `Secret[T]` is found by the function pydantic dumps it with (a private name). A pydantic that
    renames it would let a `Secret[int]` through, so then no cached report is accepted at all."""
    from bast.reports import report as report_module

    assert report_module._SECRET_SERIALIZERS  # pyright: ignore[reportPrivateUsage]  # found on the pydantic we pin
    monkeypatch.setattr(report_module, "_SECRET_SERIALIZERS", frozenset[object]())
    for annotation in (Secret[int], int):
        with pytest.raises(ConfigurationError) as caught:
            declare(query=_taking(annotation), cache_ttl=60)
        message = str(caught.value)
        assert "SalesByMonth" in message and "cache_ttl" in message and "secret" in message
        assert "sales_by_month" not in actions.registry
    declare("Uncached", query=_taking(Secret[int]))


async def _record_and_plain_query(
    self: Any, ctx: Context, customer: Customer, region: Region, limit: Limit, where: PlainDict, chain: PlainChain,
    pairs: dict[str, tuple[int, str]] | None = None,
) -> list[Any]:
    return []


def test_cache_ttl_is_accepted_on_record_parameters_and_plain_shapes() -> None:
    report = declare(query=_record_and_plain_query, cache_ttl=60)
    assert report.cache_ttl == 60


# --- max_rows ceiling ------------------------------------------------------------------------------


def test_max_rows_has_a_ceiling() -> None:
    from bast.reports.report import MAX_ROWS_CEILING

    assert MAX_ROWS_CEILING == 100_000
    declare("AtTheCeiling", max_rows=100_000)
    with pytest.raises(ConfigurationError, match=r"SalesByMonth.*max_rows.*100000"):
        declare(max_rows=100_001)
    assert "sales_by_month" not in actions.registry
