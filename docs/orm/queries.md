# Making queries

After this page you can read records from the database: all of them, the ones that match a filter, one by its
id, in the order you want, and only as many as you need.

A **query** describes the records you want. You build it from a model, and nothing is sent to the database until
you `await` a method that reads, such as `get()`.

Each example on this page has the same parts:

- **Model**: the class you declare, with only the fields the example needs.
- **Rows**: what is in the table before the query runs.
- **Query**: the code you write.
- **Response**: what the query returns. A record is written with its field values, such as
  `Note(id=1, title="Groceries")`. Every record also has `created_at` and `updated_at`, left out here to keep it short.

## Where to write a query

A query runs inside a **context**, which tells Bast who is asking. Bast needs to know that to decide which rows they
may see. In an action, Bast has already opened the context. In a script, you open it yourself.

Here is one query written in both places. The model:

```python title="models/notes.py"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
```

The app:

```python title="app.py"
from bast import Bast, Settings

app = Bast(
    modules=["models", "actions"],
    features=["database"],
    settings=Settings(database_url="sqlite+aiosqlite:///notes.db"),
)
```

Create the table with `panther migration:create` and `panther migration:run`
([Migrations](../models.md#migrations)). Suppose it has these rows:

Rows in `Note`:

| id | title | pinned |
|---|---|---|
| 1 | Groceries | True |
| 2 | Holiday ideas | False |
| 3 | Call the bank | True |

### In an action

An [action](../actions.md) is one thing your API can do. Write the query straight into its `handle` method:

```python title="actions/pinned_notes.py"
from bast import Action, Context

from models.notes import Note


class PinnedNotes(Action):
    """The pinned notes."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> list[Note]:
        return await Note.where(pinned=True).get()
```

Call it, and the records come back as JSON:

```http title="Request"
POST /api/pinned-notes
```

```json title="Answer"
[
  {
    "id": 1,
    "title": "Groceries",
    "pinned": true,
    "created_at": "2026-03-01T09:00:00Z",
    "updated_at": "2026-03-01T09:00:00Z"
  },
  {
    "id": 3,
    "title": "Call the bank",
    "pinned": true,
    "created_at": "2026-03-01T09:00:00Z",
    "updated_at": "2026-03-01T09:00:00Z"
  }
]
```

`"public"` lets anyone call it. [Policies](../policies.md) shows how to choose who may.

### In a script

Open a context with `bast.context`, and run the query inside it:

```python title="pinned_notes.py"
import asyncio

import bast
from app import app  # building the app connects the database
from models.notes import Note


async def main() -> None:
    async with bast.context(actor=bast.system("script"), org=None):
        notes = await Note.where(pinned=True).get()
        for note in notes:
            print(note.id, note.title)


asyncio.run(main())
```

Run `python pinned_notes.py`:

```text title="Output"
1 Groceries
3 Call the bank
```

`actor` is who is asking: here, a script. `org` is the organization to read from, or `None` in an app without
organizations.

!!! warning "A query outside a context raises an error"
    ```text
    MissingContextError: No active Bast context; wrap the call in `async with context(...)`
    ```

The rest of this page shows only the query. Write it in an action, or inside `bast.context` in a script.

## Get every record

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
notes = await Note.query().get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", pinned=True),
    Note(id=2, title="Holiday ideas", pinned=False),
    Note(id=3, title="Call the bank", pinned=True),
]
```

`Note.query()` is a query for every note. `get()` runs it and returns a list of records, in the order they were created.

!!! warning "`get()` has no limit of its own"
    It loads every matching record into memory. When the table can grow, add [`limit()`](#take-only-some) or read it a
    page at a time.

## Filter with `where()`

```python title="Model"
from datetime import date

from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
    priority: int = 0
    due: date | None = None
```

Rows in `Note`:

| id | title | pinned | priority | due |
|---|---|---|---|---|
| 1 | Groceries | True | 1 | 2026-03-01 |
| 2 | Holiday ideas | False | 0 | None |
| 3 | Call the bank | True | 3 | 2026-02-10 |
| 4 | Bank forms | False | 2 | 2026-04-15 |

Name a field and the value it must have:

<!-- statements: 1 -->
```python title="Query"
notes = await Note.where(pinned=True).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", pinned=True, priority=1, due=date(2026, 3, 1)),
    Note(id=3, title="Call the bank", pinned=True, priority=3, due=date(2026, 2, 10)),
]
```

Give several filters, and a record must match all of them:

```python title="Query"
notes = await Note.where(pinned=True, priority=3).get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=True, priority=3, due=date(2026, 2, 10)),
]
```

### Lookups

For any test other than "equals", add two underscores and the name of a **lookup** to the field:

| Lookup | Matches when the field is | Example |
|---|---|---|
| none | equal to the value | `pinned=True` |
| `gt` | greater than | `priority__gt=1` |
| `gte` | greater than or equal to | `priority__gte=2` |
| `lt` | less than, or before for a date | `due__lt=date(2026, 3, 1)` |
| `lte` | less than or equal to | `due__lte=date(2026, 3, 1)` |
| `in` | one of a list of values | `priority__in=[0, 3]` |
| `contains` | text with the value inside it, in upper or lower case | `title__contains="bank"` |
| `isnull` | empty (`True`) or not empty (`False`) | `due__isnull=True` |

Numbers greater than a value, then the same with the value itself included:

```python title="Query"
notes = await Note.where(priority__gt=2).get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=True, priority=3, due=date(2026, 2, 10)),
]
```

```python title="Query"
notes = await Note.where(priority__gte=2).get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=True, priority=3, due=date(2026, 2, 10)),
    Note(id=4, title="Bank forms", pinned=False, priority=2, due=date(2026, 4, 15)),
]
```

Dates before a day, then the same with the day itself included:

```python title="Query"
from datetime import date

