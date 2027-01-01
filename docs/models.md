# Models

!!! note "Where we are in the notes app"
    **Start:** the end of [Configuration](configuration.md): `database` and `auth` are on, the
    database is migrated, and `$TOKEN` holds Ada's access token. **End of this page:** notebooks
    and notes are stored in the database and served over REST and GraphQL. Arriving here first?
    Follow [Your project](project-structure.md#your-first-endpoint) and [Configuration](configuration.md#turning-on-the-database-and-sign-in)
    (about five minutes) to get to the start.

!!! tip "A `401` on a call that used to work?"
    Access tokens last 15 minutes. Run the `TOKEN=` and `AUTH=` lines from
    [Configuration](configuration.md#turning-on-the-database-and-sign-in) again for a fresh one.

This page adds models to the notes app. To learn models and queries from start to finish, or to look something up, go to
[Models and data](orm/index.md).

A **model** is a Python class that describes one database table. From that one class, Bast derives
the table and its migrations, the validation of incoming data, the JSON it returns, and, if you ask
for them, REST endpoints and GraphQL fields. You never write the schema, a serializer or a route
by hand.

Models need the `database` feature and a `DATABASE_URL` (see
[Configuration](configuration.md#turning-on-the-database-and-sign-in)). They live in `models/`,
one file or many: every file there is imported when the app starts.

## Generating a model

```sh
panther create:model Notebook
```

```text
Created models/notebook.py
```

<!-- skip: next "the generated file the page deletes next; models/notes.py declares Notebook again" -->
```python
# models/notebook.py
"""The Notebook model. Needs the "database" feature (config/app.py)."""

from bast import Model


class Notebook(Model):
    name: str

    # Serve it over REST and GraphQL by listing the operations to expose; each one needs a policy
    # named "<table>.<operation>" (for example "notebooks.list") registered in policies/.
    #
    # class Meta:
    #     expose = ["list", "get", "create"]
```

If the `database` feature is off, the command still writes the file but warns you that the app
will not start until you turn the feature on. Nothing forces you to generate models: a
hand-written class in any file under `models/` is the same thing.

## Defining a model

The notes app has notebooks, and notes that belong to a notebook. Both go in one file,
`models/notes.py`, so **delete the generated `models/notebook.py`** first. Two classes named
`Notebook` stop the app:

```text
ConfigurationError: A model named 'Notebook' is already declared
```

```python
# models/notes.py
from bast import HasMany, Model, field


class Notebook(Model):
    name: str
    notes: HasMany["Note"]

    class Meta:
        expose = ["list", "get", "create"]


class Note(Model):
    notebook: Notebook
    title: str
    body: str = ""
    pinned: bool = field(read_only=True, default=False)
    author_id: str | None = field(read_only=True, default=None)

    class Meta:
        expose = ["list", "get", "update"]  # notes are created by the CreateNote action (Actions guide)
```

Each annotated class attribute is a column. Reading `Note` top to bottom:

- `notebook: Notebook` means each note **belongs to** a notebook. Bast adds a `notebook_id` column
  with a foreign key and an index.
- `title: str` is required text. `body: str = ""` is optional, because it has a default.
- `pinned` and `author_id` are **read-only**: clients can see them but never set them. Only your
  code changes them (the `PinNote` and `CreateNote` actions in the next guide).
- `notes: HasMany["Note"]` on `Notebook` is the other side of `notebook`. It is not a column. It
  lets you load a notebook's notes.

Every model also gets three columns you do not declare:

- `id`: an integer primary key.
- `created_at` and `updated_at`: UTC timestamps. `updated_at` refreshes on every save.
- `organization_id`: added only when the `organizations` feature is on. It ties each row to one
  organization; see [Policies](policies.md#organizations).

### Field types

The notes app uses text, a yes-or-no field and a link to another model. A field can also be a number, a day, a moment,
one of a few choices, a UUID or a JSON object. [Fields](orm/fields.md) teaches each one with an example, and the
[reference](orm/reference-fields.md#field-types) lists them all, with what each is in the database, JSON and GraphQL.

Add `| None` to let a field have no value: `due: date | None = None`. Without it, a value is required unless the field
has a default.

### Identifiers: `Id`

`Id` is a `str` that GraphQL shows as `ID`. Use it for a reference that another system gives a record. See
[`Id`](orm/reference-fields.md#id).

### Numbers: `BigInt`, `Int32` and `AsString`

GraphQL's `Int` and numbers in JavaScript cannot hold every 64-bit integer. `BigInt`, `Int32` and `AsString` say what the
API should send instead, and what the warning at start-up means. See [`BigInt`](orm/reference-fields.md#bigint).

### Decimal digits and places

A `Decimal` holds 18 digits, 2 of them after the point, unless you give `max_digits` and `decimal_places`. See
[`Decimal`](orm/reference-fields.md#decimal).

### What `save()` checks

`save()` checks a record against its model before the database sees it, so a wrong value is the same error on every
database. It is `InvalidInput` (`422 validation_error`), and `details` names every wrong field at once, each with a
[detail code](reference/errors.md#detail-codes). The error never holds the value:

```python title="models/stock.py"
from decimal import Decimal

from bast import Model, field


class StockLevel(Model):
    qty: Decimal = field(max_digits=18, decimal_places=4)
    price: Decimal
```

<!-- skip: next "inside an action: needs a built app and its database" -->
```python
await StockLevel(qty=Decimal("1.23456"), price="9.99").save()
# InvalidInput: This StockLevel has invalid values: qty, price
# details: {"qty": [{"code": "decimal_max_places", ...}], "price": [{"code": "decimal_type", ...}]}
```

Nothing is converted or rounded:

| Field | Holds | Refuses |
|---|---|---|
| `str` | text up to `max_length`, a `StrEnum` member | any other type, a NUL character, text that is not valid Unicode |
| `Literal["a", "b"]` | one of its values | anything else |
| `int`, a belongs-to's `<name>_id` | a whole number of 64 bits, an `IntEnum` member | `"5"`, `5.0`, `True` |
| `float` | a `float` or an `int` | `"1.5"`, a `Decimal`, NaN and infinity |
| `Decimal` | a `Decimal` or an `int` that fits its [digits and places](orm/reference-fields.md#decimal) | a `float`, text, a value that would be rounded |
| `bool` | `True`, `False` | `1`, `0`, `"yes"` |
| `datetime` | a `datetime`; one with no time zone is UTC | text, a `date` |
| `date` | a `date` | text, a `datetime` |
| `UUID` | a `UUID` | its text form |
| `dict[str, Any]` | a `dict` | a list, text |

`None` is refused for a required field. On a new record, `None` for a field with a default takes the default.

- **It runs when the change is written**, not when you set the attribute. So it also covers a record you changed
  without calling `save()`, which is written by the next query or as the context ends.
- **Only what changed is checked** on a record you loaded. A row that already holds a wrong value, from raw SQL or from
  before this check, still saves its other fields.
- **A refused `save()` writes nothing, and the context stays usable.** Catch the error, correct the value and save again.
  A record you loaded is read back as stored, so set all your changes again, not only the wrong one.
  The one exception is a refused [change log entry](how-to/change-log.md#when-an-entry-is-refused).
- **Round a calculated amount yourself**, since only you know how it should round:

    <!-- skip: next "a fragment: `order` comes from the surrounding action" -->
    ```python
    order.tax = (order.total * Decimal("0.075")).quantize(Decimal("0.01"))
    ```

- **A hidden field is named without its rule**: its code is always `invalid_value`.
- **A `default` its own field cannot hold** (`price: Decimal = 0.5`) stops the app at start with `ConfigurationError`.
- **Not checked:** what is inside a `dict[str, Any]`, a SQL expression set on a field, and raw SQL. The database
  answers for those: what it refuses is `InvalidInput` too, without the field's name.

!!! note "Two limits only the database knows"
    Bast's check gives the same answer everywhere, but these values pass it and one database then refuses them. The
    answer is still `InvalidInput`, without the field's name.

    - **SQL Server counts an emoji as two characters.** There, `max_length=20` holds 20 letters but only 10 emoji.
    - **MySQL and MariaDB hold 65,535 bytes in a `str` with no `max_length`.** The other databases hold far more.

### Field options

Use `field(...)` when a plain default is not enough, as `pinned` and `author_id` do above. The options are `default`,
`unique`, `index`, `max_length`, `max_digits`, `decimal_places`, `read_only`, `hidden`, `requires` and `on_delete`.
[Fields](orm/fields.md) teaches the common ones, and the [reference](orm/reference-fields.md#field-options) lists them
all.

A `str` that is `unique` or has an `index` needs `max_length`. A `hidden` field needs a default or `| None` when the
model exposes `create`.

### Names you cannot use

`id`, `created_at`, `updated_at` and `organization_id` are Bast's. So is any name `Model` already
has, such as `save`, `delete`, `query` or `where`. You may *annotate* a generated column to help
your type checker, for example `notebook_id: int` next to `notebook: Notebook`, as long as the type
matches. A model cannot subclass another model; to share fields, use an
[abstract model](#sharing-fields-abstract-models).

### Table names and `class Meta`

The table is the class name in `snake_case`, made plural: `Note` becomes `notes`, and `OrderItem` becomes `order_items`.
`class Meta` changes that, and holds the other settings of the whole model, such as `expose` above, indexes and checks.
See [Table settings](orm/table-settings.md), and the [reference](orm/reference-fields.md#meta-options) for every option.

## Sharing fields: abstract models

Models that repeat the same fields can inherit them from an **abstract model**, a class declared with `abstract=True`. It
has no table and no API of its own. [Give several models the same fields](orm/extending.md#give-several-models-the-same-fields)
teaches it with examples.

### The rules

[What is refused, and when](orm/extending.md#what-is-refused-and-when) shows the errors. In full:

- A concrete model cannot be subclassed. It may use several abstract models.
- `AppendOnly` is an abstract model whose rows are never changed or deleted once saved. See
  [Keep rows that never change](how-to/append-only.md).
- A plain mixin cannot declare fields or a `Meta`. One with only methods, private names or `ClassVar`s is fine.
- A field is declared once. Declaring it again in the same way is allowed, a different type or option is refused.
- `id`, `created_at` and `updated_at` cannot be declared on a base. `organization_id: int` can, as a type hint for your
  editor: Bast makes the column. A global model cannot inherit it.

### `Meta` on an abstract model

Each option is inherited on its own, and `indexes` and `checks` add up. See
[Share the settings too](orm/extending.md#share-the-settings-too).

- A `global_model = True` on a base makes every child global, so its rows are shared by all organizations. A child that
  should not be sets `global_model = False`.
- `table`, `plural`, `triggers`, `external` and an `Index` with a `name=` belong to one table, so a base cannot set them.
- A base's indexes, checks and `search` can name only its own fields. Names are made for each table
  (`ck_products_rate_positive`), so two children never clash.

### Relations on a base

A belongs-to on a base gives each child its own column and foreign key. A `HasMany` on a base is resolved for each child,
and each child needs its own back-reference.

### Public ids

A public id on a base is inherited like any field: declare the field and `Meta.public_id` on the same base. With the
app-wide `public_ids="uid"`, Bast uses an inherited `uid` in place of a generated one. See [Public ids](#public-ids).

## Adding fields to Bast's own models

`User`, `Organization`, `Membership` and `Invitation` are Bast's models. Declare your own fields for them on an abstract
model, and attach it with `Bast(model_extensions={User: AccountFields})`. A value can also be a list of abstract models.
[Add fields to `User`](orm/extending.md#add-fields-to-user) teaches it with examples. The methods and properties you
write there work on the built-in model as well: [an example](orm/extending.md#add-a-method-or-a-property-to-user).

There is no `config/app.py` setting for this, because that file is read before your models are imported.

### Rules for extension fields

- `User` needs the `auth` feature. The other three need `organizations`. No other model can be a key.
- A field needs a default or `| None`, because Bast creates these rows itself: `register`, `accept_invitation`,
  `invite_member`, `panther users:grant` and the test helpers.
- A field's name must be new, and `organization_id` is refused.
- `Meta` holds only `indexes` and `checks`. A check may name only your own fields. Bast reads its SQL word by word, so a
  function spelled like one of the model's columns is refused too.
- A belongs-to can point at a global model, but not at one whose rows belong to an organization. Bast looks only at the
  target itself: a global model that reaches one organization through another model is not noticed.
- `on_delete="cascade"` is refused. Use `set_null` or `restrict`.
- An extension adds to a model and never changes how it works. So it cannot inherit `ChangeLogged`, `SoftDelete`, `CreatedBy`, `UserStamps` or
  `AppendOnly`. The error says what to do instead.
- Methods, properties, constants and nested classes, inherited ones too, work on the built-in model, and `super()` reaches your
  own bases. `isinstance(user, AccountFields)` is true. No property is in an answer or an input.
- Each needs a name that is new. The app does not start if the model or another extension has it, or if it starts with `_bast_` or
  `_sa_`. On these models, `organization_id` and `is_deleted` are never free.
- Of the special methods, only `__str__` and `__repr__` are allowed. Bast itself prints no record, not even in its logs. A Pydantic error
  quotes a record's `__repr__`, and reaches a log if you turn on `LOG_EXCEPTION_MESSAGES` or use a formatter of your own, so
  keep private data out of it.
- SQLAlchemy's `@validates` and `@reconstructor` are refused, because they could change a field of Bast's own. For a rule on your own
  fields, use `Meta.checks`.
- An extension cannot inherit `abc.ABC`, a `Protocol` or a generic class, or have a metaclass or `__slots__`.
- A `field(...)` with no type annotation is refused, because it would not become a column.
- Building an app changes the built-in classes while it runs, so set up one app at a time in one process. When an extension is
  refused, the models are as they were, and an app built before keeps working. If that app cannot be set up again either, for example
  because a model declared since is broken, no model is ready, and the error says so.
- A `created_by` you declare yourself is an ordinary link, not a stamp. `Organization.input_model()` takes `created_by_id`, so
  leave it out of what a client may send.
- A plain `<name>_id: int` is a number with no foreign key, so nothing keeps it pointing at a row.

### Defaults and migrations

`panther migration:create` adds the columns. A default that is a `bool`, an `int`, a `str` with a `max_length`, a `Literal`
or an enum member of those types also becomes the column's database default, so rows already there get it. Any other
required field needs [a value for those rows](orm/migrations.md#add-a-field-that-must-have-a-value).

- **A changed default writes no migration.** Bast fills the new one on the rows it creates. To change the database's own,
  use `op.alter_column("users", "is_test", server_default="1")` in a migration.
- **Two extensions that point at each other** (`User` at `Organization`, and back) make a cycle when one migration creates
  both tables, and SQLAlchemy warns that it cannot sort them. Add one of the links in a later migration.
- **[`panther organizations:backfill`](features/organizations.md)** writes the default of a required field without a
  database default as a constant. A factory, a `Decimal`, a date or JSON is refused there, with an error that names the
  field.

### Reading the fields

They are fields like any other, in queries and in what your actions return. `hidden=True` keeps one out of every answer.
Bast's own actions, such as `login` and `list_members`, never show them. Your type checker does not know them, so write
`cast(AccountFields, user).is_test`.

`User`, `Organization`, `Membership` and `Invitation` are global models: filter your queries by `ctx.organization_id` yourself.

### Linking to an organization's records

To link a membership or an invitation to records of its organization, such as the projects a member works on, make a tenant
model with two belongs-tos and a unique pair.
[Link a member to some of an organization's records](orm/extending.md#link-a-member-to-some-of-an-organizations-records)
shows it. The other direction, a `project: Project | None` on the `Membership` extension, is refused when the app starts:
every organization shares that table.

**A link stays inside its organization.** When a row is saved, Bast checks that the row it points at belongs to the
same organization. Another organization's row is refused as if it did not exist: `InvalidInput`,
`invitation_id: no Invitation with id 7`.

- **When it runs:** when the row is created, when the link changes, and when the row moves to another organization. It costs
  one indexed read per link.
- **What it covers:** links to a tenant model, and to any global model with an `organization_id` or a belongs-to
  `Organization`, yours included. A row of such a global model whose organization is `NULL` cannot be linked to.
- **Which organization counts:** the row's own, for a tenant row and for a global row that belongs to one. A global row that
  belongs to none follows the call's organization. A script or a job in no organization gets `PolicyDenied` for such a link: run
  it in one, with `bast.context(actor=bast.system("import"), org=1)`.
- **What it does not cover:** a target moved to another organization afterwards, a link stored before the check existed, and raw
  SQL (see [Limitations](limitations.md)).

Removing a member cancels the invitations sent to them or by them, and suspending one cancels those they sent. The
rows stay, with `cancelled_at` set, and so do their links.

## Exposing a model over the API

A model with no `expose` is internal: your actions can use it, but it has no endpoints. Each
operation you list in `expose` becomes an endpoint, served over REST and GraphQL, and guarded by a
policy named `<plural>.<operation>`:

| Operation | REST | GraphQL | Policy | Policy receives |
|---|---|---|---|---|
| `list` | `GET /api/notes` | query `notes(first, after, ...filters)` | `notes.list` | `None` |
| `get` | `GET /api/notes/{id}` | query `note(id)` | `notes.get` | the note |
| `create` | `POST /api/notes` (201) | mutation `createNote(...)` | `notes.create` | `None` |
| `update` | `PATCH /api/notes/{id}` | mutation `updateNote(id, ...)` | `notes.update` | the note |
| `delete` | `DELETE /api/notes/{id}` (204) | mutation `deleteNote(id)` | `notes.delete` | the note |

With [organizations](features/organizations.md), the organization of a row is never an input: `create` takes it from the
call. That holds for a [global model whose rows belong to an organization](actions.md#records-that-belong-to-an-organization) too.

There is **no default policy**. Until each name is registered, the app refuses to start and lists
every name it is missing:

```text
ConfigurationError: Unregistered policies: notebooks.create, notebooks.get, notebooks.list, notes.get, notes.list, notes.update. Register each with @bast.policy("<name>") (or run 'panther create:policy <Name>')
```

For now, let anyone who is signed in do everything. [Policies](policies.md) tightens this later.
Do not deploy the app in this state: until then, any signed-in caller can read and edit every note.

```python
# policies/notes.py
from typing import Any

from bast import Actor, policy


def signed_in(actor: Actor, record: Any | None = None) -> bool:
    """Anyone who is signed in. The Policies guide tightens this."""
    return actor.type != "anonymous"


for name in ["notebooks.list", "notebooks.get", "notebooks.create", "notes.list", "notes.get", "notes.update"]:
    policy(name)(signed_in)
```

`policy(name)` is a decorator, so `policy(name)(signed_in)` registers the same function under each
name.

Create the tables, restart the server and try the endpoints (`$AUTH` comes from
[Configuration](configuration.md#turning-on-the-database-and-sign-in)):

```sh
panther migration:create -m notes
panther migration:run
panther run
```

```sh
curl -s localhost:8000/api/notebooks "${AUTH[@]}" -d '{"name":"Work"}'
```

```json
{"id":1,"name":"Work","created_at":"2026-12-04T21:54:08.717583Z","updated_at":"2026-12-04T21:54:08.717584Z"}
```

```sh
curl -s localhost:8000/api/notes "${AUTH[@]}"
```

```json
{"items":[],"next_cursor":null}
```

What the generated endpoints give you without extra code:

- **Validation from the field types.** Wrong types, missing required fields, read-only fields and
  unknown fields are refused:
  ```json
  {"error":{"code":"validation_error","message":"Invalid input","details":{"colour":[{"code":"extra_forbidden","message":"Extra inputs are not permitted"}]}}}
  ```
- **Filtering.** A list takes an exact-match query parameter for each field that is not hidden
  and not JSON: `GET /api/notebooks?name=Work`.
- **Pagination.** A list returns `{"items": [...], "next_cursor": ...}`. Pass `?first=10` for the
  page size (default 25, at most 100), and `?after=<next_cursor>` for the next page. `next_cursor`
  is `null` on the last page. A model with `Meta.pagination = "offset"` pages by number instead:
  `?page=2&page_size=25` returns the page with its total ([numbered pages](#numbered-pages-page-and-metapagination)).
- **Partial updates.** `PATCH` changes only the fields you send.
- **Only the operations you list.** `POST /api/notes` answers `405 method_not_allowed`, because
  `create` is not in `Note`'s `expose`.

Over GraphQL, related records can be selected in the same query:

```sh
curl -s localhost:8000/graphql "${AUTH[@]}" -d '{"query":"{ notebooks { items { id name notes { title } } } }"}'
```

```json
{"data":{"notebooks":{"items":[{"id":1,"name":"Work","notes":[]}]}}}
```

## Public ids

[An id that says nothing](orm/hidden-rows.md#an-id-that-says-nothing) introduces public ids with examples. This section
says what each door shows.

By default a client names a record by its integer `id`: `GET /api/orders/42`. Integers are easy to guess
and count (order 42 tells anyone you have had 42 orders). A public id is a field that clients name the
record by instead. The integer stays the primary key: foreign keys, joins and indexes keep using it, and
your code still reads `order.id`. It is just never shown to a client, nor accepted from one.

Turn it on for every model of the app in `config/app.py` (or `Bast(public_ids="uid")`):

```python title="config/app.py"
features = ["database", "auth", "organizations"]
public_ids = "uid"
```

Every model, Bast's own `User` and `Organization` included, then has a generated field
`uid: UUID = field(unique=True, default=uuid4, read_only=True)`. To use one model's own field instead,
or to give public ids to some models only, name the field in `class Meta`:

```python title="models/orders.py"
from decimal import Decimal
from uuid import UUID, uuid4

from bast import Model, field


class Order(Model):
    uid: UUID = field(unique=True, default=uuid4, read_only=True)
    total: Decimal

    class Meta:
        public_id = "uid"
        expose = ["list", "get", "create", "update", "delete"]
```

A `Meta.public_id` wins over the app-wide setting. The field must be a `UUID` or a `str` (a slug, say:
`slug: str = field(max_length=40, unique=True, read_only=True)`), `unique=True`, `read_only=True`, not
nullable and not hidden. A model with a public id may belong only to models that have one too: otherwise its
`<relation>_id` would show the target's integer, so the app refuses to start and names the relation. A model
*without* a public id may belong to one that has one: its own `id` stays the integer, and its `<relation>_id`
is the target's public id.

**A public id names its record for good.** It must be `read_only`: the generated `uid` is, and a field you
declare yourself must say `read_only=True` too (a slug as well, set in code or by a default). Changing it
would change the record's `id`, and links and record channels clients hold under the old one would stop
resolving. A public id that is not `read_only` stops the app at start-up, and the error names the field.

**A public id is unique across the whole table, on a tenant model too.** Other unique fields of a model that
belongs to an organization are unique per organization, but a public id is not: the same id never names
two records, whatever their organization, so a client can quote it without saying which organization it
means. The database key is `uq_<table>_<field>` (a per-organization one is
`uq_<table>_organization_id_<field>`). An id is still looked up in the caller's organization only, so
another organization's id answers `404`.

**Give a slug public id a random value.** Because the slug is unique across organizations, one made in code
from what a client sends (`slugify(name)`) can clash with another organization's record, and the conflict on
save, or an "add `-2` and try again" loop, tells a member of one organization that another organization has
that slug. Use a random value (`default=lambda: uuid4().hex`) or add a random suffix
(`f"{slugify(name)}-{token_hex(4)}"`), never a value made only from what the client sends.

What a client sees, on REST, GraphQL, the MCP tool door and the WebSocket doors alike:

- **`id` is the public id.** The output has `"id": "0b7e9a1c-…"` (a string; GraphQL types it `ID`), and no
  `uid` field. The primary key is in no answer, no error message and no list cursor.
- **Every id a client sends is the public id**: the REST path (`/api/orders/0b7e9a1c-…`), an action's record
  parameter (`order_id`), a relation input (`customer_id` on create and update), a list filter
  (`?customer_id=…`), every GraphQL `id` argument, an MCP tool's arguments (their schema says
  `"format": "uuid"`), a record channel (`orders.0b7e9a1c-…`) and a GraphQL subscription's `id`. An integer
  names nothing: the REST path answers `404`, an input `422`.
- **A belongs-to's `<relation>_id`** is the target's public id, and so is `organization_id` when
  `Organization` has one.
- **The organization**, in the `X-Organization` header, an [organization
  argument](features/organizations.md#the-organization-as-an-argument) and a WebSocket's `auth` or
  `connection_init`, is the organization's public id once `Organization` has one; an integer is refused.
- **An unknown id and another organization's are the same answer**, `404 not_found`, as without public ids.

The id is resolved inside Bast, in the caller's organization and scopes, so a handler still gets the record
(or, for an organization argument, the organization's integer key) it declared. In your own code:

```python title="actions/orders.py"
order = await Order.find_by_public_id(text)          # None when there is none in scope
order = await Order.find_by_public_id_or_fail(text)  # NotFound
order = await Order.find(42)                          # still the primary key
```

**List cursors are sealed** with a key derived from `APP_KEY` (AES-GCM, with the `cryptography` package:
install it, or an extra that brings it, such as `jobs`), so a cursor cannot be read for the key it continues
after, nor forged. Without `APP_KEY` or `cryptography` an app with public ids refuses to start, naming what
is missing. Rotating `APP_KEY` keeps cursors working
while the old key is in `APP_KEY_PREVIOUS`. A cursor is bound to its model, not to its caller: one passed to
another caller only sets where that caller's own list starts, inside their own organization and scopes.

**Bast's own actions follow.** With public ids on, the API key, role, invitation, member, notification and
personal MCP token actions answer and take their rows' public ids (a user's, an organization's, a key's), and
the notifications' `before` cursor is sealed. [Search](features/search.md) filters on a belongs-to take the
target's public id, and its facets are counted by it; an integer there is refused. A facet names each
target as a record's `<name>_id` does, whether or not your list scopes would show that target.

**What still shows integers.** None of these is an answer a door builds:

- the access token's subject (a JWT's `sub` can be decoded, so it is not a public-id surface);
- what the audit log and the job queue record;
- the payloads of the events Bast's own actions emit (`member.removed`, `notifications.read`, ...), which
  reach your event handlers, not clients: a handler that forwards one (a webhook) maps its ids first.

A notification's own `data` is yours: Bast returns it as you stored it. A cursor is bound to its model and
its filters, not to the caller: another caller who replays it reads their own records from that position.
Your own actions decide what they return: return the model (`-> Order`), not `{"id": order.id}`.

**Adding a public id to a table that has rows** needs a value for each existing row before the column can be
`NOT NULL` and unique: see [the upgrade guide](project/upgrading.md#public-ids-for-an-existing-table).

## Relations

`notebook: Notebook` gives `Note` a `notebook_id` column, and `notes: HasMany["Note"]` lets you load a notebook's notes.
A relation never loads on its own. Load it when you need it:

<!-- skip: next "inside an action: needs a built app and the notes database" -->
```python
notebook = await note.related("notebook")   # one Notebook
notes = await notebook.related("notes")     # a list of Note, 100 at most
```

In GraphQL, a client can select `notebook { name }` or `notes { title }` when the other model is itself exposed with
`get` or `list`. They are loaded in batches, so a list does not cost a query for each item. One request may resolve at
most `GRAPHQL_MAX_RELATION_LOADS` relation fields (default 2000).

[Relations](orm/relations.md) teaches the rest: links that may be empty, many to many, and loading them for a whole list.

### When the target is deleted: `on_delete`

Deleting a record that others point at is refused, unless their relation has `on_delete="cascade"` (delete them too) or
`"set_null"` (keep them, with no link). [Relations](orm/relations.md#delete-a-record-others-point-at) shows each one, and
the [reference](orm/reference-fields.md#on_delete) says what each database does.

## Querying and saving

Inside an action, models query the database directly. Each call is scoped to the caller: rows of
another organization, or rows a [scope](policies.md#scopes) hides, are never returned.

<!-- skip: next "inside an action: needs a built app and the notes database" -->
```python
note = await Note.find(1)               # a Note, or None
note = await Note.find_or_fail(1)       # a Note, or 404 not_found

pinned = await Note.where(pinned=True).order_by("-updated_at").limit(5).get()   # a list
first = await Note.where(title__contains="plan").first()                         # a Note or None
count = await Note.where(notebook_id=1).count()
page = await Note.query().paginate(first=25, after=None)                         # page.items, page.next_cursor
numbered = await Note.query().page(number=2, size=25)                            # items, total_count, has_next_page
skipped = await Note.query().order_by("title").offset(50).limit(25).get()          # rows 51 to 75

note = Note(notebook_id=1, title="Groceries", body="tea, milk")
await note.save()        # INSERT; note.id, created_at and updated_at are now set
note.title = "Shopping"
await note.save()        # UPDATE
await note.delete()
```

[Making queries](orm/queries.md) teaches filters, order and limits with a result for each, and
[Saving and deleting](orm/saving.md) teaches the rest. The [reference](orm/reference-queries.md) lists every lookup and
method.

A save that breaks a database rule, such as a duplicate unique value, becomes `422 validation_error`.

### OR: `bast.Q`

To match either of two filters, put each in a `bast.Q` and join them with `|`. See
[Match one filter or another](orm/queries.md#match-one-filter-or-another-with-bastq).

The OR stays inside what the caller may see. The organization filter and the actor's [scopes](policies.md#scopes) still
wrap it, so `Q(a) | Q(b)` never returns a row of another organization or one a scope hides.

### Numbered pages: `page()` and `Meta.pagination`

`paginate()` reads a list a page at a time from a cursor, and `page()` by page number with a total. `Meta.pagination`
chooses which one a model's generated list uses. See [Long lists](orm/long-lists.md).

#### A page of your own rows: `map`

`map` turns a page of records into a page of your own rows. See
[Turn a page of records into something else](orm/long-lists.md#turn-a-page-of-records-into-something-else).

### Updating many rows at once: `update()`

`update(**values)` sets the values on every row the query matches and returns how many it changed. See
[Change every match](orm/bulk-and-locks.md#change-every-match), and
[what it refuses](orm/bulk-and-locks.md#what-is-refused).

Records already loaded in the context read the new values after it. Changes you have not saved yet are written before it.
There is no bulk delete: load the rows and delete each one.

### Locking rows: `for_update()`

`for_update()` locks the rows a query reads until the context ends, so that actions that change the same row take turns.
See [Take turns with a lock](orm/bulk-and-locks.md#take-turns-with-a-lock), and
[when someone else has the lock](orm/bulk-and-locks.md#when-someone-else-has-the-lock) for `nowait` and `skip_locked`.

#### On each database

PostgreSQL and SQL Server lock the rows. MySQL and MariaDB also lock the gaps between them, and SQLite locks the whole
database. [On each database](orm/bulk-and-locks.md#on-each-database) says what that means for your code. The statements are:

| | Lock | `key_share` | `nowait` | `skip_locked` |
|---|---|---|---|---|
| PostgreSQL | `FOR UPDATE` | `FOR NO KEY UPDATE` | `NOWAIT` | `SKIP LOCKED` |
| MySQL, MariaDB | `FOR UPDATE` | the same lock | `NOWAIT` | `SKIP LOCKED` |
| SQL Server | `WITH (UPDLOCK, ROWLOCK)` | the same lock | `NOWAIT` hint | `READPAST` hint |
| SQLite | the database's write lock | the same lock | no wait for that lock | waits, then reads every row |

#### Lock in a fixed order

Lock the parent first, then its children, and several rows of one table with `order_by("id")`.
[Keep a limit](orm/bulk-and-locks.md#keep-a-limit) shows it, and why the children are locked too.

#### What a lock refuses

These are `ConfigurationError`:

- a locked query in an action with `mutates = False`: a lock is a write;
- `count()`, `aggregate()`, `page()` or `update()` of a locked query;
- `nowait=True` with `skip_locked=True`;
- a global model whose rows belong to an organization, such as `Membership`, unless the query filters that column.

### The context rule

[Contexts, transactions and errors](orm/contexts.md) teaches what a context keeps, what an error undoes, and when you can go
on after one.

Every query and save runs **inside a context**, which records who is acting and in which
organization. An action always has one. Anywhere else, such as a script, a seed, a test or an
event handler, open one with `bast.context`:

```python
# count_notebooks.py, run with `python count_notebooks.py` from the project directory
import asyncio

import bast
from app import app  # building the app connects the database and registers the models
from models.notes import Notebook


async def main() -> None:
    async with bast.context(actor=bast.system("script"), org=None, label="count notebooks"):
        print(await Notebook.query().count(), "notebook(s)")
        work = await Notebook.where(name="WORK").first()
        print(work)  # None: an exact match is case-sensitive
        work = await Notebook.where(name__contains="wor").first_or_fail()
        print(work.name, await work.related("notes"))


asyncio.run(main())
```

```text
1 notebook(s)
None
Work []
```

- `actor` is who is acting. `bast.system("name")` is a trusted system actor: scopes do not
  narrow what it sees, and `has_role` is true for every role.
- `org` is the organization id, or `None` when the `organizations` feature is off. It is required,
  so that you never forget to choose one.
- `label` names the work in the audit log. A context that writes commits when the block ends, rolls
  back if it raises, and records one audit entry when `audit` is on.

Without a context, a query fails at once:

```text
bast.errors.MissingContextError: No active Bast context; wrap the call in `async with context(...)`
```

## Migrations

Bast compares your models with the database and writes the difference as a migration file
(Alembic, under `migrations/`). Run these from the project directory:

| Command | Does |
|---|---|
| `panther migration:create -m "add notes"` | Writes `migrations/versions/<date>_<rev>_add_notes.py` for what changed; prints `No changes detected` if nothing did |
| `panther migration:run` | Applies every pending migration (`--to REV` for one revision) |
| `panther migration:rollback` | Undoes the latest migration |
| `panther migration:reset` | Undoes every migration, dropping their tables (asks first; `--yes` skips the question) |

Commit `migrations/` with your code, and run `panther migration:run` whenever you deploy.

- **Read each generated file before running it.** `migration:create` warns when a migration drops a table or a column.
- It never drops a table it does not know about unless you pass `--allow-drop-tables`.

[Migrations and databases](orm/migrations.md) shows how to add a required field, rename one without losing data, and what to
do when a migration fails half-way.

## Common errors

| Error | Cause and fix |
|---|---|
| `Notebook needs the 'database' feature` | Add `"database"` to `features` |
| `Unregistered policies: notes.get, ...` | Register a policy for every exposed operation |
| `Tag.label: a unique or indexed str field needs a length: add max_length` | Give the field `max_length=` |
| `MissingContextError: No active Bast context` | Wrap the code in `async with bast.context(...)` |
| `RelationNotLoaded` | Load the relation with `await obj.related("name")` first, or with `.with_related("name")` on the query |
| `on_delete='set_null' needs an optional belongs-to` | Annotate the relation `Target \| None` |
| `This X is still referenced by other records` | Rows still point at the record. Delete or move them first, or give their relation an [`on_delete`](#when-the-target-is-deleted-on_delete) |
| `unsupported field type` | Use a supported type from [Field types](#field-types) |
| `no such table: notes` (or your database's equivalent) | Run `panther migration:create` and `migration:run` |

## The notes app so far

```text
notes/
├── app.py, config/app.py   features = ["database", "auth"]
├── models/notes.py         Notebook, Note (as above)
├── policies/notes.py       signed_in, registered for the six exposed operations (as above)
├── actions/ping.py         from Your project
└── migrations/             initial (auth tables) and notes
```

**Next:** [Actions](actions.md) adds creating and pinning notes, and records who wrote each one.
