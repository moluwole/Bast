# Counts and totals

After this page you can count records, add up a field, and get one total per group, such as notes per notebook or words
per month. The database does the sums, so no record is loaded.

For one count, `count()` is enough:

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
```

Rows in `Note`:

| id | title | pinned |
|---|---|---|
| 1 | Groceries | True |
| 2 | Holiday ideas | False |
| 3 | Call the bank | True |

<!-- statements: 1 -->
```python title="Query"
total = await Note.where(pinned=True).count()
```

```python title="Response"
2
```

For anything else, use `aggregate()`.

## One total for everything

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    words: int = 0
```

Rows in `Note`:

| id | title | words |
|---|---|---|
| 1 | Groceries | 10 |
| 2 | Holiday ideas | 50 |
| 3 | Call the bank | 30 |

Give each result a name, and say what it is:

<!-- statements: 1 -->
```python title="Query"
from bast.models.aggregate import Avg, Count, Max, Min, Sum

rows = await Note.query().aggregate(
    notes=Count(), total=Sum("words"), average=Avg("words"), shortest=Min("words"), longest=Max("words")
).get()
```

```python title="Response"
[
    {"notes": 3, "total": 90, "average": 30.0, "shortest": 10, "longest": 50},
]
```

The result is a list of dicts, not of notes. With no groups there is always one dict in it.

| Measure | Gives |
|---|---|
| `Count()` | how many records |
| `Count("due")` | how many records have a value in `due` |
| `Sum("words")` | the total |
| `Avg("words")` | the average |
| `Min("words")`, `Max("words")` | the smallest and the largest. They work on dates and text too |

!!! note "Number types can differ by database"
    An average of whole numbers is a `float` on SQLite and a `Decimal` on PostgreSQL. A sum of an `int` field is an `int` on SQLite and a
    `Decimal` on PostgreSQL. The values are equal. Wrap one in `int()` or `float()` when the type matters.

## One total per group

```python title="Model"
from typing import Literal

from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    status: Literal["draft", "final"] = "draft"
    words: int = 0
```

Rows in `Note`:

| id | title | status | words |
|---|---|---|---|
| 1 | Groceries | final | 10 |
| 2 | Holiday ideas | draft | 50 |
| 3 | Call the bank | final | 30 |

Name a field as text, and records with the same value in it are put together:

<!-- statements: 1 -->
```python title="Query"
from bast.models.aggregate import Count, Sum

rows = await Note.query().aggregate(status="status", notes=Count(), words=Sum("words")).get()
```

```python title="Response"
[
    {"status": "draft", "notes": 1, "words": 50},
    {"status": "final", "notes": 2, "words": 40},
]
```

The name on the left is yours: `state="status"` gives `{"state": "draft", ...}`. Name two fields to group by both.

Filter first with `where()`, as in any query. Order and limit the groups afterwards, by the names you gave:

```python title="Query"
from bast.models.aggregate import Count

rows = await (
    Note.where(words__gte=10)
    .aggregate(status="status", notes=Count())
    .order_by("-notes")
    .limit(1)
    .get()
)
```

```python title="Response"
[
    {"status": "final", "notes": 2},
]
```

Without `order_by()`, the groups come in the order of the fields you group by. There is no filter on the totals
themselves. Filter the list in Python instead, such as `[row for row in rows if row["notes"] > 1]`.

## Totals per related record

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |
| 2 | Work |
| 3 | Travel |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Groceries |
| 2 | 2 | Plan the week |
| 3 | 1 | Call the bank |

Group by the relation's column, then load the notebooks to get their names:

<!-- statements: 2 -->
```python title="Query"
from bast.models.aggregate import Count

rows = await Note.query().aggregate(notebook_id="notebook_id", notes=Count()).get()
counts = {row["notebook_id"]: row["notes"] for row in rows}
notebooks = await Notebook.query().get()
result = {notebook.name: counts.get(notebook.id, 0) for notebook in notebooks}
```

```python title="Response"
{"Home": 2, "Work": 1, "Travel": 0}
```

"Travel" has no notes, so it is in no group. `counts.get(..., 0)` gives it a zero.

To put the notebooks in the order of a total, [sort by it](queries.md#sort-by-a-count-or-a-sum).

## Totals per day, month or year

```python title="Model"
from datetime import date

from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    due: date | None = None
```

Rows in `Note`:

| id | title | due |
|---|---|---|
| 1 | Groceries | 2026-02-03 |
| 2 | Holiday ideas | 2026-03-20 |
| 3 | Call the bank | 2026-02-25 |

`Day`, `Month` and `Year` group a `date` or `datetime` field. Each group is named by its first day:

<!-- statements: 1 -->
```python title="Query"
from bast.models.aggregate import Count, Month

rows = await Note.query().aggregate(month=Month("due"), notes=Count()).get()
```

```python title="Response"
[
    {"month": date(2026, 2, 1), "notes": 2},
    {"month": date(2026, 3, 1), "notes": 1},
]
```

- A `datetime` is grouped by its day in UTC.
- A month with no records is not in the list.
- Records with no date are counted together, in a group named `None`.
- There is no week, because databases disagree on which day a week starts.

## Common mistakes

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    words: int = 0
    secret: str | None = field(default=None, max_length=50, hidden=True)
```

Rows in `Note`:

| id | title | words | secret |
|---|---|---|---|
| 1 | Groceries | 10 | None |

**Expecting 0 from an empty sum.** When nothing matches, a count is 0 but a sum is `None`. Write `row["words"] or 0`:

```python title="Query"
from bast.models.aggregate import Count, Sum

rows = await Note.where(title="Taxes").aggregate(notes=Count(), words=Sum("words")).get()
```

```python title="Response"
[
    {"notes": 0, "words": None},
]
```

**Ordering the query, not the groups.** Put `order_by()` and `limit()` after `aggregate()`:

```python title="Query"
from bast.models.aggregate import Count

rows = await Note.query().order_by("title").aggregate(title="title", notes=Count()).get()
```

```text title="Response"
ConfigurationError: Say order_by and limit on the aggregate, not on the query: Query.aggregate(...).order_by(...).limit(...)
```

**Grouping without a measure.** Say what to work out for each group:

```python title="Query"
rows = await Note.query().aggregate(title="title").get()
```

```text title="Response"
ConfigurationError: aggregate() needs a measure: add a measure such as Count()
```

**Using a hidden field.** Totals would give its values away, so Bast refuses:

```python title="Query"
from bast.models.aggregate import Max

rows = await Note.query().aggregate(secret=Max("secret")).get()
```

```text title="Response"
ConfigurationError: Note.secret is hidden: a report cannot aggregate it
```

## Next

- [Relations](relations.md): link models together.
- [Reports](../features/reports.md): turn totals into a page, a spreadsheet or a scheduled mail.
- [Reference: queries and records](reference-queries.md#measures-and-date-groups): every measure.
