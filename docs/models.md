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

| Annotation | Column | JSON |
|---|---|---|
| `str` | text, or `VARCHAR(n)` with `max_length=n` | string |
| `Id` (`from bast import Id`) | as for `str` | string; GraphQL `ID` (see [Identifiers](#identifiers-id)) |
| `int` | 64-bit integer | number; GraphQL `Int`, which holds 32 bits (see [Numbers](#numbers-bigint-int32-and-asstring)) |
| `BigInt` (`from bast import BigInt`) | 64-bit integer | string of digits, such as `"9223372036854775807"`; GraphQL `BigInt` |
| `Annotated[int, Int32]` | 64-bit integer | number, refused outside 32 bits when sent; GraphQL `Int`, with no start-up warning |
| `bool` | boolean | `true` / `false` |
| `float` | floating point | number |
| `Decimal` | `NUMERIC(18, 2)`, or the [digits and places](#decimal-digits-and-places) it declares | string at the field's places, such as `"13.50"`, never with an exponent, so no precision is lost; GraphQL `Decimal` |
| `Annotated[Decimal, AsString]` | as for `Decimal` | string, as for `Decimal`; GraphQL `String` |
| `datetime` | timestamp, stored in UTC | ISO 8601 ending in `Z`. Input must include a time zone |
| `date` | date | `"2026-12-04"` |
| `UUID` | `uuid` on PostgreSQL, a 36-character string elsewhere | string, such as `"0b7e…-…"` (36 characters) |
| `Literal["a", "b"]` | short string, sized to the longest choice | one of the strings |
| `dict[str, Any]` | JSON (`JSONB` on Postgres) | object |
| `SomeModel` | `some_model_id` foreign key | `some_model_id` number |
| `HasMany["SomeModel"]` | none (the other model holds the key) | GraphQL only, see [Relations](#relations) |

Add `| None` to make a field nullable: `due: date | None = None`. Without `| None`, a field is
`NOT NULL`, and a value is required unless the field has a default. Other unions, lists, enums
and bytes are not supported: use a `Literal`, a JSON `dict` or a separate model instead.

### Identifiers: `Id`

A `str` is a GraphQL `String`. When the string is an identifier, such as the reference another system gives a
record, type it `Id` and GraphQL shows it as `ID`:

```python title="models/member.py"
from bast import Id, Model, field


class Member(Model):
    external_ref: Id = field(max_length=64, unique=True)  # GraphQL ID!
    badge: Id | None = None  # GraphQL ID
```

`Id` and `Id | None` work on a model field, where they type the field, its create and update arguments and its list
filter. On an action they work on parameters, results and the fields of the
[input and result classes](how-to/rest-and-graphql.md#how-graphql-fields-are-chosen) it uses, and so does `list[Id]`
(a model field cannot be a list). Name it as `Id` itself: an input typed with an alias (`type MemberId = Id`) is
`JSON` on GraphQL, as for any `type` alias.

- **It is a `str`** in your code and to the type checker. REST, MCP and the WebSocket take, refuse, send and
  describe it exactly as they do a `str`, and its column is a `str`'s, so changing a field from one to the other
  needs no migration.
- **Changing an existing `str` to `Id` changes your GraphQL schema.** A client that declares a variable `$ref: String!`
  for that argument is refused until it declares `$ref: ID!`. REST and MCP clients see no difference.
- **It checks nothing.** Bast does not look the record up or ask whether the caller may use it: that is your
  action's work. To have Bast load a record from its id, take a
  [record parameter](actions.md#record-parameters) instead.
- **GraphQL takes an integer for any `ID`** and passes it on as text, by its specification: `memberId: 5` arrives as
  `"5"`. REST, MCP and the WebSocket refuse the number `5`, as for a `str`. Send a string and every door agrees. See
  [Identifiers on each door](architecture/doors.md#identifiers-on-each-door).
- **To limit its length,** use `field(max_length=64)` on a model and `Annotated[Id, Field(max_length=64)]` on an
  action's parameter.

The keys Bast adds are not `Id` fields: a model's `id` is GraphQL `ID` when the model has a [public id](#public-ids),
and `Int` when it does not, and a relation's `<name>_id` follows the model it points to.

### Numbers: `BigInt`, `Int32` and `AsString`

A JSON number loses integers past 2^53 in JavaScript, and GraphQL's `Int` holds only 32 bits
(-2,147,483,648 to 2,147,483,647). A plain `int` field is a 64-bit column, so an `int` field can hold a
value GraphQL cannot send. `bast.types` has three ways to say what the API should do. None of them changes
the column: every one is the same 64-bit integer (or `NUMERIC`) column as before, so switching costs no
migration.

```python title="models/ledger.py"
from decimal import Decimal
from typing import Annotated

from bast import BigInt, Model
from bast.types import AsString, Int32


class Ledger(Model):
    balance_minor: BigInt  # GraphQL BigInt; a string on every door
    line_count: Annotated[int, Int32] = 0  # GraphQL Int: the app accepts the 32-bit limit
    rate: Annotated[Decimal, AsString] = Decimal("0")  # GraphQL String, for a client that has no Decimal
```

- **`BigInt`** is a Python `int` in your code, from -2^63 to 2^63 - 1. Every door sends it as a string of
  base-10 digits (`"9223372036854775807"`): REST, MCP, the WebSocket and GraphQL's `BigInt` scalar. It
  accepts a JSON integer or a string of digits with an optional leading `-`; a float, a boolean, `+`, spaces,
  underscores, an exponent and a number outside 64 bits are refused without repeating the value. Leading zeros
  are allowed (`"007"` is 7) and not counted; past them, a string of more than 20 digits is refused for not
  fitting 64 bits, on its length, before it is read. Its JSON
  Schema (the MCP tool schemas) is `{"type": "string", "format": "int64", "pattern": "^-?[0-9]+$"}`. It also
  works on an action's parameters and results (`-> BigInt`, `list[BigInt]`, a field of a result class).
- **`Annotated[int, Int32]`** says the field fits 32 bits, so the start-up warning below does not name it, and
  holds what clients send to that: a value outside -2,147,483,648 to 2,147,483,647 sent through REST, MCP, the
  WebSocket or a job, or passed to an action from code, is refused (`validation_error`, repeating no value), on
  a model field and an action parameter alike. GraphQL refuses it at its `Int` type, with `bad_request`, as any
  GraphQL type error. A value the app sets on a model itself and saves (`Model(...).save()`), or writes with
  SQL, is not checked: past the range, it fails that field on GraphQL. It is a number on the wire, as an `int`
  is; its JSON Schema adds `minimum` and `maximum`.
- **`Annotated[Decimal, AsString]`** shows a `Decimal` as a GraphQL `String` instead of the `Decimal`
  scalar, for a client whose tooling has no custom scalars: in the field, in create and update, and in the list
  filter alike (the action still gets a `Decimal`). REST, MCP and the WebSocket send it as they send any `Decimal`.
  It is the one explicit conversion of a number to a string: no door does it on its own. It goes on a
  `Decimal` only: on any other type, a model field, an action's parameter or its result (a nested class's field
  included) stops the app at start-up with a `ConfigurationError`.

A marker is the one item of its `Annotated`: `Annotated[int, Int32, Field(ge=0)]` on a model field is refused,
as `Annotated[int, Field(ge=0)]` is, since the `Field` would be lost.

`Int32` and `AsString` are provisional names: they may change before 2.0.0, and only `bast.types` holds them.

**The start-up warning.** When the GraphQL door is on, each model field declared plain `int` logs one
warning on the `bast.graphql` logger, once per process, and the app starts as usual:

```text
Ledger.count is a 64-bit int shown as GraphQL Int (32 bits): declare it bast.types.BigInt, or Int32 to accept the limit
```

Declare the field `BigInt` if it can grow past 2,147,483,647 (its value is then a string on REST, MCP
and the WebSocket too), or `Annotated[int, Int32]` if it cannot. `id`, `organization_id`, a relation's `<name>_id`, hidden
fields and `BigInt` or `Int32` fields are never named. A key is still GraphQL `Int` when the model has no
[public id](#public-ids): see [Known limitations](limitations.md#graphql).

A value GraphQL's `Int` cannot hold is never cut short or sent as a float. Sent in, it is refused
(`bad_request`, "Argument 'count': an Int is a whole number from -2147483648 to 2147483647"). Sent out, the
field fails with `internal_error` and "The value of Ledger.count does not fit Int", and the server logs a
warning naming the field; a mutation [saves nothing](how-to/rest-and-graphql.md#when-graphql-cannot-send-a-mutations-result)
then. REST, MCP and the WebSocket send a plain `int` of any size as a number.

How each door reads and writes a `Decimal` is in [Numbers on each door](architecture/doors.md#numbers-on-each-door).

### Decimal digits and places

A `Decimal` field is `NUMERIC(18, 2)` unless it says otherwise: 18 digits in all, 2 of them after the decimal
point. Declare its own with `field(max_digits=..., decimal_places=...)`, the same names Pydantic's `Field` uses:

```python title="models/stock.py"
from decimal import Decimal

from bast import Model, field


class StockLevel(Model):
    qty: Decimal = field(max_digits=18, decimal_places=4)  # NUMERIC(18, 4): 1.2345
    tax_rate: Decimal = field(max_digits=6, decimal_places=3, default=Decimal("0"))  # NUMERIC(6, 3): 7.125
    price: Decimal  # NUMERIC(18, 2), as before
```

- **An omitted option keeps its default**: `field(decimal_places=4)` is `NUMERIC(18, 4)`, `field(max_digits=10)`
  is `NUMERIC(10, 2)`. A field that declares neither is exactly the `NUMERIC(18, 2)` column it was, so adding
  the options to Bast changes no existing table and writes no migration.
- **The limits are what every supported database holds**: `max_digits` from 1 to 38 (SQL Server's most),
  `decimal_places` from 0 to 30 (MySQL and MariaDB's most) and never more than `max_digits`. Outside them, or on a
  field that is not a `Decimal`, the model is refused when it is defined (`ConfigurationError`, naming the field).
  So is a `default` that does not fit, or that is not a `Decimal` or a whole number.
- **A value that does not fit is refused, never rounded**, on REST, GraphQL, MCP and the WebSocket alike, as a
  `validation_error` whose detail under the field has one of Pydantic's codes:
  `decimal_max_places` (`"1.23456"` for `qty`: "Decimal input should have no more than 4 decimal places"),
  `decimal_whole_digits` (`"1000"` for `tax_rate`, which holds 3 whole digits) or `decimal_max_digits`. Trailing
  zeros do not count: `"1.23450"` fits 4 places. A bulk [`update()`](#updating-many-rows-at-once-update) refuses such a
  value too, and so does [`save()`](#what-save-checks), with the same codes. A list filter takes any decimal, since comparing with more places (`>= 9.995`)
  is meaningful.
- **Every door sends the value at its field's places**: `1.2` saved to `qty` comes back as `"1.2000"`.

**Changing the digits or places** of an existing field is a column change: `panther migration:create` writes an
`alter_column` (on SQLite, a batch rebuild of the table), and `migration:rollback` changes it back. Widening keeps
every value. Narrowing (fewer places or fewer digits) is the database's own conversion of the rows already
there: PostgreSQL, MySQL, MariaDB and SQL Server round a value to the new places, or fail on one that no longer
fits, each in its own way. SQLite keeps the old values as they are, so a filter or a sum still sees `1.2345` while
every door sends `"1.23"`. Check the data before you narrow.

!!! warning "SQLite stores a decimal as a float"
    SQLite has no exact decimal column: it keeps a `NUMERIC` value as a floating-point number, so a value is exact
    there only up to about 15 significant digits (`12345678901234.1234` reads back as `12345678901234.1230`).
    PostgreSQL, MySQL, MariaDB and SQL Server store every declared digit. This is tracked in ticket 17tnw2bvrbh;
    until it is fixed, use one of those databases for values longer than 15 digits.

### What `save()` checks

`save()` checks a record against its model before the database sees it, so a wrong value is the same error on every
database. It is `InvalidInput` (`422 validation_error`), and `details` names every wrong field at once, each with a
[detail code](reference/errors.md#detail-codes). The error never holds the value:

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
| `Decimal` | a `Decimal` or an `int` that fits its [digits and places](#decimal-digits-and-places) | a `float`, text, a value that would be rounded |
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

!!! note "Three limits only the database knows"
    Bast's check gives the same answer everywhere, but these values pass it and one database then refuses them. The
    answer is still `InvalidInput`, without the field's name.

    - **SQL Server counts an emoji as two characters.** There, `max_length=20` holds 20 letters but only 10 emoji.
    - **MySQL and MariaDB hold 65,535 bytes in a `str` with no `max_length`.** The other databases hold far more.
    - **MySQL and MariaDB hold a `float` in 32 bits.** One beyond about 3.4e38 is refused, and only about 7 digits are
      kept. Use a `Decimal` for a number that must come back exactly.

### Field options

Use `field(...)` when a plain default is not enough:

```python
from typing import Literal

from bast import Model, field


class Tag(Model):
    label: str = field(max_length=64, unique=True)
    colour: Literal["red", "green", "blue"] = field(default="blue", index=True)
    secret_hash: str | None = field(default=None, hidden=True)
```

| Option | Effect |
|---|---|
| `default=` | The value when none is given. A mutable default (a dict) is copied for each row; a callable, such as `uuid4`, is called for each row |
| `max_length=` | The longest text a `str` may hold, enforced on input and in the column |
| `max_digits=`, `decimal_places=` | A `Decimal`'s digits in all and after the point, enforced on input and in the column (default 18 and 2). See [Decimal digits and places](#decimal-digits-and-places) |
| `unique=True` | No two rows share the value. With `organizations` on, the rule is per organization, except for a [public id](#public-ids), which is unique across the whole table |
| `index=True` | Adds a database index, for fields you filter or sort on |
| `read_only=True` | Returned in output, but never accepted as client input (sending it is a `422`). A hidden field is read-only unless you set `read_only=False` |
| `hidden=True` | Never returned, never usable as a list filter, redacted from audit records ([`audit`](features/audit.md)), and kept out of job envelopes in clear (a job that takes one has it [encrypted](features/jobs.md#secret-inputs), so it needs `APP_KEY`), but usable in code. A hidden field is also read-only: the generated create and update refuse it (a `422` on REST, an unknown argument on GraphQL, and no property in an MCP tool's input schema), so a client cannot overwrite a hash or secret. For a value the client sends but must never read back, such as a PIN, write `hidden=True, read_only=False`: that makes the field writable on both create and update, so use it only when every caller allowed to update may also replace the value. A hidden field can never be [searched](features/search.md#declaring-what-is-searched); hiding one that was, run `panther search:reindex`, or its old text stays searchable |
| `requires="feature"` | The field only exists when that feature is on |
| `on_delete=` | On a belongs-to: what deleting the target does to the rows that point at it. See [When the target is deleted](#when-the-target-is-deleted-on_delete) |

**A hidden field needs a default or `| None` when the model exposes `create`.** A hidden field is
read-only, and clients cannot send a read-only field, so create would have nothing to fill it with.
Without one, the app refuses to start with a `ConfigurationError` that names the field. Give it a
default or `| None`, or declare it `read_only=False` if clients should send it. `read_only=False` makes the field writable on
both create and update, so use it only when every caller allowed to update may also replace the secret.

**A unique or indexed `str` needs `max_length`.** This holds on every database, because MySQL limits
the length of a key. Without it, the app refuses to start:

```text
ConfigurationError: Tag.label: a unique or indexed str field needs a length: add max_length
```

The longest allowed is 768 characters, or 766 for a `unique` field on a model that belongs to an
organization. See [A unique or indexed string needs
`max_length`](features/database.md#a-unique-or-indexed-string-needs-max_length).

### Names you cannot use

`id`, `created_at`, `updated_at` and `organization_id` are Bast's. So is any name `Model` already
has, such as `save`, `delete`, `query` or `where`. You may *annotate* a generated column to help
your type checker, for example `notebook_id: int` next to `notebook: Notebook`, as long as the type
matches. A model cannot subclass another model; to share fields, use an
[abstract model](#sharing-fields-abstract-models).

### Table names and `class Meta`

The table is the class name in `snake_case`, made plural. `Note` becomes `notes`, `OrderItem`
becomes `order_items`, and `Category` becomes `categories`. `class Meta` changes that and more:

| Option | Meaning |
|---|---|
| `expose` | Which operations to serve over the API: any of `list`, `get`, `create`, `update`, `delete`. Default: none |
| `tools` | Which of the `expose`d operations are also offered as tools to AI agents over MCP (see [mcp](features/mcp.md)). A subset of `expose`: naming an operation that is not exposed is a configuration error. Default: none |
| `subscriptions` | `True`, or a list of `created`, `updated` and `deleted`: the changes clients may subscribe to over GraphQL, with the `realtime` feature (`orderCreated`, `orderUpdated(id)`, `orderDeleted(id)`). Needs `list` and `get` in `expose`. See [GraphQL subscriptions](features/graphql-subscriptions.md). Default: none |
| `search` | What the `search` feature searches, filters and counts: `{"text": {"title": 3, "body": 1}, "filters": [...], "facets": [...]}`. See [Search](features/search.md#declaring-what-is-searched). Default: not searchable |
| `public_id` | The name of a field that clients name the record by instead of its integer `id`: see [Public ids](#public-ids). Default: none, or the app-wide `public_ids` |
| `plural` | The plural used in URLs, action names and policy names (default: the class name in `snake_case`, made plural) |
| `table` | The table name (default: `plural`). Changing only `table` keeps URLs and policy names as they were |
| `global_model` | `True` to skip `organization_id`: one shared table for every organization |
| `requires` | Features the model needs; without them it does not exist |
| `excluded_by` | Features that remove the model |
| `indexes` | Extra indexes: composite, unique, partial (`where`) and over `lower(...)`, as `Index(...)`. On a tenant model `organization_id` comes first. See [Indexes, checks and triggers](features/database.md#indexes-checks-and-triggers) |
| `checks` | CHECK constraints, as `Check(sql, name=...)`: rules every row must meet, kept by the database |
| `triggers` | Triggers, as `Trigger(name, create=..., drop=...)`: raw DDL that migrations create once and never drop |
| `external` | Names of indexes, constraints and triggers on the table that you made by hand in a migration: autogenerate leaves them alone |

## Sharing fields: abstract models

Models that repeat the same fields can inherit them from an **abstract model**: a class declared with
`abstract=True`. It holds fields, relations and `Meta` defaults. It has no table and no API of its own.
Every concrete model that subclasses it is its own table with all of those columns.

```python
import uuid

from bast import Model, field


class Staff(Model):
    name: str = field(max_length=50)

    class Meta:
        global_model = True


class SoftDeleteBase(Model, abstract=True):
    uid: uuid.UUID = field(unique=True, default=uuid.uuid4, read_only=True)
    is_deleted: bool = False
    is_test: bool = False


class TenantBase(SoftDeleteBase, abstract=True):
    organization_id: int  # typing only: Bast generates this column


class AuditStamps(Model, abstract=True):
    created_by: Staff | None
    updated_by: Staff | None


class Product(TenantBase, AuditStamps):
    name: str = field(max_length=100)
```

`Product` has these columns: `uid`, `is_deleted`, `is_test`, `created_by_id`, `updated_by_id` and `name`, plus the
columns every model gets. Inherited fields come first, in the order Python's dataclasses use: along the bases from
the last to the first, so here the stamps come before the fields of `SoftDeleteBase` (`TenantBase` adds only a typing
annotation), and then the class's own
fields. Each child has its own columns: two models that share a base share no table and no row.

An abstract model is checked when you declare it, so a mistake is reported on the base. It is not
registered, is on no door, and cannot be used as a model: `Base.query()`, `Base()` and `Base.output_model()`
raise `ConfigurationError: SoftDeleteBase is an abstract model: it has no table; declare a concrete
subclass`. A relation that points at an abstract model, `HasMany` included, is refused: point it at a concrete one.

### The rules

- **Subclassing a concrete model is refused.** An abstract base may extend other abstract bases, and a
  concrete model may use several.
- **A plain mixin cannot declare fields.** A class that is not a `Model` and has annotated fields would
  have them silently dropped, so Bast refuses it: `Product: mixin Stamps declares field(s) created_by, which
  would not become columns: declare it as class Stamps(Model, abstract=True)`. A mixin with only
  methods, private names or `ClassVar`s is fine. A `Meta` on a plain mixin is refused too, because it would
  not be read: declare the mixin as an abstract model instead.
- **A field is declared once.** Declaring an inherited field again, with the same type and options, is
  allowed. A different type or option is refused: `Product.uid: declared differently by SoftDeleteBase
  and Product; a field is declared once`. There is no overriding.
- **Bast's own names stay Bast's.** `id`, `created_at` and `updated_at` cannot be declared on a base, and
  `organization_id` only as the typing annotation shown above. A global model cannot inherit it:
  `Country.organization_id (inherited from TenantBase): only a tenant model has organization_id`. A global
  abstract base cannot declare it at all. A message about an inherited field names the base it came from.

### `Meta` on an abstract model

Each `Meta` option is inherited on its own, and the nearest class that sets it wins, the model's own
`Meta` first. So a base can set `global_model`, `expose`, `tools`, `requires`, `excluded_by`, `cached`,
`subscriptions`, `search` and `public_id` once for every child, and a child changes only what it names.
An option Bast does not know is refused.

!!! warning
    `global_model` is inherited like any option. A base that sets `global_model = True` makes every child
    global: no `organization_id`, and rows shared across organizations. That includes multiple inheritance.
    A child that mixes in such a base and should stay a tenant model sets `global_model = False` in its own
    `Meta`.

- `table` and `plural` are per model. On an abstract `Meta` they are refused, because two children would
  share a table: `SoftDeleteBase.Meta.table: a table name is per model; set it on each concrete model`.
- `indexes` and `checks` **add up**, base first: a child cannot drop a constraint its base promises. Their
  names are made per table (`ck_products_rate_positive`, `ix_products_organization_id_rate`), so
  siblings never collide. Two checks that end up with one name are refused. An abstract base's indexes,
  checks and `search` can name only fields the base itself has.
- An `Index` with an explicit `name=`, `triggers` and `external` name objects on one table, so they are
  refused on an abstract `Meta`. Set them on each concrete model.

### Relations on a base

A belongs-to on an abstract base, like `created_by: Staff | None` above, gives each concrete child its own
`created_by_id` column and foreign key. A `HasMany` on a base is resolved for each child, and each child
needs its own back-reference.

### Public ids

A public id declared on a base is inherited like any field: declare
`uid: UUID = field(unique=True, default=uuid.uuid4, read_only=True)` and, to name it for every child,
`Meta.public_id = "uid"` on the same base. With the app-wide `public_ids="uid"`, Bast uses the inherited
`uid` instead of generating one. Other unique fields of a tenant model are unique per organization,
but a public id is unique across the whole table; see [Public ids](#public-ids).

## Adding fields to Bast's own models

`User` (the [`auth`](features/auth.md) feature), `Organization`, `Membership` and `Invitation` (the
[`organizations`](features/organizations.md) feature) are Bast's models, and you cannot subclass them. You can
add columns to their tables: declare the fields on an abstract model, and attach it with
`Bast(model_extensions=...)`.

```python
# models/accounts.py
from datetime import datetime

from bast import Check, Model, field
from bast.auth.models import User


class AccountFields(Model, abstract=True):
    is_test: bool = False
    phone_number: str | None = field(default=None, max_length=32)


class OrganizationFields(Model, abstract=True):
    created_by: User | None = field(on_delete="set_null")
    seats: int = 5

    class Meta:
        checks = [Check("seats >= 1", name="seats_positive")]


class MembershipFields(Model, abstract=True):
    all_projects: bool = True
    last_active_at: datetime | None = None
```

<!-- skip: next "needs the project's models, policies and actions packages" -->
```python
# app.py
from bast import Bast
from bast.auth.models import User
from bast.organizations.models import Membership, Organization
from models.accounts import AccountFields, MembershipFields, OrganizationFields

app = Bast(
    modules=["models", "policies", "actions"],
    model_extensions={User: AccountFields, Organization: OrganizationFields, Membership: MembershipFields},
)
```

The `users` table now has `is_test` and `phone_number`, `organizations` has `created_by_id` and
`seats`, and `memberships` has `all_projects` and `last_active_at`. Run `panther migration:create`
to add them.

`Invitation` takes an extension the same way, for what your app records about an invitation before it is
accepted:

```python
from bast import Model, field


class InvitationFields(Model, abstract=True):
    all_projects: bool = True
    note: str | None = field(default=None, hidden=True, max_length=200)
```

Attach it with `model_extensions={..., Invitation: InvitationFields}`, `Invitation` imported from
`bast.organizations.models`. `invite_member` saves each new invitation with these defaults; set the fields in your
own action afterwards. To link an invitation to many records (the projects the new member will work on), see
[Linking to an organization's records](#linking-to-an-organizations-records).

A value of `model_extensions` can also be a tuple or list of abstract models: their fields come after the
model's own, in that order.

There is no `config/app.py` setting for this: that file is read before your models are imported. Pass the
argument to `Bast()`; `panther run` and the migrations load that app, so both see it.

### Rules for extension fields

- **The keys are `User`, `Organization`, `Membership` and `Invitation` themselves**, imported from
  `bast.auth.models` and `bast.organizations.models`. Any other key is refused. `User` needs the `auth` feature,
  `Organization`, `Membership` and `Invitation` need `organizations`, and all of them need `database`:
  `model_extensions: User needs the 'auth' feature, which is off`.
- **A value is an abstract model** (`class X(Model, abstract=True)`). A concrete model, a plain class, or one
  model attached twice to the same key is refused.
- **An extension adds new names only.** A name the model already has (a field, a relation, a `<relation>_id`
  column), or that another of its extensions already added, is refused, even when declared the same way:
  `User.email (from AccountFields): User already has email; an extension adds new fields only`.
- **Every field is nullable or has a default.** Bast creates these rows itself, and knows nothing of your
  fields: `register` (a user, and with `organizations` an organization and a membership), `accept_invitation`
  (a user, and a membership), `invite_member` (an invitation), `panther users:grant` (a membership) and the test
  seed `client.users.create`. A
  `NOT NULL` field without a default, such as `phone: str`, is refused, and so is a belongs-to without `| None`:
  `User.phone (from AccountFields): an extension field must be nullable or have a default, because Bast creates
  User rows itself`.
- **`Meta` holds only `indexes` and `checks`.** They are added after the model's own, and their names are made
  from its table (`ck_organizations_seats_positive`). Any other option belongs to the model:
  `AccountFields.Meta.expose: an extension can set only indexes and checks; User owns expose`.
- **A check names only your fields.** A check on one of the model's own columns would refuse rows Bast's own
  actions write, so it is refused: `OnlyActive.Meta.checks: the check only_active names status, a column of
  Membership that Bast writes; an extension check may name only extension fields`. The model's public id
  column counts as its own. The check is best effort: its SQL is read word by word, outside quoted strings
  (with and without backslash escapes), so `status` in `tier <> 'status'` is fine, but a function or keyword
  spelled like one of the model's columns is refused too, and SQL it cannot read as words is not checked.
- **No `organization_id`.** `User` and `Organization` are shared by every organization, and `Membership` and
  `Invitation` already have one, so it is refused.
- **A belongs-to can point at a global model or another of Bast's models** (`created_by: User | None` above),
  but not at a model whose rows belong to one organization: a tenant model, or a global model with an
  `organization_id` or a belongs-to `Organization` (`Membership`, `ApiKey`, `Invitation`, or one of yours). See
  [Linking to an organization's records](#linking-to-an-organizations-records). The check looks only at the
  target's own declaration: a direct `organization_id` or belongs-to `Organization`. A target that reaches one
  organization only through another model (a global `Badge` with `membership: Membership`, say) is not refused, so
  check such links yourself.
- **No `on_delete="cascade"`.** Deleting one row it points at would delete rows of these tables, which every
  organization shares: `Organization.created_by (from OrganizationFields):
  on_delete='cascade' is refused: deleting one User would delete Organization rows, which every organization
  shares; use on_delete='set_null' or on_delete='restrict'`. Use `set_null` or `restrict`.
- **A plain `<name>_id: int` column is not checked.** It is a number with no foreign key, so none of the
  belongs-to rules above apply to it, and nothing keeps it pointing at a row.

### Defaults and migrations

`panther migration:create` adds the columns to the existing tables. A `NOT NULL` field whose default is a
constant also gets that value as its database default, so the migration fills the rows already there: every
existing user gets `is_test` false. That holds for a `bool`, an `int`, a `str` with `max_length` and a `Literal`, and for an enum member
whose value is an `int` or a `str` (`kind: str = field(default=Kind.RETAIL, max_length=16)`).

The other defaults are not written to the database: a `str` with no `max_length` (a `TEXT` column, on which
MySQL and MariaDB refuse a default), a factory such as `uuid4`, a `Decimal`, a `float`, a date and JSON. Bast
still fills them on the rows it creates. But adding such a `NOT NULL` column to a table that has rows fails, so
the migration needs a data step: add the column nullable, fill it, then make it `NOT NULL`. The last step goes
through `batch_alter_table`, because SQLite cannot change a column in place; the other databases run it as a
plain `ALTER`.

```python
# migrations/versions/..._add_organization_notes.py, edited by hand
import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column("organizations", sa.Column("notes", sa.Text(), nullable=True))
    op.execute("UPDATE organizations SET notes = ''")
    with op.batch_alter_table("organizations") as batch:
        batch.alter_column("notes", existing_type=sa.Text(), nullable=False)
```

`panther migration:create` warns when the revision adds such a column with nothing to fill the rows already
there: `WARNING: existing rows need a value for column organizations.notes: give it a database default or fill
it in the revision`. Every project gets it, whatever its `migrations/env.py`.

Changing an extension's constant default later writes no migration: autogenerate does not compare database
defaults. Change the column's database default by hand in a revision
(`op.alter_column("users", "is_test", server_default="1")`), or leave it: Bast fills the new default on the rows
it creates either way.

If a `User` extension links to `Organization` and an `Organization` extension links to `User` (as
`created_by` above does), the two tables point at each other. A migration that creates both tables (a new
project's first) then has a foreign-key cycle, and SQLAlchemy warns that it cannot sort them. Move one of the two
foreign keys out of its `create_table` into an `op.create_foreign_key` after both tables by hand (what
`use_alter=True` does), or add one of the links in a later migration. Adding the links to tables that already
exist has no cycle: each is its own `add_column` and foreign key.

**Turning `organizations` on later.** [`panther organizations:backfill`](features/organizations.md) writes the migration that inserts the
first organization and a membership for every user. A `NOT NULL` extension field of `Organization` or
`Membership` with no database default gets its Python default in those rows, written into the migration as a
constant: a `bool`, an `int`, a `float`, a `str`, None or an enum member's value. Any other default (a factory, a
`Decimal`, a date, JSON) is refused when the migration is written:
`Membership.token (from MembershipFields): the backfill inserts Membership rows and must write this NOT NULL
field's default as a constant; give it a constant default the database can store, or make it nullable`.

Taking an extension or a field away drops its column at the next `migration:create`, with the usual warning.

### Reading the fields

The fields are fields of the model, in code and on every door:

- **As attributes.** `user.is_test` works on any loaded `User`. Your type checker does not know about it, so
  write `cast(AccountFields, user).is_test` for pyright.
- **In queries.** `User.query().where(is_test=True)`, `order_by("seats")` and the rest take them
  like any field. `User`, `Organization`, `Membership` and `Invitation` are global models, so their queries
  are not scoped to the caller's organization: an action must filter by `ctx.organization_id` itself, as below.
- **In your actions' outputs.** An action that returns a `User`, a `Membership`, an `Invitation` or a list of them shows the
  fields on REST, GraphQL and MCP. A field declared `hidden=True` is never shown.

```python
from typing import cast

from bast import Action, Actor, Context, policy
from bast.auth.models import User
from bast.organizations.models import Membership


@policy("users.test_accounts")
def see_test_accounts(actor: Actor, record: object | None = None) -> bool:
    return actor.has_role("owner")


class TestAccounts(Action):
    """The members of the caller's organization marked as test accounts, oldest first."""

    policy = "users.test_accounts"
    mutates = False

    async def handle(self, ctx: Context) -> list[User]:
        members = await Membership.where(organization_id=ctx.organization_id).get()
        member_ids = [member.user_id for member in members]
        return await User.query().where(id__in=member_ids, is_test=True).order_by("id").get()


def is_test_account(user: User) -> bool:
    return cast(AccountFields, user).is_test
```

Bast's own outputs keep their shape: `list_members`, what `invite_member` answers, the tokens `register` and `login` answer, and the API-key
listings show none of your fields. Loading your fields with the caller (`ctx.user`, `ctx.membership`), and a
`membership_check` that receives the `Membership`, come in a later release. Until then, load the row in your
action: `await User.find_or_fail(int(ctx.actor.id))`.

### Linking to an organization's records

Bast has no many-to-many relation. To link a membership to many records of its organization (the projects a
member may work on, say), declare a tenant model with two belongs-tos and a unique pair. Put the "all of them"
switch on the `Membership` extension: `all_projects` above.

```python
from bast import Index, Model, field
from bast.organizations.models import Membership


class Project(Model):
    name: str = field(max_length=100)


class MemberProject(Model):
    membership: Membership | None = field(on_delete="set_null")
    project: Project

    class Meta:
        indexes = [Index("membership_id", "project_id", unique=True, name="uq_member_projects_pair")]
```

`MemberProject` is a tenant model, so Bast scopes it to the caller's organization like any other, and
puts `organization_id` first in the index. `name=` is optional: a generated name is `uq_<table>_<columns>`, and
one over 63 characters is refused, so a long one needs a name. A tenant model may point at `Membership`, which
is global. Make that link `| None` with `on_delete="set_null"`: `remove_member` deletes the membership, and a
link that must point at a row (the default, which refuses the delete) would make the removal fail on the
databases that enforce foreign keys. With
`set_null` the link is emptied instead, on every database (Bast runs the action where the database does not).
A tenant model cannot `cascade` to a global model. An action reads it like this:

```python
from typing import cast

from bast import Action, Actor, Context, policy
from bast.errors import PolicyDenied


@policy("projects.open")
def open_project(actor: Actor, record: object | None = None) -> bool:
    return actor.type == "user"


class OpenProject(Action):
    """Open a project the caller may work on."""

    policy = "projects.open"
    mutates = False

    async def handle(self, ctx: Context, project: Project) -> Project:
        assert ctx.actor.id is not None
        member = await Membership.where(user_id=int(ctx.actor.id), organization_id=ctx.organization_id).first_or_fail()
        if cast(MembershipFields, member).all_projects:
            return project
        if await MemberProject.where(membership_id=member.id, project_id=project.id).count() == 0:
            raise PolicyDenied("You do not work on this project")
        return project
```

An invitation links the same way, so the projects are chosen when the member is invited. Removing a member
cancels the unaccepted invitations sent to them or by them, and suspending one cancels those they sent: the rows
stay, with `cancelled_at` set, and so do their links. `set_null` is for when an invitation row is deleted, by
code of yours or with its organization.

```python
from bast import Index, Model, field
from bast.organizations.models import Invitation


class InvitationProject(Model):
    invitation: Invitation | None = field(on_delete="set_null")
    project: Project

    class Meta:
        indexes = [Index("invitation_id", "project_id", unique=True, name="uq_invitation_projects_pair")]
```

**A link stays inside its organization.** `Membership` and `Invitation` are global models, but each row belongs
to one organization (its `organization_id`). When a tenant row such as a `MemberProject` or an
`InvitationProject` is saved, Bast checks that the membership or invitation it points at is of the row's own
organization, the caller's. A link to another organization's membership or invitation is refused as if that
row did not exist: `InvalidInput`, `invitation_id: no Invitation with id 7`, and nothing is written.

- **When it runs:** when the row is created and whenever the link changes, on `save()` and on any other flush of
  the session, whether you set the id or assign the record. A record you build in the same save
  (`InvitationProject(invitation=Invitation(...))`) must be of the caller's organization too. It costs one
  indexed read per link written.
- **What it covers:** any global model of yours that declares an `organization_id` or a belongs-to
  `Organization` (whatever its name: `home: Organization` is checked by `home_id`), not only Bast's. A row whose
  organization is NULL (a record every organization shares) is no row of the caller's organization, so a tenant
  row cannot link to it.
- **What it does not cover:** a global row's own links (it belongs to no organization to compare); a target
  moved to another organization after the link was written (nothing re-checks the link; Bast's own actions never
  move a membership or an invitation); and, like the tenant scope itself, what does not go through Bast's model
  API: raw SQL and statements you build on the session write what you give them (see
  [Limitations](limitations.md)).

The other direction, a `project: Project | None` on the `Membership` extension, is refused when the app
starts. `Membership` is shared by every organization, so nothing would keep the link inside one: a membership of
Acme could point at another organization's project. Bast says so, and points here:

```text
ConfigurationError: Membership.project (from MembershipFields): Project belongs to one organization, and
Membership is shared by all of them, so nothing would keep this link inside one organization. Link them the
other way: a tenant model with membership: Membership and project: Project (see "Linking to an
organization's records" in docs/models.md)
```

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

| Declare | You get |
|---|---|
| `notebook: Notebook` on `Note` | a `notebook_id` column (indexed, foreign key); `notebook_id` in input and output |
| `notebook: "Notebook \| None"` | the same, nullable: a note may have no notebook |
| `notes: HasMany["Note"]` on `Notebook` | a way to load a notebook's notes; the target must have exactly one field pointing back |

Relations **never load on their own**. Reading `note.notebook` without loading it raises
`RelationNotLoaded`, so a loop can never fire one query per row behind your back. Load a relation
when you need it:

```python
notebook = await note.related("notebook")   # one Notebook
notes = await notebook.related("notes")     # a list of Note, ordered by id: at most MAX_PAGE_SIZE (100)
```

In GraphQL, relation fields (`notebook { name }`, `notes { title }`) are available when the target
model is itself exposed with `get` or `list`. Relations are loaded in batches, so selecting one on
every item of a list does not cost a query per item. One request may resolve at most
`GRAPHQL_MAX_RELATION_LOADS` relation fields (default 2000).

`related()` on a has-many returns at most `MAX_PAGE_SIZE` rows (100 by default) and does not
say when there are more. For a relation that can grow large, page through it with a query instead:
`await Note.where(notebook_id=notebook.id).paginate(first=100, after=cursor)`.

Many-to-many relations have no special syntax. Use a join model with two belongs-to fields, for
example `NoteTag` with `note: Note` and `tag: Tag`.

### When the target is deleted: `on_delete`

By default a belongs-to's foreign key has no `ON DELETE` clause, so the database treats it as `NO ACTION`.
Deleting a record that other rows still point at is refused with `InvalidInput`: "This Clerk is still
referenced by other records", a `422` on REST. Give the belongs-to `on_delete=` to choose what happens instead:

| `on_delete=` | Deleting the target |
|---|---|
| not set | Refused while a row points at it, as before |
| `"set_null"` | Keeps each row that points at it, and sets its reference to null. The relation must be optional (`Clerk \| None`) |
| `"cascade"` | Deletes each row that points at it. Their own references act in turn: a `cascade` deletes further down, a `set_null` nulls |
| `"restrict"` | Refused while a row points at it, the same as not set |

```python
from bast import Model, field


class Clerk(Model):
    name: str = field(max_length=50)

    class Meta:
        global_model = True


class Ledger(Model):
    name: str = field(max_length=50)
    created_by: Clerk | None = field(on_delete="set_null")


class Entry(Model):
    memo: str = field(max_length=100)
    ledger: Ledger = field(on_delete="cascade")
    approved_by: Clerk | None = field(on_delete="restrict")
```

Deleting a clerk clears `created_by_id` on their ledgers and keeps the ledgers, unless the clerk approved an
entry: then the delete is refused. Deleting a ledger deletes its entries. A delete is one transaction, so when any
part of it is refused, nothing changes.

The option is checked when the class is declared. These stop the app with a `ConfigurationError` that names the
field:

- `"set_null"` on a relation that is not optional. The message says to annotate it `Clerk | None`.
- A value other than the three above.
- `on_delete` on a plain field. It is for a belongs-to only.
- `"cascade"` on a tenant model's relation to a [global model](architecture/tenant-isolation.md#global-models), with the `organizations`
  feature on. Deleting the global record would delete every organization's rows that point at it. Use
  `"set_null"` or `"restrict"` instead.

**A global target reaches every organization.** The action ignores organizations: it acts on every row that
points at the deleted record. For a tenant target those rows can only be in its own organization. For a global
target such as a user, `set_null` clears the reference in every organization's rows, whoever deletes. So the
global model's delete policy is a permission over other organizations' rows too, and their audit logs record
nothing of it.

**Who runs the action.** Through Bast (`record.delete()` and the generated delete on every door) the result is
the same on every database, but for the two shapes below. Who does the work differs:

| Database | Runs the action | The foreign key in the schema |
|---|---|---|
| PostgreSQL, MySQL, MariaDB | The database | `ON DELETE SET NULL`, `CASCADE` or `RESTRICT` |
| SQLite | Bast, in the delete's flush, refusals included | The clause is stored, but does nothing: Bast does not turn on SQLite's foreign keys |
| SQL Server | Bast, in the delete's flush | `NO ACTION`, with no clause, on every foreign key. SQL Server refuses two `SET NULL` or `CASCADE` keys from one table to the same table, and a self-reference with one |
| Oracle (best effort) | The database | `RESTRICT` is left out: Oracle has no such clause, and its default refuses the same way |

What that means for you:

- **On SQLite, Bast refuses the delete itself.** At the end of the delete's flush it looks for a row that still
  points at a deleted one, through a relation with `restrict` or no `on_delete`, or a tenant model's
  `organization_id`: one query per such foreign key (per 1,000 deleted rows), and none for a model nothing points at.
  Rows a `cascade` deletes get the same queries, right after they are deleted. If it finds one, the whole flush is undone. Only deletes through Bast are checked: a raw SQL delete, and a save
  that points at a row that does not exist, still go through on SQLite.
- **Two shapes under a `cascade` differ by database.**
    - *Two cascaded rows, one pointing at the other.* Deleting a project deletes its lists and its cards, and a card
      also points at a list with `restrict` or no `on_delete`. PostgreSQL deletes them all. On the others the order
      matters: the delete is refused when the list goes before the card. SQL Server deletes in the alphabetical order of
      the models' names, and SQLite follows SQL Server. MySQL and MariaDB choose the order themselves; in Bast's tests
      they refused this shape too. So an app on PostgreSQL can see SQLite refuse a delete that PostgreSQL allows. To get
      one answer everywhere, delete the cards first, or give the card's relation to its list `on_delete="cascade"` or
      `"set_null"`.
    - *A cascaded row that points at itself* with `restrict` or no `on_delete`. PostgreSQL, SQL Server and SQLite delete
      it. MySQL and MariaDB refuse.
- **Deleting several records in one flush** (`ctx.session.delete(...)` on each) can also differ. PostgreSQL
  refuses as soon as a record goes before a row that points at it; SQLite looks at the end, when both are gone, and lets
  it through. This happens when nothing tells SQLAlchemy which goes first, as with an organization and a tenant row of
  it, and when the row would only have gone later, through another record's `cascade`. Delete the rows first, each with
  `delete()`.
- **A raw SQL delete on SQL Server is refused** while rows point at the target. Only Bast's own delete runs the
  action there, and the key is `NO ACTION`. On PostgreSQL, MySQL and MariaDB the database runs the action for
  raw SQL too.
- **The rows the action changes get no events.** A row it nulls or deletes gets no audit entry, no realtime or
  subscription event and no search-index update. Only the deleted record gets its usual ones, as when the
  database runs the action itself. The [cache](features/cache.md) is the exception: deleting the record also
  invalidates the tags of the models the action changes (across organizations for a global target). If the child model is [searchable](features/search.md), its index keeps the
  old entries until `panther search:reindex`.
- **A child already loaded follows the database.** Once the delete's flush succeeds, a child in the session
  (loaded, or new in that flush) whose `set_null` reference was the deleted record reads `None`. After a
  `cascade`, a child in the session is taken out of it: changing it and saving it raises `NotFound` ("A record
  this save writes no longer exists"). A refused delete changes nothing in the session. On PostgreSQL, MySQL
  and MariaDB, where the database runs the action, Bast reaches only the direct children and the descendants
  it finds through instances in the session: a loaded grandchild under a child that is not loaded keeps its
  old state until it is read again. On SQLite and SQL Server Bast reaches every row the action changed.
- **Some of Bast's own deletes do not run the action.** Revoking an API key, signing out of a browser session, deleting
  the MCP tokens of a removed member or a soft-deleted user, and clearing out expired tokens, browser sessions and old
  log entries delete with a statement, not through a model's `delete()`. So an
  `on_delete` that points at those models is the database's alone: on PostgreSQL, MySQL and MariaDB it runs, on
  SQLite nothing happens and nothing is refused, and on SQL Server the delete is refused. Test it on the database
  you deploy to. Deleting the membership of a removed member is not one of them: a row that points at
  the membership has its action run, or refuses the removal, on every database.

**Changing `on_delete` later** is a schema change: run `panther migration:create` and `panther migration:run`.
The migration drops the foreign key and creates it again with the new clause (on SQLite, through a table
rebuild). Two changes write no migration, because the key in the database stays the same:

- On MySQL and MariaDB, a change between the default and `"restrict"`. InnoDB reports both the same way, and
  they act the same.
- On SQL Server, any change. Its key stays `NO ACTION`, and Bast runs the action.

So write the revisions for an `on_delete` change against a database that holds the clause (PostgreSQL, MySQL,
MariaDB or SQLite). A revision written on SQL Server leaves the change out, and the other databases then keep
their old key. If you write revisions only on SQL Server, add the change by hand: `op.drop_constraint` and
`op.create_foreign_key(..., ondelete="SET NULL")`. SQL Server runs that revision too: there Bast leaves the
clause out of every foreign key.

**On SQL Server, no foreign key keeps an `ON DELETE` clause**, the app's own included. Bast leaves it out of
every key it compiles there: in the tables it creates, in a revision's `op.create_table` and
`op.create_foreign_key`, and in a plain table you declare yourself. A cascade you write by hand is `NO ACTION`
on SQL Server: deleting the parent is refused while rows point at it, and nothing is deleted with it. Bast runs
the action in the flush only for a belongs-to that declares `on_delete`. This is what lets every revision
replay on a fresh SQL Server database, whatever the models declare today: a revision written when two stamps had
`set_null` would otherwise be refused there (error 1785) once the models dropped it. To delete the children of
your own key on SQL Server, declare the relation as a belongs-to with `on_delete="cascade"`, or delete them
before the parent.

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

Each method returns a new query, so you can build one up in steps. Filters in one `where` (and in
chained `where`s) are combined with AND. These lookups are available:

| Filter | Means |
|---|---|
| `title="Plan"` | equals; `title=None` means `IS NULL` |
| `id__in=[1, 2, 3]` | one of |
| `created_at__gt=...`, `__gte`, `__lt`, `__lte` | comparisons |
| `title__contains="plan"` | substring, **case-insensitive** (on SQLite, for ASCII letters only); `%`, `_` and `[` are matched literally |
| `due__isnull=True` | `IS NULL` / `IS NOT NULL` |

`order_by("-updated_at", "title")` sorts in descending order when the name starts with `-`. Empty
values sort last either way, and `id` is always the final tie-breaker, so pages are stable.
`get()` returns all matching rows; there is no `all()`.

A save that breaks a database rule, such as a duplicate unique value, becomes `422 validation_error`.

### OR: `bast.Q`

To match either of two filters, put each in a `bast.Q` and join them with `|`. `&` joins with AND, and
parentheses group:

<!-- skip: next "inside an action: needs a built app and the notes database" -->
```python
from bast import Q

matches = await Note.where(Q(title__contains=text) | Q(body__contains=text)).get()
recent = await Note.where((Q(pinned=True) & Q(notebook_id=1)) | Q(title="Inbox"), notebook_id__isnull=False).get()
```

A `Q` takes the same filters as `where`. Several filters in one `Q` are joined with AND. Pass a `Q` to `where`
next to its keyword filters, which are joined with AND as usual. A `Q` is checked when it reaches `where`: an
unknown field or a bad value is `InvalidInput`, as for a keyword filter. There is no NOT. A `Q` with no filters
is a `ConfigurationError`.

The OR stays inside the query's scope. The organization filter and the actor's [scopes](policies.md#scopes)
still wrap it, so `Q(a) | Q(b)` never returns a row of another organization or one a scope hides. `count()`,
`paginate()` and `aggregate()` take a `Q` too.

### Numbered pages: `page()` and `Meta.pagination`

Bast has two ways to page a list. **Cursor pages** (`paginate(first, after)`, the default for a generated list)
continue from the last row a client saw. **Numbered pages** (`page(number, size)`) jump to page *n* and say how many
rows there are in all, for screens that show "page 3 of 12".

<!-- skip: next "inside an action: needs a built app and the notes database" -->
```python
page = await Note.where(pinned=False).order_by("-updated_at").page(number=2, size=25)
page.items          # rows 26 to 50, in the query's order (id last, so pages are stable)
page.total_count    # every matching row, not just this page's
page.page, page.page_size, page.has_next_page
```

`page()` returns a `bast.OffsetPage`. `number` starts at 1 and `size` defaults to `DEFAULT_PAGE_SIZE` (25, or `MAX_PAGE_SIZE` if that is lower).
A `number` or `size` below 1 is `InvalidInput` (`must_be_positive`, under `page` or `page_size`), and so is a
`size` over `MAX_PAGE_SIZE` (100, `above_maximum`). The size is refused rather than capped, because a client works
out its page numbers from the size it asked for. A page after the last one is not an error: it has no items and
the real `total_count`. A `limit` or `offset` already on the query is ignored, as `paginate()` ignores `limit`.

The total and the page are both scoped the way `get()` is. The organization filter, the actor's
[scopes](policies.md#scopes) and the soft-delete filter apply to the count as well as to the rows, so a total never
counts a row the caller could not read. `offset(n)` on its own skips `n` rows of `get()`, `first()` and
`count()`; `update()` and `aggregate()` refuse a query with an offset. Unlike `page()`, it does not stop at the
last row: an offset a client chooses can make the database read up to that many rows, so take the position from
a client through `page()`, or bound it yourself.

To have a model's generated `list` page by number, set `Meta.pagination`:

<!-- skip: next "declares a model: shown, not run" -->
```python
class Note(Model):
    title: str

    class Meta:
        expose = ["list", "get"]
        pagination = "offset"     # "cursor" (the default) or "offset"
```

The list then takes `page` and `page_size` in place of `first` and `after`, next to its filters, and answers the
same body on every door:

```json
{"items": [...], "total_count": 60, "page": 2, "page_size": 25, "has_next_page": true}
```

REST takes `GET /api/notes?page=2&page_size=25`, an MCP tool `{"page": 2, "page_size": 25}`, and GraphQL
`notes(page: 2, pageSize: 25) { items { id } totalCount page pageSize hasNextPage }`, typed `NoteOffsetPage`.
`totalCount` is a GraphQL `Int`, so on GraphQL a numbered list needs fewer than 2,147,483,648 matching rows.
A model has one mode, never both. A field named `page` or `page_size` on an offset model is a
`ConfigurationError`, as `first` and `after` are on a cursor model. An action of your own can return an
`OffsetPage[Note]` too, and every door shows it the same way.

#### A page of your own rows: `map`

A list screen often shows something other than the records: a few fields, a name from another table, a computed
value. `map` turns a page of records into a page of your own rows, and keeps the total and the page fields (or the
cursor):

<!-- skip: next "inside an action: needs a built app and the notes database" -->
```python
class NoteRow(BaseModel):
    note_id: int
    title: str
    author: str


class ListNotes(Action):
    """Notes with the names of their authors."""

    policy = "notes.list"
    mutates = False

    async def handle(self, ctx: Context, page: int = 1) -> OffsetPage[NoteRow]:
        found = await Note.query().order_by("-updated_at").page(page, 25)
        author_ids = [int(note.author_id) for note in found.items if note.author_id]
        users = await User.where(id__in=author_ids).get()   # one query for the whole page
        names = {str(user.id): user.name for user in users}
        return found.map(
            lambda note: NoteRow(note_id=note.id, title=note.title, author=names.get(note.author_id or "", "unknown"))
        )
```

`map` calls the function once per item, in order, and returns a new page. The function is a plain one, so load what
the rows need first, in one query, as above: an `async def` function is a `TypeError`. `Page`, the cursor page, has
the same `map`. Every door shows and checks the rows by their class: see
[a page of rows](how-to/rest-and-graphql.md#a-page-of-rows).

**Which to choose.** A numbered page costs more the deeper it is: the database reads and discards every row before
the offset, and the count reads every matching row. Rows added or removed while someone pages shift the pages,
so a row can be shown twice or missed. A cursor page has neither cost nor shift. Use numbered pages for bounded
lists that people browse by page, such as an admin table or a members list. Use cursors for large or
fast-changing lists, feeds, infinite scroll and exports. See [performance](architecture/performance.md#paging).

### Updating many rows at once: `update()`

`update(**values)` sets the values on every row the query matches, in one `UPDATE` statement, and returns how
many rows it changed:

<!-- skip: next "inside an action: needs a built app and the notes database" -->
```python
changed = await Note.where(notebook_id=1).update(pinned=False)        # every note of notebook 1

# A conditional update: only while the condition still holds, so a concurrent change wins.
done = await Note.where(id=note.id, pinned=False).update(title="Archived")
if done == 0:
    ...  # someone pinned it first
```

Because the condition is part of the one statement, a filter on a value that must still hold is a
compare-and-set. Two contexts can't both see the old value and both write: the second matches nothing and
gets 0.

`update()` changes the same rows `get()` would return. On a model that belongs to an organization it applies the
organization filter. It applies the actor's scopes, and leaves out soft-deleted rows unless the query has
`with_deleted()` or `only_deleted()`.

A global model whose rows still belong to an organization through a column gets no organization filter, for
`get()` as for `update()`. Examples are `Membership`, `Invitation`, and a model of yours with a belongs-to
`Organization`. So on such a model `update()` is refused with `ConfigurationError`, naming the model and the
column, unless the query filters that column itself: `Membership.where(organization_id=org_id, user_id=uid)`.
The filter must be `=` or `__in`, and outside any `Q(...) | Q(...)`. This holds in every context, a system
job's too. Queries that read are unchanged, but an action's record parameter of such a model is
[held to the caller's organization](actions.md#records-that-belong-to-an-organization). A model with two belongs-to `Organization` relations is guarded through the
first one declared only.

`update()` also keeps the rules a save keeps:

- It needs a context. A read-only context (an action with `mutates = False`) refuses it with
  `ConfigurationError`.
- A model that belongs to an organization needs one in the context, otherwise `PolicyDenied`, as for a save.
- `updated_at` moves on every changed row. A model with `updated_by` ([`UserStamps`](how-to/soft-delete-and-stamps.md#stamps)) gets
  the acting user, unless the values set it.
- A `<relation>_id` value must name a row in the context's organization, otherwise `InvalidInput`, as for a
  save.
- Each value is checked as [`save()` checks it](#what-save-checks), and refused with the same detail codes.
- A value the database refuses, such as a duplicate unique value, becomes `422 validation_error`.

Pass `update()` values your code chose, never a request body as it came. Like a constructor and `save()`, it
writes `read_only` and `hidden` fields, a public id and the `created_by`/`updated_by` stamps: only the doors
enforce `read_only`.

`update()` refuses some values with `InvalidInput`, naming the field:

| Refused | Why |
|---|---|
| No values, or a name the model has no field for | Nothing, or nothing known, to set |
| `id`, `created_at`, `updated_at`, `organization_id`, and the organization column of a global model whose rows belong to one | Bast sets these. A row never moves to another organization |
| `is_deleted` | Use `soft_delete()` and `restore()`, which run the model's hooks |
| A value its field does not hold: `"5"` for an `int`, text over `max_length`, a `Decimal` that would be rounded, `None` for a required field | Values are written as given, never converted: [the same rules as a save](#what-save-checks) |

These are refused outright with `ConfigurationError`, because one statement can't say which rows it wrote:

| Refused | Instead |
|---|---|
| A [`ChangeLogged`](how-to/change-log.md) model, or an append-only one | Save each record, so each change is recorded |
| A model with realtime `subscriptions` | Save each record, so subscribers see each change |
| A [searchable](features/search.md) model, when the values touch a searched, filter or facet field | Save each record, so its search entry is rewritten. Other fields update as usual |
| A query with `order_by` or `limit` | Narrow it with filters |
| A global model whose rows belong to an organization, when the query doesn't filter that column with `=` or `__in` | Filter that column, which the error names: `where(organization_id=...)` |

Records already loaded in the context read the new values after the update. Changes you made to records but
have not saved yet are written before it. There is no bulk delete: load the rows and delete each one.

### Locking rows: `for_update()`

Two actions that read a row and then write it can race: both read the old value, and the last write wins. To
make them take turns, lock the rows as you read them. `for_update()` is a query step like `where`: `get()`,
`first()`, `first_or_fail()` and `paginate()` then read the rows with a row lock, held until the action's
transaction ends. A second action that locks the same rows waits for the first to commit, and then reads what it
wrote.

<!-- skip: next "inside an action: needs a built app and the notes database" -->
```python
note = await Note.where(id=note_id).for_update().first_or_fail()
note.body += "\n- tea"
await note.save()   # no other action changed the body in between: it waited for this one
```

The locked read is scoped like any query: the organization filter, the actor's [scopes](policies.md#scopes) and
the soft-delete filter apply, so a lock never reaches a row the query could not read. A row of another
organization is not found, and not locked. Records the context already holds are refreshed from the locked read:
the rows it returns are current. Other reads in the same transaction may not be, on MySQL and MariaDB (below).

`for_update()` takes three options:

| Option | Means |
|---|---|
| `key_share=True` | A lock that, on PostgreSQL and SQL Server, still lets other transactions insert rows that reference the locked one (PostgreSQL's `FOR NO KEY UPDATE`). On MySQL, MariaDB and SQLite it is the full lock: another transaction's insert of a child row waits for it. Your own transaction's inserts never wait for its own lock |
| `nowait=True` | Don't wait: a row another transaction has locked makes the read fail at once with `Busy` (`503`, `Retry-After`) |
| `skip_locked=True` | Leave out the rows other transactions have locked, and lock the rest: for work queues, where any free row will do |

`nowait` and `skip_locked` can't be combined. A later `for_update()` on the same query replaces an earlier one.

#### On each database

| | Lock | `key_share` | `nowait` | `skip_locked` |
|---|---|---|---|---|
| PostgreSQL | `FOR UPDATE` | `FOR NO KEY UPDATE`: others may add child rows | `NOWAIT` | `SKIP LOCKED` |
| MySQL, MariaDB | `FOR UPDATE` | the same lock as `FOR UPDATE`: others' child rows wait | `NOWAIT` | `SKIP LOCKED` |
| SQL Server | `WITH (UPDLOCK, ROWLOCK)` | the same lock: others may add child rows | `NOWAIT` hint | `READPAST` hint |
| SQLite | the database's write lock, taken first | the same lock: every other write waits | no wait for the write lock | waits for the write lock, then reads every row |

- **SQLite has no row locks.** It has one write lock for the whole database. A locked read first takes it, so
  every other locked read, and every write, waits for this transaction to end: lockers take turns as they do
  elsewhere, one database-wide turn at a time. A wait longer than the busy timeout (`DATABASE_LOCK_TIMEOUT`) is
  `Busy`.
- **MySQL and MariaDB lock what they scan.** At their default isolation (`REPEATABLE READ`) a locking read locks
  every index record it reads to find the rows, and the gaps between them. Without an index that narrows the
  read to the organization and the filtered columns, a lock can block rows of another organization. It never
  returns them. Give the columns you lock by an index.
- **On MySQL and MariaDB, read what you decide on with a lock.** They run at `REPEATABLE READ`: every plain read
  of a transaction sees the database as it was at the transaction's first read, which in an action may come before
  the lock (a REST request reads its caller first). A locked read always sees the latest committed rows; a plain
  read or `count()` after the lock may miss rows another action committed while this one waited. Ticket
  17tnw2bw0fy considers running them at `READ COMMITTED`, as PostgreSQL and SQL Server do.
- A lock wait is bounded by `DATABASE_LOCK_TIMEOUT` everywhere, and answered as `Busy` past it. Unset, PostgreSQL
  and SQL Server wait forever; see [lock waits](features/database.md).

#### Lock in a fixed order

Two actions that lock the same rows in different orders can each hold one and wait for the other: a deadlock,
which the database ends by failing one of them. Lock in one order everywhere: the parent row first, then its
children, and several rows of one table in id order (`order_by("id")`).

A common case is a limit per organization: lock the organization's row first, then read its rows with a lock and
add one. Two actions that each add a row then take turns, and the second sees the first's row on every database:

<!-- skip: next "inside an action: needs a built app and the notes database" -->
```python
from bast import Action, Context, InvalidInput
from bast.organizations import Organization

NOTEBOOK_LIMIT = 50


class CreateNotebook(Action):
    """Add a notebook, up to the organization's limit."""

    policy = "notebooks.create"

    async def handle(self, ctx: Context, name: str) -> Notebook:
        await Organization.where(id=ctx.organization_id).for_update(key_share=True).first_or_fail()
        notebooks = await Notebook.query().order_by("id").limit(NOTEBOOK_LIMIT).for_update().get()
        if len(notebooks) >= NOTEBOOK_LIMIT:
            raise InvalidInput("This organization has reached its notebook limit")
        notebook = Notebook(name=name)
        await notebook.save()
        return notebook
```

`Organization` is a global model, so its query has no organization filter: lock it by the context's
`organization_id`, never by an id from the request. On PostgreSQL and SQL Server, `key_share=True` lets other
transactions that only add rows referencing the organization (and do not lock it) go ahead meanwhile; on MySQL,
MariaDB and SQLite they wait for the lock as well.

The notebooks are read with a lock rather than counted with `count()`: on MySQL and MariaDB a plain count after
the lock can miss the notebook the other action just added. `limit(NOTEBOOK_LIMIT)` bounds what the check reads.

On MySQL and MariaDB, that locked read also locks the gap where new notebooks would go. Two organizations that
check and add at the same moment, typically when neither has a notebook yet, can then deadlock: the database fails
one of them (error 1213), which today answers `500`, with nothing written. A client that retries normally
succeeds. Ticket 17tnw2bw0h8 makes a deadlock a retryable `Busy` (`503`), and 17tnw2bw0fy considers running these
databases at `READ COMMITTED`, which takes no such gap locks.

A locked query takes `offset()`: `get()` and `first()` skip the rows as an unlocked query does and lock the rows
they return. The database may lock the rows skipped too (PostgreSQL does), so keep a locked offset small.

#### What a lock refuses

These are refused with `ConfigurationError`:

| Refused | Why |
|---|---|
| A locked query in a read-only context (an action with `mutates = False`) | A lock is a write, on every database |
| `count()`, `aggregate()`, `page()` or `update()` of a locked query | They lock nothing you could hold (`page()`'s total is a `COUNT`): lock with `get()` or `first()`, with `offset()` and `limit()` for a numbered page |
| `nowait=True` with `skip_locked=True` | Choose one |
| A global model whose rows belong to an organization (`Membership`, `Invitation`, a model of yours with a belongs-to `Organization`), when the query doesn't filter that column with `=` or `__in` | Such a model gets no organization filter, so the lock would reach every organization's rows. Filter the column, which the error names, as for [`update()`](#updating-many-rows-at-once-update): `Membership.where(organization_id=ctx.organization_id, user_id=uid).for_update()` |

### The context rule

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

- **Read each generated file before running it.** `migration:create` warns on stderr when a
  migration drops a table or column.
- It never drops a table it does not know about unless you pass `--allow-drop-tables`.
- On MySQL, MariaDB and Oracle, each schema change commits on its own. A migration that fails part
  way cannot be rolled back, so back up first. Bast prints a warning saying so.

## Common errors

| Error | Cause and fix |
|---|---|
| `Notebook needs the 'database' feature` | Add `"database"` to `features` |
| `Unregistered policies: notes.get, ...` | Register a policy for every exposed operation |
| `Tag.label: a unique or indexed str field needs a length: add max_length` | Give the field `max_length=` |
| `MissingContextError: No active Bast context` | Wrap the code in `async with bast.context(...)` |
| `RelationNotLoaded` | Load the relation with `await obj.related("name")` first |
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
