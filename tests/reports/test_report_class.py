"""`Report`: declaring a report class, what it refuses, the action it becomes, and the `reports` feature."""

import inspect
from collections.abc import AsyncIterator, Iterator
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, cast

import pytest
from pydantic import BaseModel, Field, Secret, SecretBytes, SecretStr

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


def test_reports_is_the_last_feature() -> None:
    assert FEATURES[-1] == "reports"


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


# --- max_rows ceiling ------------------------------------------------------------------------------


def test_max_rows_has_a_ceiling() -> None:
    from bast.reports.report import MAX_ROWS_CEILING

    assert MAX_ROWS_CEILING == 100_000
    declare("AtTheCeiling", max_rows=100_000)
    with pytest.raises(ConfigurationError, match=r"SalesByMonth.*max_rows.*100000"):
        declare(max_rows=100_001)
    assert "sales_by_month" not in actions.registry
