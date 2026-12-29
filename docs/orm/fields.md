# Fields

After this page you can choose a type for each field, set defaults, stop duplicates, and keep a field out of what
clients see or send.

A field is a line in a model with a name and a type. Add `field(...)` when it needs options:

```python title="Model"
from datetime import date

from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    priority: int = 0
    due: date | None = None
```

```python title="Query"
note = Note(title="Groceries")
await note.save()
```

```python title="Response"
Note(id=1, title="Groceries", priority=0, due=None)
```

- `title` has no default, so every note needs one.
- `priority` has a default, so you may leave it out.
- `due` may have no value. That needs `| None` in the type. `= None` makes "no value" the default.

## Choose a type

| To store | Use |
|---|---|
| Text | `str` |
| A whole number | `int` |
| An exact number, such as a price | `Decimal` |
| A measurement, where tiny rounding is fine | `float` |
| Yes or no | `bool` |
| A day | `date` |
| A moment | `datetime` |
| One of a few fixed words | `Literal["draft", "final"]` |
| A long random id | `UUID` |
| Data with no fixed shape | `dict[str, Any]` |
| A link to another model | the model, such as `Notebook`. See [Relations](relations.md) |

The [reference](reference-fields.md#field-types) has a few more, such as `BigInt` for whole numbers too big for
JavaScript, and shows what each one looks like in JSON.

Lists, sets, enums, bytes and unions such as `int | str` are not field types. For a list of things, use another model
with a link back. For an enum, use `Literal`.

### Text

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    body: str = ""
```

```python title="Query"
note = Note(title="Groceries", body="Tea, milk and bread")
await note.save()
```

```python title="Response"
Note(id=1, title="Groceries", body="Tea, milk and bread")
```

Without `max_length`, text can be any length. A field that is `unique` or has an `index` needs one, because databases
limit the length of a key.

### Numbers

Use `Decimal` for money and other exact amounts. Say how many digits it holds in all, and how many come after the point:

```python title="Model"
from decimal import Decimal

from bast import Model, field


class Expense(Model):
    label: str = field(max_length=100)
    quantity: int = 1
    price: Decimal = field(max_digits=10, decimal_places=2)
```

```python title="Query"
from decimal import Decimal

expense = Expense(label="Tea", quantity=2, price=Decimal("3.50"))
await expense.save()
```

```python title="Response"
Expense(id=1, label="Tea", quantity=2, price=Decimal("3.50"))
```

Write a `Decimal` from text, as `Decimal("3.50")`. `Decimal(3.1)` already carries the rounding error of the `float`, and
`save()` refuses it: a price with more places than its field is never rounded for you. Leave the options out
and you get 18 digits, 2 of them after the point.

### Days and moments

```python title="Model"
from datetime import date, datetime

from bast import Model, field


class Reminder(Model):
    label: str = field(max_length=100)
    day: date
    sent_at: datetime | None = None
```

Rows in `Reminder`:

| id | label | day | sent_at |
|---|---|---|---|
| 1 | Call the bank | 2026-03-02 | 2026-03-01 09:00 |

```python title="Query"
reminder = await Reminder.find(1)
```

```python title="Response"
Reminder(id=1, label="Call the bank", day=date(2026, 3, 2), sent_at=datetime(2026, 3, 1, 9, 0, tzinfo=UTC))
```

A `datetime` is stored in UTC, and always comes back in UTC. Give it a time zone when you make one:
`datetime.now(UTC)`, or `datetime(2026, 3, 1, 9, tzinfo=UTC)`. One without a time zone is taken as UTC.

A `date` is only a day, with no time or time zone. Filter a `datetime` with a `datetime`, not a `date`:

```python title="Query"
from datetime import date

reminders = await Reminder.where(sent_at__gte=date(2026, 3, 1)).get()
```

```text title="Response"
InvalidInput: Invalid filter value for 'sent_at__gte'
```

### One of a few choices

```python title="Model"
from typing import Literal

from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    status: Literal["draft", "final"] = "draft"
```

```python title="Query"
note = Note(title="Groceries", status="final")
await note.save()
```

```python title="Response"
Note(id=1, title="Groceries", status="final")
```

Your type checker knows the choices, and any other word is refused, from a client or from your own code.

### Data with no fixed shape

```python title="Model"
from typing import Any

from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    extra: dict[str, Any] = field(default={})
```

```python title="Query"
note = Note(title="Groceries", extra={"shop": "corner", "bags": 2})
await note.save()
```

```python title="Response"
Note(id=1, title="Groceries", extra={"shop": "corner", "bags": 2})
```

You can store anything JSON can hold. You cannot filter or sort by the field. When you want to search something, give it a field of its own.

To change it, set a new dict: `note.extra = {**note.extra, "bags": 3}`.

## Set a default

A default can be a value, or a function that Bast calls for each new record. Give the function's name, without `()`:

```python title="Model"
from uuid import UUID, uuid4

from bast import Model, field


class Note(Model):
    title: str = field(max_length=200, default="Untitled")
    code: UUID = field(default=uuid4)
```

```python title="Query"
note = Note()
await note.save()
```

```python title="Response"
Note(id=1, title="Untitled", code=UUID("..."))
```

Each note gets its own `code`. A `dict` default is copied for each record, so two records never share one.

A default is for new records. Adding a field to a table that already has rows needs a value for those rows too: see
[Migrations](migrations.md).

## Stop duplicates

```python title="Model"
from bast import Model, field


class Tag(Model):
    name: str = field(max_length=50, unique=True)
```

Rows in `Tag`:

| id | name |
|---|---|
| 1 | family |

```python title="Query"
tag = Tag(name="family")
await tag.save()
```

```text title="Response"
InvalidInput: This Tag conflicts with existing data or is missing a required value
```

In an app with organizations, two organizations may each have a tag called "family", and one may not have two. For
several fields that must be unique together, see
[Table settings](table-settings.md#allow-a-combination-only-once).

## Make a field faster to search

`index=True` lets the database find rows by this field without reading the whole table. Use it for fields you often
filter or sort by:

```python title="Model"
from datetime import date

from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    due: date | None = field(default=None, index=True)
```

`id`, a `unique` field and the column of a relation have an index already.

## Keep clients out of a field

These two options matter when the model is served over an API. Your own code can always read and write the field.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    views: int = field(default=0, read_only=True)
    share_code: str | None = field(default=None, max_length=40, hidden=True)
```

| Option | Clients see it | Clients can set it |
|---|---|---|
| neither | yes | yes |
| `read_only=True` | yes | no |
| `hidden=True` | no | no |
| `hidden=True, read_only=False` | no | yes, for something like a PIN |

What a client can send, and what it gets back:

```python title="Query"
fields = (list(Note.input_model().model_fields), list(Note.output_model().model_fields))
```

```python title="Response"
(["title"], ["id", "title", "views", "created_at", "updated_at"])
```

Mark every password hash, key and token `hidden`. A hidden field also cannot be searched, filtered by a client or added
up.

`hidden` protects the field only on a record that Bast turns into JSON. If your action copies the value into its own
result, the client sees it.

A [page cursor](long-lists.md) holds the values the page is sorted by, so `paginate()` refuses to sort by a hidden field.
A field you only leave out of your action's result is not hidden: sort by it, and its value is in the cursor.

A result class of your own has its own way to hide a field: see
[Hide a field](../how-to/rest-and-graphql.md#hide-a-field), and [the results that still send
it](../limitations.md#hidden-fields).

## What is checked, and when

A field's rules are not checked everywhere:

| Where the value comes from | What Bast checks |
|---|---|
| A client, through the API | the type, `max_length`, digits, choices, required fields, `read_only` and `hidden` |
| [`update()`](bulk-and-locks.md#change-every-match) in your code | the type, `max_length`, digits, choices and required fields, but not `read_only` or `hidden` |
| `save()` in your code | the type, `max_length`, digits, choices and required fields, but not `read_only` or `hidden` |
| `Note(...)` and `note.title = ...` in your code | only that the field exists. The value is checked when it is saved |

A wrong value is refused before it reaches the database, so the answer is the same on every database:

```python title="Model"
from bast import Model, field


class Tag(Model):
    name: str = field(max_length=10)
```

```python title="Query"
tag = Tag(name="grandparents")
await tag.save()
```

```text title="Response"
InvalidInput: This Tag has an invalid value: name
```

A required field you leave out gives the same error:

```python title="Query"
tag = Tag()
await tag.save()
```

```text title="Response"
InvalidInput: This Tag has an invalid value: name
```

[Saving](saving.md#when-a-value-does-not-fit-its-field) shows how to correct the value and go on. The database still
checks the rest, such as `unique`.

`save()` never converts: `"5"` is refused for an `int`. When the values come from outside as text, such as from a file or
another service, let the model's `input_model()` read them. It has the same rules as the API, so it turns `"5"` into `5`:

```python title="Query"
values = Tag.input_model()(name="family").model_dump()
tag = Tag(**values)
await tag.save()
```

```python title="Response"
Tag(id=1, name="family")
```

With a name longer than 10 characters, the first line raises Pydantic's `ValidationError`, and nothing is saved.

## Common mistakes

**A type that is not supported.** Use one from [the table](#choose-a-type):

```python title="Model"
from bast import Model


class Note(Model):
    tags: list[str]
```

```text title="Error"
ConfigurationError: Note.tags: unsupported field type list[str]
```

**`unique` or `index` text without a length.** Add `max_length`:

```python title="Model"
from bast import Model, field


class Tag(Model):
    name: str = field(unique=True)
```

```text title="Error"
ConfigurationError: Tag.name: a unique or indexed str field needs a length: add max_length
```

**A name Bast uses.** `id`, `created_at`, `updated_at`, `organization_id` and the names of a model's methods, such as
`save` and `where`, are taken:

```python title="Model"
from bast import Model


class Note(Model):
    save: bool
```

```text title="Error"
ConfigurationError: Note.save: 'save' is reserved by Bast
```

**A default for a relation.** A link that may be empty needs only `| None`. It takes no `= None`:

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook | None = None
```

```text title="Error"
ConfigurationError: Note.notebook: a belongs-to relation takes no default or max_length
```

**A field or a method named after a type, on Python 3.14.** From 3.14, Python reads the types of a class after it has
read the whole class. So with `date: int | None = None` in a model, a field above it such as `due: date` no longer means the
type `date`, and the app does not start. A method named `list` or `int` does the same to a field below or above it. A type written
with `| None` still finds the type. Give the field or the method another name, or import the type under one:
`from datetime import date as Day`.

## Next

- [Table settings](table-settings.md): names, indexes and rules for the whole table.
- [Relations](relations.md): link models together.
- [Reference: fields and `Meta`](reference-fields.md): every type and option.
