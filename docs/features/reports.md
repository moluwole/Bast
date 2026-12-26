# Reports

The `reports` feature gives you **dashboard data** as a declaration. A `Report` is a read-only
[action](../actions.md) that has parameters, a query and the columns it sends, and it answers with rows
for a table or series for a chart. Because it is an action, the [policy](../policies.md), organization
scoping, [rate limits](rate-limiting.md), [MCP](mcp.md) marking and read [auditing](audit.md) work exactly
as for any other action, on every door. Bast stays headless: it produces the data, your frontend draws it.

Use a report where you would otherwise hand-write an endpoint that groups rows, and forget one of
tenancy, the policy or caching along the way.

## Turning it on

```python
# config/app.py
features = ["database", "auth", "organizations", "reports"]
```

Needs: `database`. No install extra and no settings. A report declared in an app that does not list
`reports` is not served. With `organizations` on, every report is scoped to the caller's organization.

## A basic example

Revenue and order count per month, for a date range, optionally for one status:

```python
from datetime import UTC, date, datetime, time

from bast import Context
from bast.reports import Column, Count, Month, Report, Series, Sum


class SalesByMonth(Report):
    """Revenue and order count per month."""

    policy = "reports.sales"
    columns = (
        Column("month", "Month", type="date"),
        Column("orders", "Orders", type="integer"),
        Column("revenue", "Revenue", type="decimal"),
    )
    series = Series(x="month")  # leave it out for a table of rows
    cache_ttl = 60              # seconds; leave it out to run every time

    async def query(self, ctx: Context, start: date, end: date, status: str | None = None):
        # created_at is a datetime: a day starts at midnight UTC, as the month buckets do.
        since, until = (datetime.combine(day, time(), UTC) for day in (start, end))
        orders = Order.where(created_at__gte=since, created_at__lt=until)
        if status is not None:  # where(status=None) means IS NULL, not "any status"
            orders = orders.where(status=status)
        return orders.aggregate(month=Month("created_at"), orders=Count(), revenue=Sum("total"))
```

The parameters of `query` after `ctx` are the report's parameters. They are validated as an action's
inputs are, and the same rules apply: a parameter typed as a model is loaded in the caller's
organization, and the first one is the record the policy is checked on. A report takes no `Upload`: it
reads, it takes no files. A report never mutates (`mutates = True` is refused when the class is
defined), and it may not define `handle`; Bast builds it from `query`.

The policy is the usual one:

```python
from bast import policy

@policy("reports.sales")
def sales_readers(actor, record):
    return bool(actor.roles & {"owner", "admin"})
```

## Asking for a report

A report is served on every door like any read.

=== "REST"

    ```sh
    curl -s localhost:8000/api/reports/sales-by-month -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
      -H 'content-type: application/json' \
      -d '{"start": "2026-10-01", "end": "2027-01-01"}'
    ```

    The path is `/api/reports/` and the class name in kebab-case. A class sets `path` to change it.

=== "GraphQL"

    ```graphql
    query {
      salesByMonth(start: "2026-10-01", end: "2027-01-01")
    }
    ```

A report is a `Query` field that returns the `JSON` scalar, and the answer is the same JSON as REST. A
dashboard can ask for several reports in one GraphQL request, one field each (aliases let it ask for the
same report twice with different inputs):

```graphql
query {
  sales: salesByMonth(start: "2026-10-01", end: "2027-01-01")
  byStatus: ordersByStatus
}
```

A caller whose policy refuses a report gets `403` on REST and a `forbidden` error on GraphQL, field by
field. A report an MCP client may use is marked as any action is (`tool = True`): [MCP](mcp.md) and
[AI safety](../ai-safety.md) apply. A report reads, so it is not audited unless it sets
`audit_reads = True` ([Audit](audit.md)).

## What a report answers