notes = await Note.where(due__lt=date(2026, 3, 1)).get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=True, priority=3, due=date(2026, 2, 10)),
]
```

```python title="Query"
from datetime import date

notes = await Note.where(due__lte=date(2026, 3, 1)).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", pinned=True, priority=1, due=date(2026, 3, 1)),
    Note(id=3, title="Call the bank", pinned=True, priority=3, due=date(2026, 2, 10)),
]
```

"Holiday ideas" is in neither: it has no due date, so there is nothing to compare.

One of a list of values:

```python title="Query"
notes = await Note.where(priority__in=[0, 3]).get()
```

```python title="Response"
[
    Note(id=2, title="Holiday ideas", pinned=False, priority=0, due=None),
    Note(id=3, title="Call the bank", pinned=True, priority=3, due=date(2026, 2, 10)),
]
```

An empty list is allowed, and matches nothing.

Text that contains a word:

```python title="Query"
notes = await Note.where(title__contains="bank").get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=True, priority=3, due=date(2026, 2, 10)),
    Note(id=4, title="Bank forms", pinned=False, priority=2, due=date(2026, 4, 15)),
]
```

`contains` finds "Bank" as well as "bank". On SQLite, that is only so for the letters A to Z.

### Fields with no value

`None` means "has no value":

```python title="Query"
notes = await Note.where(due__isnull=True).get()
```

```python title="Response"
[
    Note(id=2, title="Holiday ideas", pinned=False, priority=0, due=None),
]
```

`Note.where(due=None)` is the same query. So `None` never means "skip this filter": when a filter is optional, add it
only when you have a value, as in [Build a query in steps](#build-a-query-in-steps).

## Filter by a relation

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
| 1 | Work |
| 2 | Home |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 2 | Groceries |
| 2 | 1 | Plan the week |
| 3 | 2 | Call the bank |

A note belongs to a notebook, so it has a `notebook_id` field that holds the notebook's id. Filter on that:

<!-- statements: 2 -->
```python title="Query"
home = await Notebook.where(name="Home").first_or_fail()
notes = await Note.where(notebook_id=home.id).get()
```

```python title="Response"
[
    Note(id=1, notebook_id=2, title="Groceries"),
    Note(id=3, notebook_id=2, title="Call the bank"),
]
```

This takes two statements: one for the notebook, one for its notes. A filter cannot reach into another model, so
`notebook__name="Home"` is [an error](#common-mistakes).

For several notebooks, collect their ids and use `in`. It is still two statements, however many notebooks there are:

<!-- statements: 2 -->
```python title="Query"
notebooks = await Notebook.where(name__in=["Work", "Home"]).get()
notes = await Note.where(notebook_id__in=[notebook.id for notebook in notebooks]).get()
```

```python title="Response"
[
    Note(id=1, notebook_id=2, title="Groceries"),
    Note(id=2, notebook_id=1, title="Plan the week"),
    Note(id=3, notebook_id=2, title="Call the bank"),
]
```

## Match one filter or another with `bast.Q`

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
| 3 | Call the bank | False | 3 |

Filters in `where()` are joined with "and". For "or", put each side in a `Q` and join them with `|`:

```python title="Query"
from bast import Q

notes = await Note.where(Q(pinned=True) | Q(priority__gte=3)).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", pinned=True, priority=1),
    Note(id=3, title="Call the bank", pinned=False, priority=3),
]
```

A `Q` takes the same filters as `where()`. Join two with `&` when both must match. Ordinary filters can follow, and they
must match as well:

```python title="Query"
from bast import Q

pinned_or_urgent = Q(pinned=True) | Q(priority__gte=3)
notes = await Note.where(pinned_or_urgent, title__contains="bank").get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=False, priority=3),
]
```

There is no "not". Ask for the values you do want instead, such as `pinned=False`, or `in` with the choices you accept.

## Choose the order

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    priority: int | None = None
```

Rows in `Note`:

| id | title | priority |
|---|---|---|
| 1 | Groceries | 1 |
| 2 | Holiday ideas | None |
| 3 | Call the bank | 3 |
| 4 | Book a table | 1 |

```python title="Query"
notes = await Note.query().order_by("-priority", "title").get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", priority=3),
    Note(id=4, title="Book a table", priority=1),
    Note(id=1, title="Groceries", priority=1),
    Note(id=2, title="Holiday ideas", priority=None),
]
```

