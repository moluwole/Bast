# Saving and deleting

After this page you can create records, change them and delete them, and you know what happens when a save is refused.

The examples show only the call. Write it in an action, or inside `bast.context` in a script
([Contexts](first-models.md#contexts)).

## Create a record

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
```

Create the object with its field values, then save it:

<!-- statements: 1 -->
```python title="Query"
note = Note(title="Groceries")
await note.save()
```

```python title="Response"
Note(id=1, title="Groceries", pinned=False)
```

Rows in `Note` now:

| id | title | pinned |
|---|---|---|
| 1 | Groceries | False |

- Name every field you set: `Note(title="Groceries")`. A field you leave out takes its default.
- Nothing is stored until `save()`. After it, `id`, `created_at` and `updated_at` are set.
- `save()` returns nothing. Keep the object in a variable, as here.

There is no single call that creates many records. Create and save each one:

```python title="Query"
for title in ["Groceries", "Holiday ideas"]:
    await Note(title=title).save()
notes = await Note.query().count()
```

```python title="Response"
2
```

## Change a record

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
```

Rows in `Note`:

| id | title | pinned |
|---|---|---|
| 1 | Groceries | False |
| 2 | Holiday ideas | False |

Load it, set the fields, and save:

<!-- statements: 2 -->
```python title="Query"
note = await Note.find_or_fail(1)
note.pinned = True
await note.save()
```

```python title="Response"
Note(id=1, title="Groceries", pinned=True)
```

Rows in `Note` now:

| id | title | pinned |
|---|---|---|
| 1 | Groceries | True |
| 2 | Holiday ideas | False |

That is one statement to read the note and one to write it. Only the fields you changed are written, and `updated_at`
moves to now. Saving a record you did not change writes nothing.

!!! warning "A change to a loaded record is stored even without `save()`"
    When you set a field on a record you loaded, Bast writes the change when the context ends, whether or not you call
    `save()`. Do not set a field on a loaded record to a value you do not want to keep. Use a variable instead.

To change many records to the same values, use
[`update()`](../models.md#updating-many-rows-at-once-update). However many records match, it
is one `UPDATE` statement. On MySQL and MariaDB, Bast first reads the ids of those records, so there it is two statements:

<!-- statements: 1; mysql 2; mariadb 2 -->
```python title="Query"
changed = await Note.where(pinned=False).update(pinned=True)
```

```python title="Response"
2
```

## Delete a record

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

```python title="Query"
note = await Note.find_or_fail(1)
await note.delete()
```

```python title="Response"
None
```

Rows in `Note` now:

| id | title |
|---|---|
| 2 | Holiday ideas |

The row is gone, but the object in your code still has its values, so you can still show `note.title`.

There is no call that deletes every match of a query. Load the records and delete each one:

```python title="Query"
for note in await Note.where(title__contains="o").get():
    await note.delete()
left = await Note.query().count()
```

```python title="Response"
0
```

To hide a record instead, so that you can bring it back, use [soft delete](../how-to/soft-delete-and-stamps.md). What
happens to records that point at a deleted one is in [Relations](relations.md#delete-a-record-others-point-at).

## All or nothing

Everything you write in one context is kept or undone together. If your code raises, nothing written in that context is
stored:

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
```

```python title="Query"
await Note(title="Groceries").save()
note = await Note.find_or_fail(99)
```

```text title="Response"
NotFound: Note not found
```

Rows in `Note` now:

| id | title |
|---|---|

"Groceries" was saved, but the error undid it. An action is one context, so an action that fails leaves nothing half
done. See [Transactions and events](../architecture/transactions-and-events.md).

## When a value does not fit its field

`save()` checks each value against its field before anything is sent to the database, so a wrong value gives the same
error on every database:

```python title="Model"
from decimal import Decimal

from bast import Model, field


class Expense(Model):
    label: str = field(max_length=10)
    price: Decimal = field(max_digits=10, decimal_places=2)
```

<!-- statements: 0 -->
```python title="Query"
from decimal import Decimal

expense = Expense(label="Tea, milk and bread", price=Decimal("3.505"))
await expense.save()
```

```text title="Response"
InvalidInput: This Expense has invalid values: label, price
```

The message names every wrong field, and never the values. In an action, let the error pass: the client gets a `422`
answer that says what is wrong with each field.

Nothing is converted or rounded. `"3.50"` is not a `Decimal`, and `Decimal("3.505")` has too many places. Round an amount
you worked out yourself before you save it.

You can go on using the context after this error. Correct the value and save again:

```python title="Query"
from decimal import Decimal

from bast import InvalidInput

expense = Expense(label="Tea, milk and bread", price=Decimal("3.50"))
try:
    await expense.save()
except InvalidInput:
    expense.label = "Shopping"
await expense.save()
```

```python title="Response"
Expense(id=1, label="Shopping", price=Decimal("3.50"))
```

- **A record you loaded goes back to its stored values** when its save is refused. Set all your changes again, not only the
  wrong one.
- **Only the fields you changed are checked** on a record you loaded.
- **A change you did not save is checked too**, when Bast writes it: at the next query, or as the context ends.

[What `save()` checks](../models.md#what-save-checks) lists what each type holds and refuses.

## When the database refuses

Some rules only the database can check, such as `unique` and the checks in [`Meta.checks`](reference-fields.md#metachecks).

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100, unique=True)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

A save that breaks such a rule raises `InvalidInput` too. Here the name is already taken:

```python title="Query"
notebook = Notebook(name="Home")
await notebook.save()
```

```text title="Response"
InvalidInput: This Notebook conflicts with existing data or is missing a required value
```

In an action, let it pass: the client gets a `422` answer. The message never contains the data in the database.

!!! warning "After the database refuses, the context cannot be used again"
    Every query and save after it in the same context fails too. In an action, let the error end the action. In a script,
    put the `try` [around the whole context](first-models.md#catch-an-error).

If two people may create the same thing at once, do not rely on looking first. Both can look, find nothing and save.
Mark the field `unique=True`, and the database refuses the second one.

## Common mistakes

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
```

Rows in `Note`:

| id | title |
|---|---|
| 1 | Groceries |

**A field that does not exist.** Check the spelling against the model:

```python title="Query"
note = Note(titel="Groceries")
```

```text title="Response"
TypeError: Note has no field(s) titel
```

**Deleting a record that was never saved.** There is no row to delete:

```python title="Query"
note = Note(title="Holiday ideas")
await note.delete()
```

```text title="Response"
InvalidInput: This Note has not been saved, so it cannot be deleted
```

**Calling `delete()` on a query.** Load the records first, as in [Delete a record](#delete-a-record):

```python title="Query"
await Note.where(title="Groceries").delete()
```

```text title="Response"
AttributeError: 'Query' object has no attribute 'delete'
```

**Forgetting `await`.** `note.save()` without `await` does nothing, and Python warns that the coroutine
`was never awaited`.

## What each call costs

| Call | Statements |
|---|---:|
| `Note(...)`, setting a field | 0 |
| `save()` of a new or changed record | 1 |
| `save()` with nothing changed | 0 |
| `update(...)` on a query | 1, or 2 on MySQL and MariaDB, for any number of records |
| `delete()` | 1, plus the checks and changes for [records that point at it](relations.md#delete-a-record-others-point-at) |

## Next

- [Making queries](queries.md): find the records to change.
- [Fields](fields.md): types, defaults and options.
- [Updating many rows at once](../models.md#updating-many-rows-at-once-update): what `update()` checks and refuses.
