# Reference: queries and records

Every lookup and method for reading and writing records. To learn them in order, start with
[Making queries](queries.md).

`Model` stands for a model of yours, such as `Note`. Methods marked `async` need `await`, and run inside a
[context](first-models.md#contexts).

A query leaves out soft-deleted rows, rows of other organizations, and rows the caller's
[scopes](../policies.md#scopes) hide. There are two exceptions:

- A system actor, such as `bast.system("script")`, skips the scopes.
- A [global model](reference-fields.md#metaglobal_model) gets no organization filter. If its rows do belong to an
  organization, as those of `Membership` do, filter on `organization_id` yourself.

## Starting a query and finding records

The examples use this model and these rows:

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
    priority: int = 0
```

Rows in `Note`:

| id | title | pinned | priority |
|---|---|---|---|
| 1 | Groceries | True | 1 |
| 2 | Holiday ideas | False | 0 |
| 3 | Call the bank | True | 3 |

### `Model.query()`

```python title="Signature"
def query() -> Query
```

A query for every record.

```python title="Query"
notes = await Note.query().get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", pinned=True, priority=1),
    Note(id=2, title="Holiday ideas", pinned=False, priority=0),
    Note(id=3, title="Call the bank", pinned=True, priority=3),
]
```

### `Model.where()`

```python title="Signature"
def where(*groups: Q, **filters) -> Query
```

A query for the records that match. The same as `query().where(...)`: see [`Query.where()`](#querywhere).

```python title="Query"
notes = await Note.where(pinned=False).get()
```

```python title="Response"
[
    Note(id=2, title="Holiday ideas", pinned=False, priority=0),
]
```

### `Model.find()`

```python title="Signature"
async def find(id: int) -> Model | None
```

The record with this id, or `None`. One statement.

```python title="Query"
note = await Note.find(2)
```

```python title="Response"
Note(id=2, title="Holiday ideas", pinned=False, priority=0)
```

### `Model.find_or_fail()`

```python title="Signature"
async def find_or_fail(id: int) -> Model
```

The record with this id. Raises `NotFound` when there is none, which a client sees as a `404`. One statement.

```python title="Query"
note = await Note.find_or_fail(99)
```

```text title="Response"
NotFound: Note not found
```

## Building a query

Each of these returns a new query and sends nothing to the database.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
    priority: int = 0
```

Rows in `Note`:

| id | title | pinned | priority |
|---|---|---|---|
| 1 | Groceries | True | 1 |
| 2 | Holiday ideas | False | 0 |
| 3 | Call the bank | True | 3 |

### `Query.where()`

```python title="Signature"
def where(*groups: Q, **filters) -> Query
```

Keeps the records that match every filter: `field=value`, or `field__lookup=value` with one of the
[lookups](#lookups). Chained calls are joined with "and". Pass [`Q`](queries.md#match-one-filter-or-another-with-bastq)
groups first for "or". An unknown field or lookup raises `InvalidInput`.

A relation's name takes a query of the other model: `Note.where(notebook=Notebook.where(name="Home"))`. See
[Filter by a relation](queries.md#filter-by-a-relation).

```python title="Query"
from bast import Q

notes = await Note.query().where(Q(priority=0) | Q(priority=3)).where(pinned=True).get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=True, priority=3),
]
```

### `Query.order_by()`

```python title="Signature"
def order_by(*fields: str | Related) -> Query
```

Sorts by these fields. `-` before a name puts the largest first. Records with no value come last. It replaces an earlier
`order_by()`. Without it, the order is by `id`. [`Related`](#related) sorts by another model.

```python title="Query"
notes = await Note.query().order_by("-priority").get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=True, priority=3),
    Note(id=1, title="Groceries", pinned=True, priority=1),
    Note(id=2, title="Holiday ideas", pinned=False, priority=0),
]
```

### `Query.limit()`

```python title="Signature"
def limit(n: int) -> Query
```

At most `n` records. `count()` then counts no more than `n`. `paginate()` and `page()` ignore it.

```python title="Query"
notes = await Note.query().limit(1).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", pinned=True, priority=1),
]
```

### `Query.offset()`

```python title="Signature"
def offset(n: int) -> Query
```

Skips the first `n` records, in `get()`, `first()` and `count()`. The database still reads them, so a large number is
slow. `paginate()` and `page()` ignore it.

```python title="Query"
notes = await Note.query().offset(2).get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=True, priority=3),
]
```

### `Query.for_update()`

```python title="Signature"
def for_update(*, key_share: bool = False, nowait: bool = False, skip_locked: bool = False) -> Query
```

Locks the records it reads until the context ends, so that nobody else changes them in between. See
[Locking rows](bulk-and-locks.md#take-turns-with-a-lock).

- `nowait=True`: raise `Busy` instead of waiting for a record someone else has locked.
- `skip_locked=True`: leave out the records others have locked. Not with `nowait`.
- `key_share=True`: a lighter lock, which on some databases lets others add records that point at this one.

```python title="Query"
note = await Note.where(id=1).for_update().first_or_fail()
note.priority += 1
await note.save()
```

```python title="Response"
Note(id=1, title="Groceries", pinned=True, priority=2)
```

## Sorting by another model

```python title="Model"
from bast import HasMany, Model, field


class Notebook(Model):
    name: str = field(max_length=100)
    notes: HasMany["Note"]


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Work |
| 2 | Home |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Plan the week |
| 2 | 2 | Groceries |
| 3 | 2 | Call the bank |

### `Related`

```python title="Signature"
def Related(relation: str, value: str | Measure, query: Query | None = None)
```

What [`order_by()`](#queryorder_by) sorts by when it is not a field of the model itself. Put `-` in front to sort
descending. [Sort by something related](queries.md#sort-by-something-related) shows each kind.

- `relation`: the name of a relation. For a total, dots lead through more than one `HasMany`:
  `"variants.stock_levels"`.
- `value`: for a link to a parent, the name of one of its fields. For a `HasMany`, `Count()`, `Sum(...)`, `Min(...)` or
  `Max(...)`.
- `query`: which records the total counts, as a query of the last model with filters only. All of them when left out.

A record with nothing to sort by comes last in both directions. `Count` and `Sum` of no records are 0. It adds no statement,
but every page reads all the related records the caller can see.

`ConfigurationError` when:

- the field is `hidden`, or the total is an `Avg`;
- `Sum` is given a field that is not a number, or `Min` or `Max` a `bool`, a `UUID` or JSON;
- the query is locked with `for_update()`;
- `paginate()` is asked to sort by the `Sum` of a `float` field;
- the related rows belong to an organization and the model you sort does not, as from `User` to `Membership`. For a total,
  pass a `query` that filters `organization_id`. A field sort, or such a model in the middle of a path, takes no query and
  is always refused.

A `Sum` of an `int` field must fit in 64 bits, as the field itself does.

```python title="Query"
from bast import Related
from bast.models.aggregate import Count

notes = await Note.query().order_by(Related("notebook", "name"), "title").get()
notebooks = await Notebook.query().order_by(-Related("notes", Count())).get()
result = ([note.title for note in notes], [notebook.name for notebook in notebooks])
```

```python title="Response"
(["Call the bank", "Groceries", "Plan the week"], ["Home", "Work"])
```

## Loading related records

```python title="Model"
from bast import HasMany, Model, field


class Notebook(Model):
    name: str = field(max_length=100)
    notes: HasMany["Note"]


class Note(Model):
    notebook: Notebook | None
    title: str = field(max_length=200)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Groceries |
| 2 | None | Loose page |

### `Query.with_related()`

```python title="Signature"
def with_related(*relations: str) -> Query
```

Loads these relations of every record that `get()`, `first()`, `first_or_fail()`, `paginate()` or `page()` returns, so that
each reads as an attribute. [Load them for a whole list](relations.md#load-them-for-a-whole-list) shows when to use it.

- A dot leads to the next relation: `"tag_links.tag"` loads the links, and the tag of each.
- Calls add up, and a relation named twice loads once.
- A link to a parent is the record or `None`. A `HasMany` is a list of at most `MAX_PAGE_SIZE` (100) records for each
  parent, in the order of their ids.
- The related records are scoped as a query of their own model is: organization, scopes and soft delete.
- Each relation takes one statement for a page: one for every 500 different parents, or for every 50 records that have a
  `HasMany`. A `get()` of thousands of records sends more.
- `count()` ignores it.

`InvalidInput` for a name that is not a relation. `ConfigurationError` when:

- no relation is named;
- the query goes on to `update()` or `aggregate()`, or is given to a filter or to `Related`;
- the related rows belong to an organization and the model does not, as from `User` to `Membership`. Query them instead, with
  a filter on `organization_id`.

One answer differs from [`related()`](#modelrelated). A `Membership` belongs to no organization, but names one. When such a
record and a record of an organization are linked, in either direction, and the two name different organizations,
`with_related()` on the organization's model does not load it: it gives `None`, or leaves the record out of the list.
`related()` does not check that, and gives it.

Name the relations in your own code. A name taken from a client lets it choose how much each request loads.

<!-- statements: 2 -->
```python title="Query"
notes = await Note.query().with_related("notebook").get()
result = [(note.title, note.notebook and note.notebook.name) for note in notes]
```

```python title="Response"
[("Groceries", "Home"), ("Loose page", None)]
```

## Running a query

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
    priority: int = 0
```

Rows in `Note`:

| id | title | pinned | priority |
|---|---|---|---|
| 1 | Groceries | True | 1 |
| 2 | Holiday ideas | False | 0 |
| 3 | Call the bank | True | 3 |

### `Query.get()`

```python title="Signature"
async def get() -> list[Model]
```

Every match, as a list. There is no limit unless you set one, and no `all()`: this is it. One
statement.

```python title="Query"
notes = await Note.where(pinned=True).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", pinned=True, priority=1),
    Note(id=3, title="Call the bank", pinned=True, priority=3),
]
```

### `Query.first()`

```python title="Signature"
async def first() -> Model | None
```

The first match in the query's order, or `None`. One statement.

```python title="Query"
note = await Note.query().order_by("title").first()
```

```python title="Response"
Note(id=3, title="Call the bank", pinned=True, priority=3)
```

### `Query.first_or_fail()`

```python title="Signature"
async def first_or_fail() -> Model
```

The first match. Raises `NotFound` when there is none. One statement.

```python title="Query"
note = await Note.where(title="Taxes").first_or_fail()
```

```text title="Response"
NotFound: Note not found
```

### `Query.count()`

```python title="Signature"
async def count() -> int
```

How many records match. No record is loaded. One statement.

```python title="Query"
total = await Note.where(pinned=True).count()
```

```python title="Response"
2
```

### `Query.paginate()`

```python title="Signature"
async def paginate(first: int | None = None, after: str | None = None) -> Page
```

At most `first` records (25 when left out, 100 at most), starting after the cursor `after`. One statement. It does not
sort by a `hidden` field, whose value the cursor would show. See [Long lists](long-lists.md).

```python title="Query"
page = await Note.query().paginate(first=2)
```

```python title="Response"
Page(
    items=[
        Note(id=1, title="Groceries", pinned=True, priority=1),
        Note(id=2, title="Holiday ideas", pinned=False, priority=0),
    ],
    next_cursor="...",
)
```

### `Query.page()`

```python title="Signature"
async def page(number: int = 1, size: int | None = None) -> OffsetPage
```

Page `number`, counted from 1, with `size` records (25 when left out, more than 100 is refused), and the total. Two
statements. See [Long lists](long-lists.md#page-3-of-12-page).

```python title="Query"
page = await Note.query().page(number=2, size=2)
```

```python title="Response"
OffsetPage(items=[Note(id=3, title="Call the bank", pinned=True, priority=3)],
           total_count=3, page=2, page_size=2, has_next_page=False)
```

### `Query.aggregate()`

```python title="Signature"
def aggregate(**outputs: str | Measure | Bucket) -> Aggregate
```

Counts and totals instead of records. Each name is one value in the result: a field's name to group by, a
[measure or a date group](#measures-and-date-groups). See [Counts and totals](totals.md).
The query may not have `order_by()`, `limit()` or `offset()`: put them on the result.

```python title="Query"
from bast.models.aggregate import Count

rows = await Note.query().aggregate(pinned="pinned", notes=Count()).get()
```

```python title="Response"
[{"pinned": False, "notes": 1}, {"pinned": True, "notes": 2}]
```

### `Query.update()`

```python title="Signature"
async def update(**values) -> int
```

Sets the values on every match, and returns how many records changed. One statement, however many match, or two on MySQL and MariaDB, where Bast
reads the ids of the matches first. A
value must have the field's type already (`Decimal("3.50")`, not `"3.50"`) and fit its length, digits and choices, as
for `save()`. `read_only`
and `hidden` are not checked, so never pass it a request body as it came. A query with `order_by()`, `limit()` or
`offset()` is refused. See
[Updating many rows at once](bulk-and-locks.md#change-every-match).

```python title="Query"
changed = await Note.where(pinned=True).update(priority=5)
```

```python title="Response"
2
```

## Records

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
    priority: int = 0
```

Rows in `Note`:

| id | title | pinned | priority |
|---|---|---|---|
| 1 | Groceries | True | 1 |
| 2 | Holiday ideas | False | 0 |
| 3 | Call the bank | True | 3 |

### `Model.save()`

```python title="Signature"
async def save() -> None
```

Adds a new record, or writes the changed fields of one you loaded. Sets `id`, `created_at` and `updated_at`. Raises
`InvalidInput` when a value [does not fit its field](saving.md#when-a-value-does-not-fit-its-field), before anything is
sent, and when the database refuses. One statement, or none when nothing changed. See
[Saving and deleting](saving.md).

```python title="Query"
note = Note(title="Book a table")
await note.save()
```

```python title="Response"
Note(id=4, title="Book a table", pinned=False, priority=0)
```

### `Model.delete()`

```python title="Signature"
async def delete() -> None
```

Deletes the record. What happens to records that point at it is up to their
[`on_delete`](relations.md#delete-a-record-others-point-at).

```python title="Query"
note = await Note.find_or_fail(1)
await note.delete()
left = await Note.query().count()
```

```python title="Response"
2
```

### `Model.related()`

```python title="Signature"
async def related(name: str) -> Model | list[Model] | None
```

Loads what the record links to: one record or `None`, or a list for a `HasMany`, of at most 100. One statement each time, so
[do not call it in a loop](relations.md#load-them-for-a-whole-list). It does not fill in the attribute. In one case it gives a
record that [`with_related()`](#querywith_related) does not.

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

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Groceries |

```python title="Query"
note = await Note.find_or_fail(1)
notebook = await note.related("notebook")
```

```python title="Response"
Notebook(id=1, name="Home")
```

## Lookups

Add one to a field's name with two underscores: `priority__gte=2`. Without a lookup, the field must equal the value, and
`None` means "has no value". An equals test on text is exact, so "groceries" does not find "Groceries".

```python title="Model"
from datetime import date

from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    priority: int = 0
    due: date | None = None
```

Rows in `Note`:

| id | title | priority | due |
|---|---|---|---|
| 1 | Groceries | 1 | 2026-03-01 |
| 2 | Holiday ideas | 0 | None |
| 3 | Call the bank | 3 | 2026-02-10 |

### `gt`

Greater than, or after for a date.

```python title="Query"
notes = await Note.where(priority__gt=1).get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", priority=3, due=date(2026, 2, 10)),
]
```

### `gte`

Greater than or equal to.

```python title="Query"
notes = await Note.where(priority__gte=1).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", priority=1, due=date(2026, 3, 1)),
    Note(id=3, title="Call the bank", priority=3, due=date(2026, 2, 10)),
]
```

### `lt`

Less than, or before for a date.

```python title="Query"
from datetime import date

notes = await Note.where(due__lt=date(2026, 3, 1)).get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", priority=3, due=date(2026, 2, 10)),
]
```

### `lte`

Less than or equal to.

```python title="Query"
notes = await Note.where(priority__lte=1).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", priority=1, due=date(2026, 3, 1)),
    Note(id=2, title="Holiday ideas", priority=0, due=None),
]
```

### `in`

One of a list. An empty list matches nothing.

```python title="Query"
notes = await Note.where(priority__in=[0, 3]).get()
```

```python title="Response"
[
    Note(id=2, title="Holiday ideas", priority=0, due=None),
    Note(id=3, title="Call the bank", priority=3, due=date(2026, 2, 10)),
]
```

### `contains`

Text with this inside it, in upper or lower case. On SQLite, only the letters A to Z match in both cases. `%` and `_` have no
special meaning.

```python title="Query"
notes = await Note.where(title__contains="BANK").get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", priority=3, due=date(2026, 2, 10)),
]
```

### `isnull`

`True`: the field has no value. `False`: it has one. Do not use it on a `dict` field: it
does not find a saved [`None`](reference-fields.md#dictstr-any).

```python title="Query"
notes = await Note.where(due__isnull=False).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", priority=1, due=date(2026, 3, 1)),
    Note(id=3, title="Call the bank", priority=3, due=date(2026, 2, 10)),
]
```

## Measures and date groups

Import these from `bast.models.aggregate`, and use them in [`aggregate()`](#queryaggregate).

```python title="Model"
from datetime import date

from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    words: int = 0
    due: date | None = None
```

Rows in `Note`:

| id | title | words | due |
|---|---|---|---|
| 1 | Groceries | 10 | 2026-02-03 |
| 2 | Holiday ideas | 50 | None |
| 3 | Call the bank | 30 | 2026-02-25 |

### `Count`

`Count()` is how many records there are. `Count("due")` is how many have a value in `due`.

```python title="Query"
from bast.models.aggregate import Count

rows = await Note.query().aggregate(notes=Count(), with_date=Count("due")).get()
```

```python title="Response"
[{"notes": 3, "with_date": 2}]
```

### `Sum`

The total. `None` when no record has a value.

```python title="Query"
from bast.models.aggregate import Sum

rows = await Note.query().aggregate(words=Sum("words")).get()
```

```python title="Response"
[{"words": 90}]
```

### `Avg`

The average. Its Python type depends on the database.

```python title="Query"
from bast.models.aggregate import Avg

rows = await Note.query().aggregate(words=Avg("words")).get()
```

```python title="Response"
[{"words": 30.0}]
```

### `Min`

The smallest value.

```python title="Query"
from bast.models.aggregate import Min

rows = await Note.query().aggregate(words=Min("words")).get()
```

```python title="Response"
[{"words": 10}]
```

### `Max`

The largest value.

```python title="Query"
from bast.models.aggregate import Max

rows = await Note.query().aggregate(due=Max("due")).get()
```

```python title="Response"
[{"due": date(2026, 2, 25)}]
```

### `Day`

One group for each day.

```python title="Query"
from bast.models.aggregate import Count, Day

rows = await Note.query().aggregate(day=Day("due"), notes=Count()).get()
```

```python title="Response"
[
    {"day": date(2026, 2, 3), "notes": 1},
    {"day": date(2026, 2, 25), "notes": 1},
    {"day": None, "notes": 1},
]
```

### `Month`

One group for each month, named by its first day.

```python title="Query"
from bast.models.aggregate import Count, Month

rows = await Note.query().aggregate(month=Month("due"), notes=Count()).get()
```

```python title="Response"
[
    {"month": date(2026, 2, 1), "notes": 2},
    {"month": None, "notes": 1},
]
```

### `Year`

One group for each year, named by 1 January.

```python title="Query"
from bast.models.aggregate import Count, Year

rows = await Note.query().aggregate(year=Year("due"), notes=Count()).get()
```

```python title="Response"
[
    {"year": date(2026, 1, 1), "notes": 2},
    {"year": None, "notes": 1},
]
```

## Groups

The result of `aggregate()`. Its three methods work on the groups, by the names you gave.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
    priority: int = 0
```

Rows in `Note`:

| id | title | pinned | priority |
|---|---|---|---|
| 1 | Groceries | True | 1 |
| 2 | Holiday ideas | False | 0 |
| 3 | Call the bank | True | 3 |

### `Aggregate.get()`

```python title="Signature"
async def get() -> list[dict[str, Any]]
```

One dict for each group. One statement.

```python title="Query"
from bast.models.aggregate import Count

rows = await Note.query().aggregate(notes=Count()).get()
```

```python title="Response"
[{"notes": 3}]
```

### `Aggregate.order_by()`

```python title="Signature"
def order_by(*names: str) -> Aggregate
```

Sorts the groups. `-` puts the largest first. Without it, the order is by the fields you group by.

```python title="Query"
from bast.models.aggregate import Count

rows = await Note.query().aggregate(pinned="pinned", notes=Count()).order_by("-notes").get()
```

```python title="Response"
[{"pinned": True, "notes": 2}, {"pinned": False, "notes": 1}]
```

### `Aggregate.limit()`

```python title="Signature"
def limit(n: int) -> Aggregate
```

At most `n` groups.

```python title="Query"
from bast.models.aggregate import Count

rows = await Note.query().aggregate(pinned="pinned", notes=Count()).limit(1).get()
```

```python title="Response"
[{"pinned": False, "notes": 1}]
```

## Pages

What `paginate()` and `page()` return. A `Page` has `items` and `next_cursor`. An `OffsetPage` has `items`, `total_count`,
`page`, `page_size` and `has_next_page`.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
    priority: int = 0
```

Rows in `Note`:

| id | title | pinned | priority |
|---|---|---|---|
| 1 | Groceries | True | 1 |
| 2 | Holiday ideas | False | 0 |
| 3 | Call the bank | True | 3 |

### `Page.map()`

```python title="Signature"
def map(fn: Callable) -> Page
```

The same page, with `fn(record)` in place of each record. `fn` must be a plain function, not an `async` one.

```python title="Query"
page = await Note.query().paginate(first=2)
titles = page.map(lambda note: note.title)
```

```python title="Response"
Page(items=["Groceries", "Holiday ideas"], next_cursor="...")
```

### `OffsetPage.map()`

```python title="Signature"
def map(fn: Callable) -> OffsetPage
```

The same, for a numbered page. The total stays.

```python title="Query"
page = await Note.query().page(number=1, size=1)
titles = page.map(lambda note: note.title)
```

```python title="Response"
OffsetPage(items=["Groceries"], total_count=3, page=1, page_size=1, has_next_page=True)
```

## Soft delete

For a model that inherits `SoftDelete` instead of `Model`. A soft-deleted record stays in the table, and queries leave it
out. See [Soft delete](../how-to/soft-delete-and-stamps.md).

```python title="Model"
from bast import SoftDelete, field


class Note(SoftDelete):
    title: str = field(max_length=200)
```

Rows in `Note`:

| id | title |
|---|---|
| 1 | Groceries |
| 2 | Holiday ideas |

### `SoftDelete.soft_delete()`

```python title="Signature"
async def soft_delete() -> None
```

Hides the record. Nothing happens if it is hidden already.

```python title="Query"
note = await Note.find_or_fail(1)
await note.soft_delete()
notes = await Note.query().get()
```

```python title="Response"
[
    Note(id=2, title="Holiday ideas"),
]
```

### `SoftDelete.restore()`

```python title="Signature"
async def restore() -> None
```

Brings a hidden record back.

```python title="Query"
note = await Note.find_or_fail(1)
await note.soft_delete()
await note.restore()
notes = await Note.query().get()
```

```python title="Response"
[
    Note(id=1, title="Groceries"),
    Note(id=2, title="Holiday ideas"),
]
```

### `SoftDelete.force_delete()`

```python title="Signature"
async def force_delete() -> None
```

Deletes the row for good.

```python title="Query"
note = await Note.find_or_fail(1)
await note.force_delete()
notes = await Note.with_deleted().get()
```

```python title="Response"
[
    Note(id=2, title="Holiday ideas"),
]
```

### `SoftDelete.delete()`

```python title="Signature"
async def delete() -> None
```

Deletes for good, or hides when the setting `DELETE_MODE` is `soft`. The default is `hard`.

```python title="Query"
note = await Note.find_or_fail(1)
await note.delete()
notes = await Note.with_deleted().get()
```

```python title="Response"
[
    Note(id=2, title="Holiday ideas"),
]
```

### `SoftDelete.with_deleted()`

```python title="Signature"
def with_deleted() -> Query
```

Every record, hidden or not.

```python title="Query"
note = await Note.find_or_fail(1)
await note.soft_delete()
notes = await Note.with_deleted().get()
```

```python title="Response"
[
    Note(id=1, title="Groceries"),
    Note(id=2, title="Holiday ideas"),
]
```

### `SoftDelete.only_deleted()`

```python title="Signature"
def only_deleted() -> Query
```

Only the hidden records.

```python title="Query"
note = await Note.find_or_fail(1)
await note.soft_delete()
notes = await Note.only_deleted().get()
```

```python title="Response"
[
    Note(id=1, title="Groceries"),
]
```

### `SoftDelete.alive()`

```python title="Signature"
def alive() -> Query
```

Only the records that are not hidden. This is what `query()` gives you anyway.

```python title="Query"
note = await Note.find_or_fail(1)
await note.soft_delete()
notes = await Note.alive().get()
```

```python title="Response"
[
    Note(id=2, title="Holiday ideas"),
]
```

### `Query.with_deleted()`

```python title="Signature"
def with_deleted() -> Query
```

The same, on a query you have already started. `ConfigurationError` on a model that does not inherit `SoftDelete`.

```python title="Query"
note = await Note.find_or_fail(1)
await note.soft_delete()
notes = await Note.query().with_deleted().get()
```

```python title="Response"
[
    Note(id=1, title="Groceries"),
    Note(id=2, title="Holiday ideas"),
]
```

### `Query.only_deleted()`

```python title="Signature"
def only_deleted() -> Query
```

The same, on a query you have already started. `ConfigurationError` on a model that does not inherit `SoftDelete`.

```python title="Query"
note = await Note.find_or_fail(1)
await note.soft_delete()
notes = await Note.query().only_deleted().get()
```

```python title="Response"
[
    Note(id=1, title="Groceries"),
]
```

### `Query.alive()`

```python title="Signature"
def alive() -> Query
```

The same, on a query you have already started.

```python title="Query"
note = await Note.find_or_fail(1)
await note.soft_delete()
notes = await Note.query().alive().get()
```

```python title="Response"
[
    Note(id=2, title="Holiday ideas"),
]
```

## Public ids

For a model with a [public id](hidden-rows.md#an-id-that-says-nothing): a field that clients use in place of `id`.

```python title="Model"
from uuid import UUID, uuid4

from bast import Model, field


class Note(Model):
    code: UUID = field(unique=True, default=uuid4, read_only=True)
    title: str = field(max_length=200)

    class Meta:
        public_id = "code"
```

Rows in `Note`:

| id | code | title |
|---|---|---|
| 1 | 0b7e1a9c-3f52-4d1e-9a41-5b6c7d8e9f00 | Groceries |

### `Model.find_by_public_id()`

```python title="Signature"
async def find_by_public_id(value) -> Model | None
```

The record with this public id, or `None`. Text that is not a valid id also gives `None`. One statement.

```python title="Query"
note = await Note.find_by_public_id("0b7e1a9c-3f52-4d1e-9a41-5b6c7d8e9f00")
```

```python title="Response"
Note(id=1, code=UUID("0b7e1a9c-3f52-4d1e-9a41-5b6c7d8e9f00"), title="Groceries")
```

```python title="Query"
note = await Note.find_by_public_id("not an id")
```

```python title="Response"
None
```

### `Model.find_by_public_id_or_fail()`

```python title="Signature"
async def find_by_public_id_or_fail(value) -> Model
```

The same, but raises `NotFound` when there is none.

```python title="Query"
note = await Note.find_by_public_id_or_fail("not an id")
```

```text title="Response"
NotFound: Note not found
```

## Search

For a model with `Meta.search`, in an app with the `search` feature. See [Search](../features/search.md).

<!-- features: search -->
```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        search = {"text": ["title"]}
```

Rows in `Note`:

| id | title |
|---|---|
| 1 | Groceries |
| 2 | Call the bank |

### `Model.search()`

```python title="Signature"
async def search(
    q: str, *, first: int | None = None, after: str | None = None, facets=False, across_organizations=False, **filters
) -> SearchPage
```

Finds records by words, best match first. Each hit in `page.hits` has the `record` and a `snippet` of the text around the
match. On SQL Server, a change is found a moment after it is saved, not at once: a test
[waits for the index](../features/search.md#testing) first.

A global model whose rows belong to an organization is searched in the caller's organization, unless you pass
`across_organizations=True`. See [Scoping](../features/search.md#scoping).

```python title="Query"
page = await Note.search("bank")
titles = [hit.record.title for hit in page.hits]
```

```python title="Response"
["Call the bank"]
```

## Input and output shapes

Bast makes [Pydantic](https://docs.pydantic.dev/) models from yours, to check what clients send and to write JSON. You can
use them in your own code.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    views: int = field(default=0, read_only=True)
```

Rows in `Note`:

| id | title | views |
|---|---|---|
| 1 | Groceries | 7 |

### `Model.input_model()`

```python title="Signature"
def input_model(partial: bool = False) -> type[BaseModel]
```

The class that checks what a client sends to create a record, without read-only fields. A `hidden` field is
read-only unless you set `read_only=False`. With [organizations](../features/organizations.md), the column that holds the
record's organization is left out too, on a global model as well: set it from `ctx.organization_id`.
A class built while your modules load, before Bast knows the app's features, leaves it out in every app. In an app without
organizations, build the class after `Bast(...)`, or rename the field, to keep it.

With `partial=True`, it is the class for an update, where every field may be left out. Then use `model_dump(exclude_unset=True)`: without it, the fields
the client left out come back as `None`, and saving them would clear what is stored.

```python title="Query"
values = Note.input_model()(title="Tea").model_dump()
```

```python title="Response"
{"title": "Tea"}
```

### `Model.output_model()`

```python title="Signature"
def output_model() -> type[BaseModel]
```

The class that shapes what a client gets back, without hidden fields.

```python title="Query"
note = await Note.find_or_fail(1)
values = Note.output_model().model_validate(note).model_dump(include={"id", "title", "views"})
```

```python title="Response"
{"id": 1, "title": "Groceries", "views": 7}
```

### `Model.output_adapter()`

```python title="Signature"
def output_adapter() -> TypeAdapter
```

The same as a Pydantic `TypeAdapter`, the quickest way to turn one record into JSON.

```python title="Query"
note = await Note.find_or_fail(1)
adapter = Note.output_adapter()
values = adapter.dump_python(adapter.validate_python(note), include={"id", "title"})
```

```python title="Response"
{"id": 1, "title": "Groceries"}
```

### `Model.output_list_adapter()`

```python title="Signature"
def output_list_adapter() -> TypeAdapter
```

A `TypeAdapter` for a list of records.

```python title="Query"
notes = await Note.query().get()
shapes = Note.output_list_adapter().validate_python(notes)
titles = [shape.title for shape in shapes]
```

```python title="Response"
["Groceries"]
```

## Next

- [Reference: fields and `Meta`](reference-fields.md): everything a model can declare.
- [Making queries](queries.md): the same methods, explained in order.
- [Errors](../reference/errors.md): every error and the status a client gets.
