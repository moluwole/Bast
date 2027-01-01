# Changing many rows, and locks

After this page you can change many records with one call, and stop two people from changing the same record at once.

## Change every match

```python title="Model"
from bast import Model, field


class Product(Model):
    name: str = field(max_length=100)
    stock: int = 0
    on_sale: bool = False
```

Rows in `Product`:

| id | name | stock | on_sale |
|---|---|---|---|
| 1 | Mug | 5 | False |
| 2 | Lamp | 0 | False |
| 3 | Chair | 12 | False |

`update()` sets the same values on every record the query matches. It returns how many it changed:

<!-- statements: 1; mysql 2; mariadb 2 -->
```python title="Query"
changed = await Product.where(stock__gt=0).update(on_sale=True)
```

```python title="Response"
2
```

Rows in `Product` now:

| id | name | stock | on_sale |
|---|---|---|---|
| 1 | Mug | 5 | True |
| 2 | Lamp | 0 | False |
| 3 | Chair | 12 | True |

- It changes the records `get()` would return, and no others. Those of another organization, and those the user may
  not see, are left alone.
- The filter can go [through a relation](queries.md#filter-by-a-relation). Only the records of the model you update
  change.
- `updated_at` moves to now on each of them.
- You do not call `save()`. A record you had already loaded shows the new values too.
- However many match, it is one **statement**: one message to the database. On MySQL and MariaDB it is two: Bast reads
  the ids first.

To change every record of your organization, start with `Product.query()`.

!!! warning "Shared models have no organization filter"
    `User`, `Organization` and your own models with `global_model = True` belong to nobody in particular. An
    `update()` on one reaches the rows of every organization, so name the ones you mean:
    `Organization.where(id=ctx.organization_id)`. See [Models that every organization
    shares](hidden-rows.md#models-that-every-organization-shares).

## Change a record only if nobody else has

Two people buy the last mug at the same moment. Both read `stock` as 1, and both write 0. You have sold it twice.

Put the value you saw in the filter. The change then happens only while it is still true:

```python title="Model"
from bast import Model, field


class Product(Model):
    name: str = field(max_length=100)
    stock: int = 0
```

Rows in `Product`:

| id | name | stock |
|---|---|---|
| 1 | Mug | 1 |

```python title="Query"
first = await Product.where(id=1, stock=1).update(stock=0)
second = await Product.where(id=1, stock=1).update(stock=0)
answers = [first, second]
```

```python title="Response"
[1, 0]
```

The first call changed one record. The second matched none, because the stock is no longer 1. When you get 0, someone
else was faster: tell the user, or read the record again and retry.

This also works for a step that must happen once, such as `Order.where(id=1, status="new").update(status="paid")`.

## Take turns with a lock

`update()` sets a value that you give it. It cannot work one out from what is stored, such as "one less than now". For
that, read the record with a **lock**, change it, and save it. Until your context ends, anyone else who locks the
record waits, and so does anyone who changes it:

```python title="Model"
from bast import Model, field


class Product(Model):
    name: str = field(max_length=100)
    stock: int = 0
```

Rows in `Product`:

| id | name | stock |
|---|---|---|
| 1 | Mug | 5 |

<!-- statements: 2; sqlite 3 -->
```python title="Query"
product = await Product.where(id=1).for_update().first_or_fail()
product.stock -= 1
await product.save()
```

```python title="Response"
Product(id=1, name="Mug", stock=4)
```

Rows in `Product` now:

| id | name | stock |
|---|---|---|
| 1 | Mug | 4 |

- Add `for_update()` to a query that ends in `get()`, `first()`, `first_or_fail()` or `paginate()`.
- The lock is released when the context ends. In an action, that is when the action ends. Keep the work between short:
  do not send an email or call another service while you hold a lock.
- Only code that locks or writes has to wait. Someone who reads the record without a lock does not wait.
- Everyone who changes the value this way must lock it. A plain `find()` and `save()` elsewhere still overwrites it.
- In an action, the action must be allowed to write: leave out `mutates = False`.

`find()` takes no lock. Use `where(id=...)`, as here. If you had loaded the record before, the locked read brings it
up to date.

## When someone else has the lock

```python title="Model"
from bast import Model, field


class Task(Model):
    name: str = field(max_length=100)
    done: bool = False
```

Rows in `Task`:

| id | name | done |
|---|---|---|
| 1 | Send invoices | False |
| 2 | Resize photos | False |

In both examples here, another request has already locked task 1.

**Wait.** This is what `for_update()` does. The setting `DATABASE_LOCK_TIMEOUT` says for how many seconds at most.
After that, an action answers `Busy`, a `503` that the client may try again. If you do not set it, PostgreSQL and SQL
Server wait for as long as it takes.

**Do not wait.** `nowait=True` raises `Busy` at once:

<!-- held: Task 1 -->
<!-- in: action -->
```python title="Query"
task = await Task.where(id=1).for_update(nowait=True).first()
```

```text title="Response"
Busy: The database is busy; try again in a moment
```

The database has refused a statement, so [the context is finished](contexts.md#a-refusal-by-the-database). To go on with
something else, ask for the lock in a savepoint.

**Take another one.** `skip_locked=True` leaves out what others have locked. Use it when several workers share a list
of tasks and each needs any free one:

<!-- held: Task 1 -->
<!-- in: action -->
```python title="Query"
task = await Task.where(done=False).order_by("id").for_update(skip_locked=True).first()
```

<!-- on: sqlite Busy: The database is busy -->
```python title="Response"
Task(id=2, name="Resize photos", done=False)
```

SQLite locks the whole database, never one row, so it has no free row to give. There, the call waits, then raises
`Busy`.

!!! note "In a script, `Busy` is another error"
    Bast turns a lock wait into `Busy` when it answers an action. In a context you open yourself with `bast.context`,
    you get the error of the database driver (the package that talks to your database), such as
    `sqlalchemy.exc.OperationalError`.

## Keep a limit

A rule about several records needs a lock on something they share. Here an organization may have two notebooks. Lock
the organization first, then count its notebooks. Two requests that both add one then take turns:

<!-- features: auth organizations -->
```python title="Model"
from bast import InvalidInput, Model, field
from bast.organizations.models import Organization


class Notebook(Model):
    name: str = field(max_length=100)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |
| 2 | Work |

<!-- as: user 1 org 1 -->
<!-- in: action -->
```python title="Query"
await Organization.where(id=ctx.organization_id).for_update(key_share=True).first_or_fail()
notebooks = await Notebook.query().order_by("id").limit(2).for_update().get()
if len(notebooks) >= 2:
    raise InvalidInput("Your organization already has two notebooks")
await Notebook(name="Garden").save()
```

```text title="Response"
InvalidInput: Your organization already has two notebooks
```

- `ctx` is what Bast gives your action's `handle`. Take the organization from it, never from what the client sent.
- The action's `policy` must ask for a signed-in user, such as `policy = "authenticated"`. With `policy = "public"`
  there is no organization, and this answers `Organization not found`.
- Lock the notebooks too, and count the list. On MySQL and MariaDB, a plain `count()` after waiting for a lock can
  miss a notebook that was just added.
- `key_share=True` is a lighter lock. On PostgreSQL and SQL Server, others can still add records that point at the
  organization. On the other databases it is the same as the full lock.

**Always lock in the same order.** If one action locks A then B, and another locks B then A, each can wait for the
other forever. This is a **deadlock**, and the database ends it by failing one of them, which the client sees as a
`500`. Lock the parent before its children, and several records of one table with `order_by("id")`. A locked query cannot
[sort by something related](queries.md#sort-by-something-related), which would lock the related records too.

On MySQL and MariaDB the action above can also deadlock when two organizations add their first notebook at the same
moment. Nothing is written for the one that fails, so the client can send it again.

## What is refused

```python title="Model"
from bast import Model, field


class Product(Model):
    name: str = field(max_length=100)
    stock: int = 0
```

Rows in `Product`:

| id | name | stock |
|---|---|---|
| 1 | Mug | 5 |

**A calculation in `update()`.** Use a lock, as [above](#take-turns-with-a-lock):

```python title="Query"
changed = await Product.where(id=1).update(stock=Product.stock - 1)
```

```text title="Response"
InvalidInput: Invalid value for 'stock'
```

**An order or a limit in `update()`.** It changes every match, so filter instead:

```python title="Query"
changed = await Product.query().order_by("name").limit(10).update(stock=0)
```

```text title="Response"
ConfigurationError: update() takes no order_by: it writes every matching row
```

**A count of locked records.** A count gives you no records to hold. Lock them with `get()` and use `len()`:

```python title="Query"
count = await Product.where(stock=0).for_update().count()
```

```text title="Response"
ConfigurationError: count() of a locked query is refused: drop for_update(), which locks rows only for get(), first(), first_or_fail() and paginate()
```

`aggregate()`, `page()` and `update()` refuse a locked query in the same way.

`update()` also refuses:

| What | Error | Do this |
|---|---|---|
| No values, or a field the model does not have | `InvalidInput` | Check the spelling |
| `id`, `created_at`, `updated_at`, `organization_id` | `InvalidInput` | Bast sets these |
| `is_deleted` | `InvalidInput` | Use [`soft_delete()` and `restore()`](hidden-rows.md#deleted-records) |
| A value the field does not hold | `InvalidInput` | Give the right type. The rules are those of [`save()`](fields.md#what-is-checked-and-when) |
| A model with a [change log](../how-to/change-log.md) or [live updates](../features/realtime.md), or a searched field of a [searchable](../features/search.md) one | `ConfigurationError` | Load and save each record, so that each change is noticed |

And both `update()` and `for_update()` refuse a model such as `Membership`, which every organization shares but whose
rows each belong to one, unless you filter on the organization:
`Membership.where(organization_id=ctx.organization_id)`.

When `update()` sets a link to [a record of an organization](../models.md#linking-to-an-organizations-records) on such a
model, every row it finds must be of that organization. If your filter finds rows of several, it is `InvalidInput`: make one
call for each. If it finds none, the link is not checked, and the count is 0.

!!! warning "Do not pass a request to `update()`"
    `update()` sets `read_only` and `hidden` fields too, as `save()` does. Name each value in your code.

## On each database

| | A lock covers | `nowait` and `skip_locked` |
|---|---|---|
| PostgreSQL, SQL Server | the rows you read | Yes |
| MySQL, MariaDB | the rows the database looks at to find yours, and the gaps between them | Yes |
| SQLite | the whole database: every other write waits | `nowait` works; `skip_locked` waits, then gives every row |

- **On MySQL and MariaDB, lock by `id` or by a field with an index.** Without one, the database looks at the whole
  table and locks it all, so other organizations wait too.
- **On MySQL and MariaDB, lock everything you base a decision on.** A plain read can show the rows as they were when
  your context first read something, even after you waited for a lock. A locked read shows them as they are.
- **A lock covers the records you read, not those you filter by.** After
  `Note.where(notebook=Notebook.where(name="Home")).for_update()`, another request can still rename the notebook, except
  on SQLite. If that matters, lock the notebook first.
- **SQLite is one lock for everything.** Your code is still right there, only slower. Use another database for an app
  with many users.

## What each call costs

| Call | Statements |
|---|---:|
| `update(...)` | 1, or 2 on MySQL and MariaDB. In an app with organizations, one more for each relation you set, and one to read the rows' organizations when the model is shared but its rows each belong to one |
| A query with `for_update()` | 1, or 2 on SQLite, which first takes its lock |

## Next

- [Contexts, transactions and errors](contexts.md): when a lock ends, and what an error undoes.
- [What a query leaves out](hidden-rows.md): which records `update()` and `for_update()` can reach.
- [`Query.update()`](reference-queries.md#queryupdate) and
  [`Query.for_update()`](reference-queries.md#queryfor_update) in the reference.
