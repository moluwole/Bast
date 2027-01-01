# What a query leaves out

After this page you can say why a query did not return a row that is in the table, and read that row when you should.

Bast leaves rows out so that you cannot show them to the wrong person by mistake. When a record seems to be missing,
look here first:

| Why it is left out | Who it applies to | To read it |
|---|---|---|
| It belongs to [another organization](#another-organizations-records) | everyone, the system too | open a context for that organization |
| A [scope](#records-a-user-may-not-see) hides it from this user | users, not the system | nothing: they may not see it |
| It is [soft-deleted](#deleted-records) | everyone, the system too | `with_deleted()` |

Each of these also applies to `count()`, `update()`, `for_update()`, `related()`, `with_related()` and to your API. `find()` returns
`None` for such a record and `find_or_fail()` raises `NotFound`, the same as for a record that never existed.

## Another organization's records

When the [`organizations`](../features/organizations.md) feature is on, every record belongs to one organization, and
Bast adds an `organization_id` column for it. A query sees only the organization of its context.

<!-- features: auth organizations -->
```python title="Model"
from bast import Model, field


class Project(Model):
    name: str = field(max_length=100)
```

Rows in `Project`:

| id | name | organization_id |
|---|---|---|
| 1 | Website | 1 |
| 2 | Shop | 1 |
| 3 | Secret plan | 2 |

In a context for organization 1:

<!-- as: user 1 org 1 -->
```python title="Query"
projects = await Project.query().order_by("id").get()
```

```python title="Response"
[
    Project(id=1, name="Website"),
    Project(id=2, name="Shop"),
]
```

The same query, in a context for organization 2:

<!-- as: user 2 org 2 -->
```python title="Query"
projects = await Project.query().order_by("id").get()
```

```python title="Response"
[
    Project(id=3, name="Secret plan"),
]
```

You wrote no filter. Bast adds it, and you cannot remove it by mistake, not even with an id you know:

<!-- as: user 1 org 1 -->
```python title="Query"
project = await Project.find(3)
```

```python title="Response"
None
```

A new record goes into the organization of the context:

<!-- as: user 2 org 2 -->
```python title="Query"
project = Project(name="Launch")
await project.save()
organization = project.organization_id
```

```python title="Response"
2
```

**In a script with no organization, there is nothing to see.** This is the usual reason why a script finds no rows. It
opened its context with `org=None`:

<!-- as: system org none -->
```python title="Query"
count = await Project.query().count()
```

```python title="Response"
0
```

To save in such a context is refused:

<!-- as: system org none -->
```python title="Query"
await Project(name="Launch").save()
```

```text title="Response"
PolicyDenied: A Project belongs to an organization, and this context has none
```

In a script that works on every organization, open one context for each.

A signed-in user who calls an action gets an error, not an empty list. If the call reaches a `Project` and names no
organization, the answer is `403 organization_required`. See [A call that names no
organization](../features/organizations.md#a-call-that-names-no-organization).

An action with `policy = "public"` has no organization, not even for a user who is signed in. It finds no projects, as
in the script above.

### Models that every organization shares

Some data is the same for everyone, such as a list of countries. Say so with `global_model = True`. The model then has
no `organization_id`, and every organization sees all its rows:

<!-- features: auth organizations -->
```python title="Model"
from bast import Model, field


class Country(Model):
    name: str = field(max_length=100)

    class Meta:
        global_model = True
```

Rows in `Country`:

| id | name |
|---|---|
| 1 | Ghana |
| 2 | Peru |

<!-- as: user 2 org 2 -->
```python title="Query"
count = await Country.query().count()
```

```python title="Response"
2
```

!!! warning "Bast's own models are shared"
    `User`, `Organization`, `Membership` and `Invitation` are global models, so Bast does not filter your queries on them. Add the
    filter yourself: `Membership.where(organization_id=ctx.organization_id)`. Take the organization from the context,
    never from what the client sent. The same holds for a global model of yours with an `organization_id`. Only its
    generated `list` and its [search](../features/search.md#scoping) keep to the caller's organization for you.

    In a [filter by a relation](queries.md#filter-by-a-relation), what Bast does depends on the model with the link to
    `Membership`:

    - It belongs to an organization: Bast keeps to the memberships of the context's organization for you.
    - It is shared too, such as `User`: the inner query must filter on the organization, or you get a
      `ConfigurationError`.
    - It is `Organization` itself: each organization matches by its own memberships, whichever organization the context
      has. Filter on the organization if you mean one.

    Raw SQL is not filtered either. See [what you can still get
    wrong](../architecture/tenant-isolation.md#what-you-can-still-get-wrong).

## Records a user may not see

Inside one organization, some records are for some people only. A **scope** is a function that narrows every query on
a model for the user who asks:

<!-- features: auth -->
```python title="Model"
from bast import Actor, Model, Query, field, scope


class Diary(Model):
    author_id: int
    title: str = field(max_length=200)


@scope(Diary)
def own_entries(actor: Actor, query: Query[Diary]) -> Query[Diary]:
    """People see only what they wrote. API keys and visitors see nothing."""
    if actor.type != "user" or actor.id is None:
        return query.where(id__in=[])
    return query.where(author_id=int(actor.id))
```

Rows in `Diary`:

| id | author_id | title |
|---|---|---|
| 1 | 1 | Ada's Monday |
| 2 | 2 | Bob's Monday |
| 3 | 1 | Ada's Tuesday |

When user 1 asks:

<!-- as: user 1 -->
```python title="Query"
entries = await Diary.query().order_by("id").get()
```

```python title="Response"
[
    Diary(id=1, author_id=1, title="Ada's Monday"),
    Diary(id=3, author_id=1, title="Ada's Tuesday"),
]
```

User 2 cannot reach one of them by its id:

<!-- as: user 2 -->
```python title="Query"
entry = await Diary.find_or_fail(1)
```

```text title="Response"
NotFound: Diary not found
```

The system, such as a script or a job of your own, sees them all:

<!-- as: system -->
```python title="Query"
count = await Diary.query().count()
```

```python title="Response"
3
```

- Put scopes in `policies/`, so that the app finds them when it starts.
- A scope can only take rows away. Two scopes on one model both apply.
- A scope also applies inside a [filter by a relation](queries.md#filter-by-a-relation). A record it hides matches
  nothing there, so nobody learns about it from what the outer query finds.
- A scope cannot filter by a relation itself. That raises `ConfigurationError`. Filter on the model's own fields.
- Check `actor.type` first. An API key can have the same number as a user, and a visitor has no id at all.

[Scopes](../policies.md#scopes) shows one in a full app.

## Deleted records

A model that inherits `SoftDelete` can hide a record in place of removing it. It gets an `is_deleted` column:

```python title="Model"
from bast import SoftDelete, field


class Note(SoftDelete):
    title: str = field(max_length=200)
```

Rows in `Note`:

| id | title | is_deleted |
|---|---|---|
| 1 | Groceries | False |
| 2 | Old plan | True |

A query leaves deleted records out:

```python title="Query"
notes = await Note.query().get()
```

```python title="Response"
[
    Note(id=1, title="Groceries"),
]
```

Ask for them with `with_deleted()`, or for only those with `only_deleted()`:

```python title="Query"
notes = await Note.only_deleted().get()
```

```python title="Response"
[
    Note(id=2, title="Old plan"),
]
```

`soft_delete()` hides a record, and `restore()` brings it back. A plain `find()` cannot see a deleted record, so find
it with `with_deleted()` first:

```python title="Query"
note = await Note.with_deleted().where(id=2).first_or_fail()
await note.restore()
```

```python title="Response"
None
```

Rows in `Note` now:

| id | title | is_deleted |
|---|---|---|
| 1 | Groceries | False |
| 2 | Old plan | False |

!!! warning "`delete()` still removes the row"
    On a `SoftDelete` model too, `delete()` removes the row for good, unless you set `DELETE_MODE=soft`. Call
    `soft_delete()` to say what you mean.

A deleted record keeps its values, so a `unique` name stays taken. [Soft delete and
stamps](../how-to/soft-delete-and-stamps.md) shows how to free it, and what happens to records that point at a deleted
one.

## An id that says nothing

The two parts that follow are not about missing rows. They are about what a client sees of a row.

A record's `id` counts up: 1, 2, 3. A client who sees order 42 can guess that there is an order 41, and how many you
have sold. Give the model a **public id**, and clients see that in place of `id`:

```python title="Model"
from uuid import UUID, uuid4

from bast import Model, field


class Order(Model):
    code: UUID = field(unique=True, default=uuid4, read_only=True)
    total: int

    class Meta:
        public_id = "code"
```

Rows in `Order`:

| id | code | total |
|---|---|---|
| 1 | 0b7e1a9c-3f52-4d1e-9a41-5b6c7d8e9f00 | 25 |

In your code, `order.id` is still 1, and `find(1)` still works. To find a record by what a client sent, use
`find_by_public_id_or_fail`:

```python title="Query"
order = await Order.find_by_public_id_or_fail("0b7e1a9c-3f52-4d1e-9a41-5b6c7d8e9f00")
```

```python title="Response"
Order(id=1, code=UUID("0b7e1a9c-3f52-4d1e-9a41-5b6c7d8e9f00"), total=25)
```

An `id` that a client guesses finds nothing:

```python title="Query"
order = await Order.find_by_public_id("1")
```

```python title="Response"
None
```

- The field must be a `UUID` or a `str`, and be `unique=True` and `read_only=True`. It cannot be empty or hidden.
- To give every model one, set `public_ids = "uid"` in `config/app.py`. Bast then adds a `uid` field to each.
- It needs an `APP_KEY` and the `cryptography` package. Without them the app does not start.
- **A public id is not a lock.** It is hard to guess, but whoever has it can use it. A [policy](../policies.md)
  decides who may see the record.
- If you use a word, such as `summer-sale`, make a part of it random. It is unique among all organizations, so a
  refused one would tell one customer what another has.
- A model with a public id may only point at models that also have one. The app says so when it starts.

[Public ids](reference-queries.md#public-ids) lists the calls. A table that already has rows needs a value for each:
see [the upgrade guide](../project/upgrading.md#public-ids-for-an-existing-table).

## Hidden fields

`hidden=True` keeps a field out of every answer to a client. Your code still reads it. `output_model()` is the class
Bast builds an answer with:

```python title="Model"
from bast import Model, field


class Customer(Model):
    name: str = field(max_length=100)
    credit_note: str = field(default="", max_length=200, hidden=True)
```

Rows in `Customer`:

| id | name | credit_note |
|---|---|---|
| 1 | Ada | Pays late |

```python title="Query"
customer = await Customer.find_or_fail(1)
note = customer.credit_note
```

```python title="Response"
"Pays late"
```

```python title="Query"
customer = await Customer.find_or_fail(1)
answer = Customer.output_model().model_validate(customer).model_dump(exclude={"created_at", "updated_at"})
```

```python title="Response"
{"id": 1, "name": "Ada"}
```

This works when your action returns the record. If you copy the value into something else, such as a `dict`, it is
sent. When you return a class of your own, read [the limits of hidden fields](../limitations.md#hidden-fields) first.

## Next

- [Sharing and extending models](extending.md): give several models the same fields, or add your own to `User`.
- [Policies](../policies.md): who may do what with a record they can see.
- [Organizations](../features/organizations.md): members, roles and invitations.
