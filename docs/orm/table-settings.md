# Table settings

After this page you can name a model's table, make searches on it faster, and set rules that the database itself keeps.

Settings that belong to the whole table, not to one field, go in a class called `Meta` inside the model. Every setting
is optional.

## Name the table

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)


class Person(Model):
    name: str = field(max_length=100)

    class Meta:
        plural = "people"
```

Bast names a table after its class: lower case, words split with `_`, and plural. `Note` is `notes` and `OrderItem` is
`order_items`. When the plural is wrong, as in "persons", set `plural`. It names the table, the URLs of the model's API
and its policies.

To change only the table's name, for example to use a table that already exists, set `table`:

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        table = "old_notes"
```

## Make a query faster with an index

An **index** lets the database find rows without reading the whole table. Add one for fields you filter or sort by
often. For one field, use [`index=True`](fields.md#make-a-field-faster-to-search) on the field. For several fields used
together, use `Meta.indexes`:

```python title="Model"
from datetime import date

from bast import Index, Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
    due: date | None = None

    class Meta:
        indexes = [Index("pinned", "due")]
```

This helps `Note.where(pinned=True).order_by("due")`. Put first the field you compare with "equals". Each index makes
saving a little slower, so add one when a query needs it.

## Allow a combination only once

`Index(..., unique=True)` refuses a second row with the same values in all of its fields. Here two notebooks may both
have a note called "Groceries", but one notebook may not have two:

```python title="Model"
from bast import Index, Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)

    class Meta:
        indexes = [Index("notebook_id", "title", unique=True)]
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |
| 2 | Work |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Groceries |

```python title="Query"
note = Note(notebook_id=2, title="Groceries")
await note.save()
```

```python title="Response"
Note(id=2, notebook_id=2, title="Groceries")
```

```python title="Query"
note = Note(notebook_id=1, title="Groceries")
await note.save()
```

```text title="Response"
InvalidInput: This Note conflicts with existing data or is missing a required value
```

Two rows with no value in one of the fields do not count as the same, so both are accepted.

For a name that must be unique in upper and lower case alike, or only among some rows, see
[`Meta.indexes`](reference-fields.md#metaindexes).

## Keep a rule in the database

A **check** is a rule that every row must meet, whoever writes it. Write it in SQL and give it a name:

```python title="Model"
from bast import Check, Model, field


class Note(Model):
    title: str = field(max_length=200)
    priority: int = 0

    class Meta:
        checks = [Check("priority >= 0 AND priority <= 3", name="priority_range")]
```

```python title="Query"
note = Note(title="Groceries", priority=2)
await note.save()
```

```python title="Response"
Note(id=1, title="Groceries", priority=2)
```

```python title="Query"
note = Note(title="Groceries", priority=9)
await note.save()
```

```text title="Response"
InvalidInput: This Note conflicts with existing data or is missing a required value
```

The error does not say which rule was broken. To tell the user, test the value in your action first, and keep the check
as the last line of defence.

## Serve the model over the API

A model is private until you list the operations to serve in `expose`. Each one needs a policy, which says who may use
it. See [Exposing a model over the API](../models.md#exposing-a-model-over-the-api).

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        expose = ["list", "get", "create"]
        pagination = "offset"
```

`pagination` chooses how the served list is split into pages. See
[Long lists](long-lists.md#choose-how-the-api-pages-a-list).

## After you change a setting

An index, a check or a table name is part of the database, so make a migration:

```sh
panther migration:create -m "index notes by due date"
panther migration:run
```

Read the file before you run it. Changing `table` on a model that already has data makes a new empty table, and does not
move the rows. Rename the table by hand in the migration instead.

## Common mistakes

**A setting that does not exist.** The app stops, and the message lists the ones that do:

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        tabel = "old_notes"
```

```text title="Error"
ConfigurationError: Note.Meta: unknown option(s) tabel; allowed: cached, checks, excluded_by, expose, external, global_model, indexes, pagination, plural, public_id, requires, search, subscriptions, table, tools, triggers
```

**An index on a relation's name.** Use its column: `Index("notebook_id", "title")`, not `Index("notebook", "title")`.

## Next

- [Reference: fields and `Meta`](reference-fields.md): every setting, with an example.
- [Indexes, checks and triggers](../features/database.md#indexes-checks-and-triggers): what each database can do.
- [Saving and deleting](saving.md): what a refused save looks like in your code.
