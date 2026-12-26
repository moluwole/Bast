# Lookups

After this page you can filter by more than "equals": greater than, before a date, one of a list, text that contains a
word, and fields with no value.

A **lookup** is a word you add to a field's name in [`where()`](queries.md#filter-with-where), after two underscores.
`priority=2` asks for notes whose priority is 2. `priority__gt=2` asks for those above 2.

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

Every example on this page uses this model and these rows:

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

## Greater and less than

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

## One of a list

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

## Text that contains a word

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

A test for "equals" is exact on most databases: `title="groceries"` does not find "Groceries".

## Fields with no value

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
only when you have a value, as in [Build a query in steps](queries.md#build-a-query-in-steps).

`False` asks the opposite, for the notes that do have a due date:

```python title="Query"
notes = await Note.where(due__isnull=False, pinned=True).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", pinned=True, priority=1, due=date(2026, 3, 1)),
    Note(id=3, title="Call the bank", pinned=True, priority=3, due=date(2026, 2, 10)),
]
```

## Two lookups on one field

Name the field twice to ask for a range:

```python title="Query"
notes = await Note.where(priority__gte=1, priority__lte=2).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", pinned=True, priority=1, due=date(2026, 3, 1)),
    Note(id=4, title="Bank forms", pinned=False, priority=2, due=date(2026, 4, 15)),
]
```

## Common mistakes

**A lookup that does not exist.** There is no "starts with" and no "ends with". Use one from the table:

```python title="Query"
notes = await Note.where(title__startswith="Gro").get()
```

```text title="Response"
InvalidInput: Cannot filter on 'title__startswith'
```

**A lookup that asks for "not".** There is none. Ask for the values you do want, such as `pinned=False`, or `in` with a
list.

## Next

- [Making queries](queries.md): order, limit and count what you find.
- [Match one filter or another](queries.md#match-one-filter-or-another-with-bastq): join filters with "or".
- [Reference: queries and records](reference-queries.md#lookups): the lookups in short.