A `-` puts the largest first. Notes with the same priority are then sorted by title.

- Without `order_by()`, records come in `id` order, which is the order they were created.
- Records with no value in the field come last, with or without the `-`.
- A second `order_by()` replaces the first. To sort by two fields, name both in one call.

## Take only some

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
```

Rows in `Note`:

| id | title |
|---|---|
| 1 | Groceries |
| 2 | Holiday ideas |
| 3 | Call the bank |
| 4 | Book a table |

`limit()` is the most records to return:

```python title="Query"
notes = await Note.query().order_by("title").limit(2).get()
```

```python title="Response"
[
    Note(id=4, title="Book a table"),
    Note(id=3, title="Call the bank"),
]
```

`offset()` is how many to skip first:

```python title="Query"
notes = await Note.query().order_by("title").offset(2).limit(2).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries"),
    Note(id=2, title="Holiday ideas"),
]
```

The database does the cutting, so the other records are never loaded. To show a long list a page at a time, use
`paginate()` or `page()`, which also tell you whether there is more. See
[Long lists](long-lists.md).

## Get one record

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

When you know the id, use `find()`:

<!-- statements: 1 -->
```python title="Query"
note = await Note.find(2)
```

```python title="Response"
Note(id=2, title="Holiday ideas", pinned=False)
```

It returns `None` when there is no such record:

```python title="Query"
note = await Note.find(99)
```

```python title="Response"
None
```

When you know something else about the record, filter and take the `first()`. It also returns `None` when nothing
matches:

<!-- statements: 1 -->
```python title="Query"
note = await Note.where(pinned=True).order_by("title").first()
```

```python title="Response"
Note(id=3, title="Call the bank", pinned=True)
```

Two notes are pinned. `first()` does not complain about that: it returns the first one in the query's order.

If a missing record is an error, use the version that raises, so you do not have to check for `None`:

<!-- statements: 1 -->
```python title="Query"
note = await Note.find_or_fail(99)
```

```text title="Response"
NotFound: Note not found
```

`first_or_fail()` does the same for a filtered query:

<!-- statements: 1 -->
```python title="Query"
note = await Note.where(title="Taxes").first_or_fail()
```

```text title="Response"
NotFound: Note not found
```

In an action, let `NotFound` pass: the client gets a `404` answer.

## Count without loading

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

The database counts, and one number comes back. `len()` of a `get()` gives the same answer, but loads every record
first.

## Build a query in steps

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

`where()`, `order_by()`, `limit()` and `offset()` each return a new query, so you can add to one as you go. This is how
to apply a filter only when the caller gave one:

<!-- statements: 1 -->
```python title="Query"
search = "bank"  # or None, for no search

query = Note.where(pinned=True)
if search is not None:
    query = query.where(title__contains=search)
notes = await query.order_by("title").get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=True),
]
```

Two `where()` calls are joined with "and". Keep what each step returns: `query.where(...)` on a line of its own
changes nothing.

## What each call costs

| Call | Statements | Records loaded |
|---|---:|---|
| `where()`, `order_by()`, `limit()`, `offset()` | 0 | none |
| `get()` | 1 | every match, up to `limit()` |
| `first()`, `first_or_fail()`, `find()`, `find_or_fail()` | 1 | at most one |
| `count()` | 1 | none |

Watch for a query inside a loop. One query per record is slow, and gets slower as the table grows. Collect the ids
first and ask once with `in`, as in [Filter by a relation](#filter-by-a-relation).

## Common mistakes

```python title="Model"
from typing import Literal

from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)
    status: Literal["draft", "final"] = "draft"
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

Rows in `Note`:

| id | notebook_id | title | status |
|---|---|---|---|
| 1 | 1 | Groceries | draft |

**Filtering on another model's field.** Find the notebook first, then filter on `notebook_id`, as in
[Filter by a relation](#filter-by-a-relation):

```python title="Query"
notes = await Note.where(notebook__name="Home").get()
```

```text title="Response"
InvalidInput: Cannot filter on 'notebook__name'
```

**Using a lookup that does not exist.** Use one from [the table](#lookups):

```python title="Query"
notes = await Note.where(title__startswith="Gro").get()
```

```text title="Response"
InvalidInput: Cannot filter on 'title__startswith'
```

**Forgetting `await` and `get()`.** A query is only a description. Run it with `await Note.where(...).get()`:

```python title="Query"
titles = [note.title for note in Note.where(status="draft")]
```

```text title="Response"
TypeError: 'Query' object is not iterable
```

**A value that is not one of the choices.** `status` is `draft` or `final`, but `where()` does not check that, so you
get no records and no error:

```python title="Query"
notes = await Note.where(status="finished").get()
```

```python title="Response"
[]
```

If a query is empty when you expect records, check the spelling of the value first.

**Running a query outside a context.** It raises `MissingContextError`. See
[Where to write a query](#where-to-write-a-query).

## Next

- [Long lists](long-lists.md): read a big table a page at a time.
- [Scopes](../policies.md#scopes): limit which rows each user's queries can see.
- [Counts and totals](totals.md): counts and sums per group.