The answer is a `ReportData`. It always has `report` (the report's name), `kind`, `generated_at`,
`truncated` and `columns` (the key, label and type of each column). A value of each column is spelled
as everywhere in Bast: a decimal as a string without an exponent (`"1000"`, not `"1E+3"`), a date in ISO-8601. The rest depends on the shape.

### Rows

Without `series`, `kind` is `"rows"` and there is a `rows` list with one object per row, keyed by column:

```json
{
  "report": "sales_by_month",
  "kind": "rows",
  "generated_at": "2026-12-07T09:00:00Z",
  "truncated": false,
  "columns": [
    {"key": "month", "label": "Month", "type": "date"},
    {"key": "orders", "label": "Orders", "type": "integer"},
    {"key": "revenue", "label": "Revenue", "type": "decimal"}
  ],
  "rows": [
    {"month": "2026-10-01", "orders": 9, "revenue": "1180.00"},
    {"month": "2026-11-01", "orders": 12, "revenue": "1520.00"}
  ]
}
```

Use rows for tables and KPI tiles. The fields of the other shape (`x`, `labels`, `series`) are left out,
not sent as `null`.

### Series

The same report with `series = Series(x="month")` set (one class is either rows or series, not both) answers with `kind` `"series"`. `labels` are the values of the `x` column in the
order they first appear, and each figure (every column but `x`, or the ones you name in `figures`) is one
series whose `data` lines up with `labels`:

```json
{
  "report": "sales_by_month",
  "kind": "series",
  "generated_at": "2026-12-07T09:00:00Z",
  "truncated": false,
  "columns": [
    {"key": "month", "label": "Month", "type": "date"},
    {"key": "orders", "label": "Orders", "type": "integer"},
    {"key": "revenue", "label": "Revenue", "type": "decimal"}
  ],
  "x": "month",
  "labels": ["2026-10-01", "2026-11-01"],
  "series": [
    {"key": "orders", "label": "Orders", "type": "integer", "data": [9, 12]},
    {"key": "revenue", "label": "Revenue", "type": "decimal", "data": ["1180.00", "1520.00"]}
  ]
}
```

In a series without `split_by`, if two rows have the same `x`, the last one wins.

`labels` hold only the `x` values that have rows. A month with no orders is not a label with a zero: it is
not there at all, because Bast cannot know which values your axis should have (every day, every month,
working days only). A chart that needs a continuous axis fills the gaps itself, on the frontend.

`Series(x="month", split_by="status")` turns each value of a category column into its own series, and
takes exactly one figure (the one value column). A split value with no row for an `x` is `null` in
`data`:

```json
{
  "x": "month",
  "labels": ["2026-10-01", "2026-11-01"],
  "series": [
    {"key": "approved", "label": "approved", "type": "integer", "data": [7, 12]},
    {"key": "draft", "label": "draft", "type": "integer", "data": [2, null]},
    {"key": "null", "label": "(none)", "type": "integer", "data": [null, 3]}
  ]
}
```

The key of a split series is the value as JSON spells it: a string stays as it is (so `""` stays `""`),
a boolean is `true` or `false`, a number is its digits, and a missing value is `null`, labelled
`(none)`. If two different values would spell the same key (a missing value and the text `"null"`), the
report is refused with a `ConfigurationError`, because a client could not tell the series apart.

### Columns, types and mistakes in a report

A column is `Column(key, label=None, type="string")`. The label defaults to the key in words
(`unit_price` becomes `Unit price`). The types are `string`, `integer`, `number`, `decimal`, `boolean`,
`date` and `datetime`. Only declared columns leave the report. Each value is checked against its column's
type: a `decimal` column takes a decimal, an integer or a numeric string, an `integer` column takes a
whole number (a decimal with no fraction is fine), and so on.

A report that gives Bast something that does not fit is a bug in the report, not in the request:
`ConfigurationError`, a `500` that is logged, never a guess. That covers a value of the wrong type, a row
without one of the columns, and a `NaN` or infinity in a `number` or `decimal` column (JSON has no
spelling for them). The message names the report, the column and the type of the value, never the value.
A column that names a hidden model field is refused as well, when the rows are model instances.

Mistakes in the declaration (no columns, a duplicate column key, a column key that is not a valid identifier, a column
type that is not one of the seven above, a `series` that names a column that is not there, a `max_rows` or
`cache_ttl` out of range, a `cache_ttl` on a report with a secret parameter) stop the app when the class is
defined.

## What `query` returns

- An `Aggregate`, from `Model.where(...).aggregate(...)` ([below](#grouping-and-totals-with-aggregate)).
  This is the usual answer.
- A `Query` (`Order.where(...).order_by("id")`): the rows as they are, read by the columns you declared.
- Rows you already have: an iterable or async iterable of mappings, or of objects read by attribute.

## Grouping and totals with `aggregate()`

`Query.aggregate()` is what turns a scoped query into grouped counts and sums. It is built on the same
statement as `get()`: the organization filter and the actor's policy scopes are added by the same code,
and an aggregate has no way around them.

```python
rows = await (
    Order.where(status="approved")
    .aggregate(month=Month("created_at"), orders=Count(), revenue=Sum("total"))
    .order_by("-revenue")
    .limit(12)
    .get()
)
# [{"month": date(2026, 2, 1), "orders": 14, "revenue": Decimal("1300.00")}, ...]
```

Each keyword is one output column:

- A **group key** is a field name (`status="status"`) or a bucket. Rows with the same keys fold into one
  row. With no group key the whole table is one group, so the result is always exactly one row.
- A **measure** summarises the rows of its group: `Count()` (every row), `Count("field")` (the rows where
  the field is set), `Sum`, `Avg`, `Min` and `Max` of a field. `Sum` of a group with no values is `None`.
  There must be at least one measure.
- A **bucket** folds a date or datetime field into a calendar period: `Day("created_at")`,
  `Month("created_at")` or `Year("created_at")`. The value is the first day of the bucket as a `date`
  (`date(2026, 2, 1)` for a month). There are no week buckets: the first day of a week differs by database.

Buckets are in **UTC**, whatever the database or its session time zone. On PostgreSQL a datetime column is
converted to UTC before it is cut; the other databases store UTC. A plain date column is a calendar day
already and is used as stored.

The order is the group keys ascending, so the same data always comes back the same way. Change it with
`order_by("-revenue", "month")` by **output name** (`-` is descending), and cut it with `limit(n)`. Say
both on the aggregate, not on the query: a query that already has `order_by` or `limit` is refused with a
`ConfigurationError` that says so. A report that returns an aggregate is read up to `max_rows` rows
([below](#how-many-rows)); an aggregate's own lower `limit` is kept.

A **hidden field** cannot be aggregated, as a group key, a bucket or a measure: a total of a hidden salary
or a minimum of a hidden PIN would give the secret away. Building the aggregate is refused with a
`ConfigurationError` that names the model and the field. `Count()` with no field is always fine. An
unknown field is `InvalidInput`, as in `where`.

Two things to know when you build the query part:

- `where(x=None)` means **IS NULL**, not "no filter". A report with an optional parameter narrows only
  when it is given, as the example does (`if status is not None`).
- A date filter on a **datetime** field needs datetimes. Convert the dates a caller gives to midnight UTC,
  as the example does with `datetime.combine(day, time(), UTC)`, so `end` is the first moment that is
  not included.

## How many rows

`max_rows` (default `5000`) is the most rows a report reads, whatever the query would give. The query is
run with a limit of one more than that, so Bast can tell: if there was more, the first `max_rows` rows
are sent and `truncated` is `true`. Set `max_rows` on the class for a bigger or smaller cap; it must be a
whole number from 1 to 100000 (every row read is held in memory while the answer is built). A dashboard
that shows `truncated: true` should say that the figures are partial.

## Caching

A report that is expensive and not urgent can reuse its answer for a while:

```python
class SalesByMonth(Report):
    ...
    cache_ttl = 60   # seconds, from 1 to 3600; None (the default) never caches
```

How it is kept safe:

- **Behind the policy.** The pipeline loads the record parameters in the caller's organization and checks
  the policy before the report runs, and the cache is consulted only after. A cached answer is never a way
  past the policy, and it is never served to a caller the policy refuses.
- **Keyed per organization, caller and inputs.** The key holds the report, the organization, the caller
  (actor type, id and roles) and the validated inputs (a record parameter by its id), so one organization
  or caller never receives another's rows. An absent optional record is its own key.
- **Only inputs the key can hold.** A parameter typed `SecretStr`, `SecretBytes` or `Secret[...]` (or a
  subclass, a `NewType` or a `type` alias of one), or a field marked `exclude=True` or `exclude_if=...`, has
  no value in the key: two callers with different values would share one answer. The same goes for a
  parameter that holds such a field at any depth: in a pydantic model or dataclass, a standard dataclass, a
  `TypedDict` or a `RootModel`, inside lists, tuples, dicts and sets, unions (discriminated ones included),
  `Optional` and `Annotated`, and through models that refer to themselves. A dataclass `InitVar` is taken
  by the constructor and never kept, so it has no value in the key either, and is refused the same way.
  Bast reads this from the schema pydantic validates the parameters with, so it sees every shape pydantic
  does. A parameter whose type pydantic cannot build yet
  (a name not defined when the report is, or a model that needs `model_rebuild()`) could hold anything, so
  it is refused too. `cache_ttl` on such a report is refused when the class is defined, with a
  `ConfigurationError` that names the report and the parameter. A custom serializer (`PlainSerializer`,
  `field_serializer`, `model_serializer`) that drops part of a value collapses the key in the same way, and
  Bast cannot see what it drops: keeping such a parameter out of a cached report is up to you. Likewise, a
  value typed `Any`, `object`, a bare `BaseModel` or `SerializeAsAny[...]` is checked by its declared type
  only: a secret passed through one is yours to keep out of a cached report.
- **Only the answer is kept.** An error is raised and nothing is stored, and it is never handed to another
  caller.
- **One computation per key at a time.** When several requests miss the same key at once, one computes and
  the others wait for its answer. If that computation fails or is cancelled, its error goes to its own
  caller only: the first waiting request to wake computes in its place, and the rest wait on that one. A
  request waits on at most two computations: if the one that took over fails too, each request still
  waiting computes for itself, so when a query keeps failing no request waits through more than about two
  attempts before its own.
- **A key that keeps failing gets no protection from load.** Once a request has waited on two failed
  computations it computes for itself, so with a query that keeps failing the remaining requests then
  compute at the same time, as they would with no `cache_ttl`. The cache bounds each request's wait at
  about three attempts (two it waited on, then its own); it does not add load beyond what an uncached
  report would.

What you accept by turning it on:

- **It can be stale by up to `cache_ttl` seconds.** Nothing is invalidated when data is written. Keep the
  TTL short.
- **Stale includes what a scope would now hide.** A [scope](../policies.md) that reads data that changes
  (the caller's team, assigned branches) is evaluated when the answer is computed, not on every hit. For
  up to `cache_ttl` seconds a caller can still be served rows a scope would now hide from them. For a
  report whose scope depends on changing data, use a very short TTL, or none.
- **It lives in the process, in memory.** Each worker has its own, and a restart empties it. Bast's hooks
  are process-wide, so one app per process is the supported setup, and the report cache follows the same
  rule: two apps built in one process (as tests do) share it.
- **Its size is bounded by weight.** An answer weighs its cells (rows x columns; for a series, labels x
  series), plus one per row (per label in a series, since a row costs about as much as a cell whatever its
  width), plus four per series (each series is an object of its own), plus the total length of its text
  values (and of each series' key and label) in units of 128 characters. So one column of short values
  weighs two per row, and a 1 KB text value about eight times a short one. The cache holds at most
  1,000,000 in all and at most 1024 answers. An answer weighing more than 100,000 is returned but never
  kept, so one large export cannot push every dashboard out. 20,000 rows of four columns weigh exactly
  100,000 when they are all numbers, so they are kept; with a text column the same answer weighs more, so
  the largest answer kept is somewhat smaller (anything above it is still returned, just not kept). Past
  either bound, the least recently used answers go, and expired ones are dropped as new ones are stored.
- **What that costs in memory.** A unit of weight is meant to be about 128 bytes. Measured, it took 92 to
  138 bytes in a table of rows (the most for one column of short text), 125 to 130 with 1 KB text values,
  about 50 in a series of short values, and 123 to 128 in a series split into thousands of series (short
  or 1 KB split values). So a full cache is in the region of 140 MB per worker at the worst measured.
- **Text outside Latin-1 weighs less than it costs (a known limit).** Text is counted in characters, and
  Python stores text mostly outside Latin-1 at two or four bytes a character. Such text was measured at up
  to about 460 bytes a unit, over three times the rest, so a cache full of it could use around 460 MB per
  worker.

This store will move onto the `cache` feature when that exists (a shared store, with the in-process one as
the fallback). `cache_ttl` stays as it is, so report code does not change.

## Running a report from a job or a script

`await SalesByMonth.run(start=..., end=...)` runs a report from code, inside a context. It goes through the
same pipeline as a door: the inputs are validated (`InvalidInput`), record parameters are loaded in the
organization, the policy is checked for the context's actor (`PolicyDenied`), and the cache applies. The
answer is a `ReportData`, and it is yours to change: `run()` hands back a copy, never the answer the cache
keeps, so editing its rows changes nothing for the next caller.

```python
import bast
from bast.reports import ReportData

async def monthly_numbers(organization_id: int) -> ReportData:
    async with bast.context(actor=bast.system("monthly-numbers"), org=organization_id):
        return await SalesByMonth.run(start=date(2026, 10, 1), end=date(2027, 1, 1))
```

A record parameter is given by its id, as the doors take it (`customer_id` for a parameter named
`customer`), and is loaded in the context's organization; one from another organization is `NotFound`:

```python
data = await CustomerOrders.run(customer_id=7)   # async def query(self, ctx, customer: Customer)
```

`run()` goes through the pipeline but not the doors' action middleware, so no [rate limit](rate-limiting.md)
applies: the code that calls it decides how often it runs.

Outside a context it raises `MissingContextError`. The report sees exactly what the same caller would see
over REST. A **system actor with no organization sees no tenant rows**: the tenancy rule applies to
reports as it does everywhere, so a job that builds reports for every organization runs one per
organization, as above.

## Security considerations

- A report cannot read another organization's rows through `aggregate()` or a `Query`: the filter and the
  policy scopes are built into the statement. A report that runs its own SQL through `ctx.session` steps
  outside that filter, as any action does, and then the tenancy is yours to apply.
- Only declared columns leave a report. A hidden model field cannot be aggregated (building the aggregate
  is refused), and a column that names one is refused when the rows are model instances. That protection
  covers what a report **outputs**: aggregate results and model-row columns. It does not cover what a
  report **filters or sorts on**. A `where` or `order_by` on a hidden field reveals it by inference (which
  rows come back, and in what order), all the more when the caller chooses the value. Do not filter or
  sort on a hidden field in a report.
- `mutates = False` is enforced, not trusted: every statement on the report's connection is checked,
  whether a model save, `ctx.session.execute(...)` or the session's own connection, and a write (a write
  CTE such as `WITH ... DELETE` included) is refused before it runs. On PostgreSQL the transaction is also
  `READ ONLY`. See [transactions and events](../architecture/transactions-and-events.md) for what counts as
  a write. A connection opened from the engine, the driver's own connection, or a nested `bast.context()`
  is outside the report's context and not checked. A report must not write, by any path.
- When a caller chooses a field name (a column to group or sort by), allow-list it with a `Literal`
  parameter (`group: Literal["status", "branch"]`), so input validation refuses anything else before the
  query is built.
- Set `audit_reads = True` on a report that reads sensitive data, so every run is in the
  [audit log](audit.md).
- Give a report a [rate limit](rate-limiting.md), as an expensive read: a report can be the heaviest query
  in the app. On GraphQL each root field counts as its own call, so a dashboard asking for five reports in
  one request spends five. `Report.run()` passes no rate limit (see [above](#running-a-report-from-a-job-or-a-script)).
- Keep `max_rows` as low as the dashboard needs: it is the cap on what one call reads (at most 100000).
- See the staleness rule for [caching](#caching) before you set a `cache_ttl` on a report whose scope
  reads changing data.

## Coming later

File exports of a report (CSV and the like) and scheduled reports, delivered to recipients, are planned.
They will call `Report.run`, so they get the same tenancy and policy as the doors. Neither is built yet:
see [Not in Bast yet](../project/not-yet.md).

## Common errors

| Message | Where | Cause and fix |
|---|---|---|
| `Report X defines handle: a report defines async def query(self, ctx, ...) instead` | class definition | rename `handle` to `query` |
| `Report X sets mutates: a report only reads` | class definition | remove `mutates = True` |
| `Report X: cache_ttl must be None or a whole number of seconds from 1 to 3600` | class definition | use a whole number from 1 to 3600, or None |
| `Report X: series <x, split_by or figures> names '...', which is not one of its columns` | class definition | name only declared columns in `Series` |
| `Report X: query takes an Upload ...` | class definition | a report takes no files |
| `Report X: max_rows must be a whole number from 1 to 100000` | class definition | lower `max_rows`, or split the report |
| `Report X sets cache_ttl, but query parameter '...' is or holds a secret or excluded field ...` | class definition | drop `cache_ttl`, or the secret parameter |
| `Report X sets cache_ttl, but the type of query parameter '...' could not be checked ...` | class definition | define the type first (or call `model_rebuild()`), or drop `cache_ttl` |
| `Report X sets cache_ttl, but pydantic ... does not name the functions Bast finds a Secret[...] parameter by ...` | class definition | a pydantic release Bast does not support yet: drop `cache_ttl`, or use a supported pydantic |
| `Say order_by and limit on the aggregate, not on the query` | `aggregate()` | move `order_by` and `limit` after `aggregate(...)` |
| `Order.salary is hidden: a report cannot aggregate it` | `aggregate()` | choose a field that is not hidden |
| `aggregate() needs a measure: add a measure such as Count()` | `aggregate()` | add at least one measure |
| `...: column 'x' expects decimal, got str` | running a report | the rows do not match the column's type: fix the query or the column |
| `...: split column 'status' has two values that spell the same series key` | running a report | two values (a missing one and the text `"null"`) share a key: clean the data or the column |
| `MissingContextError` | `Report.run` | call it inside `bast.context(...)` |

## Related

- Reference: [`bast.reports`](../reference/reports.md), [errors](../reference/errors.md).
- Concepts: [actions](../actions.md), [policies](../policies.md), [counts and totals](../orm/totals.md),
  [organizations](organizations.md), [jobs](jobs.md).
