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

Write a query in an action, or inside `bast.context` in a script. Anywhere else it raises `MissingContextError`.
[Contexts](first-models.md#contexts) explains why, with a full example of each.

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

### Other tests than "equals"

Add two underscores and the name of a **lookup** to the field. This finds the notes with a priority above 1:

<!-- statements: 1 -->
```python title="Query"
notes = await Note.where(priority__gt=1).get()
```

```python title="Response"
[
    Note(id=3, title="Call the bank", pinned=True, priority=3, due=date(2026, 2, 10)),
    Note(id=4, title="Bank forms", pinned=False, priority=2, due=date(2026, 4, 15)),
]
```

There are lookups for less than, one of a list, text that contains a word, and no value. [Lookups](lookups.md) shows each
one.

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

A note belongs to a notebook, so it has a `notebook_id` field that holds the notebook's id. When you know the id, filter
on that:

<!-- statements: 1 -->
```python title="Query"
notes = await Note.where(notebook_id=2).get()
```

```python title="Response"
[
    Note(id=1, notebook_id=2, title="Groceries"),
    Note(id=3, notebook_id=2, title="Call the bank"),
]
```

When you know something else about the notebook, pass a query of notebooks. This is every note whose notebook is called
Home:

<!-- statements: 1 -->
```python title="Query"
notes = await Note.where(notebook=Notebook.where(name="Home")).get()
```

```python title="Response"
[
    Note(id=1, notebook_id=2, title="Groceries"),
    Note(id=3, notebook_id=2, title="Call the bank"),
]
```

A note with no notebook, where the link [may be empty](relations.md#a-link-that-may-be-empty), never matches a query of notebooks. Find those with
`notebook_id__isnull=True`.

Do not `await` the inner query or call `get()` on it. It is a part of the outer one, so this is one statement.

The inner query finds only what it would find on its own. A notebook this user [may not see](hidden-rows.md) matches
nothing, and neither do its notes. It cannot use a [`hidden`](reference-fields.md#hidden) field of the notebook: that raises
`ConfigurationError`.

If a [cached](../features/cache.md#tags-and-invalidation) action filters by a relation, name both models in its `tags`,
here `Note` and `Notebook`. The answer changes when either does.

### Filter by the records that point here

With a [`HasMany`](relations.md#the-other-side-hasmany) on the notebook, the filter goes the other way too:

```python title="Model"
from bast import HasMany, Model, field


class Notebook(Model):
    name: str = field(max_length=100)
    notes: HasMany["Note"]


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)
    pinned: bool = False
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Work |
| 2 | Home |
| 3 | Recipes |

Rows in `Note`:

| id | notebook_id | title | pinned |
|---|---|---|---|
| 1 | 2 | Groceries | True |
| 2 | 1 | Plan the week | False |
| 3 | 2 | Call the bank | True |

These are the notebooks with at least one pinned note. Home has two, and comes back once:

<!-- statements: 1 -->
```python title="Query"
notebooks = await Notebook.where(notes=Note.where(pinned=True)).get()
```

```python title="Response"
[
    Notebook(id=2, name="Home"),
]
```

For the notebooks with any note at all, pass `Note.query()`:

```python title="Query"
notebooks = await Notebook.where(notes=Note.query()).order_by("id").get()
```

```python title="Response"
[
    Notebook(id=1, name="Work"),
    Notebook(id=2, name="Home"),
]
```

Two filters in one inner query are about the same note. This asks for a pinned note called "Plan the week", and there is
none:

```python title="Query"
notebooks = await Notebook.where(notes=Note.where(pinned=True, title="Plan the week")).get()
```

```python title="Response"
[]
```

An inner query can hold another, so you can go further than one relation.
[Many to many](relations.md#many-to-many) shows it. You can also put a relation in a
[`Q`](#match-one-filter-or-another-with-bastq).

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
- Records that are still equal are put in `id` order, so the order is the same every time.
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

Watch for a query inside a loop. One query per record is slow, and gets slower as the table grows. To find records by
what they are linked to, [filter by the relation](#filter-by-a-relation). To load what they are linked to, see
[Load them for a whole list](relations.md#load-them-for-a-whole-list).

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

**Filtering on another model's field.** Two underscores add a [lookup](lookups.md). They do not reach into another model.
Write `Note.where(notebook=Notebook.where(name="Home"))`, as in [Filter by a relation](#filter-by-a-relation):

```python title="Query"
notes = await Note.where(notebook__name="Home").get()
```

```text title="Response"
InvalidInput: Cannot filter on 'notebook__name'
```

**Passing a record to a relation.** A relation takes a query. For a record you have, filter on its id:
`notebook_id=home.id`.

```python title="Query"
home = await Notebook.find_or_fail(1)
notes = await Note.where(notebook=home).get()
```

```text title="Response"
InvalidInput: Cannot filter on 'notebook'
```

**Sorting or limiting the inner query.** It only says which notebooks match, so it takes filters and nothing else:

```python title="Query"
notes = await Note.where(notebook=Notebook.query().limit(1)).get()
```

```text title="Response"
ConfigurationError: Note.notebook: a related query takes filters only, not limit()
```

**Using a lookup that does not exist.** Use one from [the table](lookups.md):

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
[Contexts](first-models.md#contexts).

## Next

- [Long lists](long-lists.md): read a big table a page at a time.
- [Scopes](../policies.md#scopes): limit which rows each user's queries can see.
- [Counts and totals](totals.md): counts and sums per group.
