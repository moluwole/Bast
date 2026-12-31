# Contexts, transactions and errors

After this page you know when your changes are stored, what an error undoes, and after which errors you can carry on.

A **context** is what every query runs in. [Contexts](first-models.md#contexts) shows how to get one: Bast opens it
for an action, and you open it with `bast.context` in a script. This page is about what happens inside.

## Kept together, undone together

One context is one **transaction**: a group of changes that the database stores completely or not at all.

```python title="Model"
from bast import Model, field


class Account(Model):
    owner: str = field(max_length=100)
    balance: int = 0
```

Rows in `Account`:

| id | owner | balance |
|---|---|---|
| 1 | Ada | 100 |
| 2 | Bob | 20 |

Move 30 from Ada to Bob. Both records change, or neither does:

```python title="Query"
ada = await Account.where(id=1).for_update().first_or_fail()
bob = await Account.where(id=2).for_update().first_or_fail()
ada.balance -= 30
await ada.save()
bob.balance += 30
await bob.save()
```

```python title="Response"
Account(id=2, owner="Bob", balance=50)
```

Rows in `Account` now:

| id | owner | balance |
|---|---|---|
| 1 | Ada | 70 |
| 2 | Bob | 50 |

Now Bob's account does not exist. The error ends the context, which also undoes what was saved before it:

```python title="Query"
ada = await Account.where(id=1).for_update().first_or_fail()
ada.balance -= 30
await ada.save()
bob = await Account.where(id=99).for_update().first_or_fail()
```

```text title="Response"
NotFound: Account not found
```

Rows in `Account` now:

| id | owner | balance |
|---|---|---|
| 1 | Ada | 100 |
| 2 | Bob | 20 |

To undo your own work, raise an error. There is no `rollback()` to call, and no `commit()`. `for_update()` stops
others from changing the accounts meanwhile: see [locks](bulk-and-locks.md#take-turns-with-a-lock).

## When a change is written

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

- **A new record** is written when you call `save()`.
- **A change to a loaded record** is written when you call `save()`, or before your next query, or when the context
  ends, whichever comes first.

So a query always sees the changes you made before it, even those you have not saved:

<!-- statements: 3 -->
```python title="Query"
note = await Note.find_or_fail(1)
note.pinned = True
pinned = await Note.where(pinned=True).count()
```

```python title="Response"
1
```

Those are three **statements** (messages to the database): read the note, write the change, count.

"Written" is not yet "stored for others". Nobody else sees your changes until the context ends without an error.

## A wrong value

When a value does not fit its field, `save()` refuses it before anything is written. The error is `InvalidInput`, and
**the context still works**. You can correct the value and save again:

```python title="Model"
from bast import InvalidInput, Model, field


class Note(Model):
    title: str = field(max_length=20)
    pinned: bool = False
```

Rows in `Note`:

| id | title | pinned |
|---|---|---|
| 1 | Groceries | False |

```python title="Query"
note = Note(title="Everything we need for the weekend")
try:
    await note.save()
except InvalidInput:
    note.title = "Weekend"
await note.save()
```

```python title="Response"
Note(id=2, title="Weekend", pinned=False)
```

For a record you **loaded**, a refused `save()` also puts back what is stored, in all its fields. Set every change
again, not only the wrong one. Here `pinned` was fine, and is lost all the same:

```python title="Query"
note = await Note.find_or_fail(1)
note.pinned = True
note.title = "Everything we need for the weekend"
try:
    await note.save()
except InvalidInput:
    note.title = "Weekend"
await note.save()
```

```python title="Response"
Note(id=1, title="Weekend", pinned=False)
```

The error's `details` names each wrong field and what is wrong with it. In an action, do not catch it: the client gets
a `422` answer with those details. [What `save()` checks](../models.md#what-save-checks) lists the rules for each
type.

!!! warning "One exception: a model with a change log"
    A model with a [change log](../how-to/change-log.md) writes a second row, the log entry, just after your change.
    If that entry is refused, neither is kept, and the context is finished, as in the next section. See [When an entry
    is refused](../how-to/change-log.md#when-an-entry-is-refused).

## A refusal by the database

Some rules only the database can check, such as a name that must be unique. Its refusal is `InvalidInput` too, but now
**the context is finished**. Everything in it is undone:

```python title="Model"
from bast import InvalidInput, Model, field


class Notebook(Model):
    name: str = field(max_length=100, unique=True)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

```python title="Query"
await Notebook(name="Work").save()
await Notebook(name="Home").save()
```

```text title="Response"
InvalidInput: This Notebook conflicts with existing data or is missing a required value
```

Rows in `Notebook` now:

| id | name |
|---|---|
| 1 | Home |

If you catch the error and carry on, the next query fails, or the end of the context does:

```python title="Query"
try:
    await Notebook(name="Home").save()
except InvalidInput:
    pass
count = await Notebook.query().count()
```

```text title="Response"
TransactionRolledBack: An earlier statement failed, so its transaction was rolled back. Let the first error leave the context, or open a new one
```

So let the error end the context. In an action, do not catch it. In a script, put the `try` [around the whole
context](first-models.md#catch-an-error), and open a new one to go on.

This is the same for everything the database refuses, on every database: `save()`, `delete()`,
[`update()`](bulk-and-locks.md#change-every-match), and [a lock that is not free](bulk-and-locks.md#when-someone-else-has-the-lock).

### Try something, and go on if it is refused

Put the change in a **savepoint**. If the database refuses it, only that block is undone:

```python title="Query"
await Notebook(name="Work").save()
try:
    async with ctx.session.begin_nested():
        await Notebook(name="Home").save()
except InvalidInput:
    pass
count = await Notebook.query().count()
```

```python title="Response"
2
```

Rows in `Notebook` now:

| id | name |
|---|---|
| 1 | Home |
| 2 | Work |

The `try` goes around the block, not inside it: a block that catches the refusal itself raises `TransactionRolledBack` as it
ends. What the block added, changed or deleted in the context after the refusal is discarded too, saved or not, so read a
record changed or deleted in such a block again before you use it. After a deadlock, MySQL, MariaDB and SQL Server
undo the whole context even so.

To tell the two refusals apart in code, look at `error.database`. It is `None` when `save()` refused the value, and
set when the database did.

## Look before you save

To do something else when a name is taken, look for it first, in place of catching the error:

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100, unique=True)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

```python title="Query"
notebook = await Notebook.where(name="Home").first()
if notebook is None:
    notebook = Notebook(name="Home")
    await notebook.save()
```

```python title="Response"
Notebook(id=1, name="Home")
```

Keep `unique=True` as well. Two requests can both look, find nothing and save. The database then refuses the second,
and its client can try again.

## Keep some work when the rest fails

Sometimes a record must stay even if the work fails, such as a note that somebody tried. Save it in a context of its
own. It is stored when that inner context ends, whatever happens later:

```python title="Model"
import bast
from bast import InvalidInput, Model, field


class Attempt(Model):
    filename: str = field(max_length=200)


class Price(Model):
    name: str = field(max_length=100)
    amount: int
```

```python title="Query"
async with bast.context(actor=ctx.actor, org=ctx.organization_id, label="note the attempt"):
    await Attempt(filename="prices.csv").save()
await Price(name="Mug", amount=5).save()
raise InvalidInput("Line 2 has no price")
```

```text title="Response"
InvalidInput: Line 2 has no price
```

Rows in `Attempt` now:

| id | filename |
|---|---|
| 1 | prices.csv |

Rows in `Price` now:

| id | name | amount |
|---|---|---|

- `ctx` is the context you are in: the one Bast gives your action's `handle`, or `async with bast.context(...) as
  ctx`.
- The inner context does not see changes that the outer one has not stored yet.
- It uses a second connection to the database while it is open, so do not do this in a loop.
- Do it **before** you change anything in the outer context. If both change the same record, the inner one waits for the
  outer one, which waits for the inner one. It ends when the lock wait does, and on PostgreSQL and SQL Server that is
  never unless you set `DATABASE_LOCK_TIMEOUT`. On SQLite this happens with any two changes, and ends in `database is
  locked`.

To undo only a part of one context, use [a savepoint](#try-something-and-go-on-if-it-is-refused).

## Do something after the work is stored

Do not send an email in the middle of an action: if the action then fails, the email has already gone. Raise an
**event** with `ctx.emit`. Bast calls its handlers after the context has ended without an error:

```python title="Model"
import bast
from bast import Model, field


class Order(Model):
    status: str = field(max_length=20)


class Receipt(Model):
    order_id: int


@bast.on("order.paid")
async def write_receipt(payload: dict[str, int]) -> None:
    async with bast.context(actor=bast.system("receipts"), org=None):
        await Receipt(order_id=payload["order_id"]).save()
```

Rows in `Order`:

| id | status |
|---|---|
| 1 | new |

```python title="Query"
order = await Order.find_or_fail(1)
order.status = "paid"
await order.save()
ctx.emit("order.paid", {"order_id": order.id})
```

```python title="Response"
None
```

Rows in `Receipt` now:

| id | order_id |
|---|---|
| 1 | 1 |

If the context fails after `emit`, the handler never runs:

```python title="Query"
ctx.emit("order.paid", {"order_id": 1})
order = await Order.find_or_fail(99)
```

```text title="Response"
NotFound: Order not found
```

Rows in `Receipt` now:

| id | order_id |
|---|---|

A handler runs outside your context, so it opens its own. An error in it is logged and does not undo the order. For
work that must not be lost, such as an email, use a [background job](../how-to/background-job.md).
[Events](../features/events.md) has the rest.

## Every error, and what to do

| Error | What happened | The context | A client gets |
|---|---|---|---|
| `InvalidInput`, `error.database` is `None` | A value was refused before it was written | still works, but see [the exception](#a-wrong-value) | `422` |
| `InvalidInput`, `error.database` is set | The database refused a change: a duplicate, a missing record | [is finished](#a-refusal-by-the-database) | `422` |
| `NotFound` | No such record, or the user may not see it | still works | `404` |
| `PolicyDenied` | The record belongs to another organization, or the context has none | still works | `403` |
| `OrganizationRequired`, a kind of `PolicyDenied` | A signed-in user's call needs [an organization and names none](../features/organizations.md#a-call-that-names-no-organization) | still works | `403` |
| `Busy` | Somebody else held a lock for too long | is finished | `503`, try again |
| `ConfigurationError` | Your code asked for something Bast refuses, such as a change in an action with `mutates = False` | fix the code | `500` |
| `MissingContextError` | There is no context | open one | `500` |
| `TransactionRolledBack` | The code went on, or ended normally, after the database had refused something | is finished | `500` |

- In a context you open yourself, a lock wait raises the error of the database driver, not `Busy`. So does a lost
  connection.
- A change you made without `save()` is checked when it is written. So its error can come from the next query, or from
  the end of the context.
- The message of a refusal never contains data from the database. [Errors](../reference/errors.md#a-database-refusal)
  says what your code can read from it.

## Next

- [What a query leaves out](hidden-rows.md): how the context decides which records you see.
- [Changing many rows, and locks](bulk-and-locks.md): when two contexts change the same record.
- [Transactions and events](../architecture/transactions-and-events.md): how Bast does this inside.
