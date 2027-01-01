# Reference: fields and `Meta`

Every field type, field option and `Meta` setting a model can have. To learn them in order, start with
[Fields](fields.md) and [Table settings](table-settings.md).

What each rule checks, and when, is in [What is checked, and when](fields.md#what-is-checked-and-when).

## Field types

Add `| None` to any type to allow no value. A field without it is `NOT NULL` in the database.

| Type | Column | In JSON | In GraphQL |
|---|---|---|---|
| [`str`](#str) | text, or `VARCHAR(n)` with `max_length=n` | string | `String` |
| [`Id`](#id) | as for `str` | string | `ID` |
| [`int`](#int) | 64-bit integer | number | `Int` |
| [`BigInt`](#bigint) | 64-bit integer | string of digits | `BigInt` |
| [`Annotated[int, Int32]`](#annotatedint-int32) | 64-bit integer | number | `Int` |
| [`bool`](#bool) | boolean | `true` or `false` | `Boolean` |
| [`float`](#float) | 64-bit floating point | number | `Float` |
| [`Decimal`](#decimal) | `NUMERIC(18, 2)`, or the digits you give | string | `Decimal` |
| [`Annotated[Decimal, AsString]`](#annotateddecimal-asstring) | as for `Decimal` | string | `String` |
| [`datetime`](#datetime) | timestamp, in UTC | string | `DateTime` |
| [`date`](#date) | date | string | `Date` |
| [`UUID`](#uuid) | `uuid` on PostgreSQL, 36 characters elsewhere | string | `String` |
| [`Literal[...]`](#literal) | text, as long as the longest choice | string | `String` |
| [`dict[str, Any]`](#dictstr-any) | JSON (`JSONB` on PostgreSQL) | object | `JSON` |
| [`SomeModel`](#somemodel) | `some_model_id`, a foreign key | number | the model's type |
| [`HasMany["SomeModel"]`](#hasmanysomemodel) | none | not shown | a list |

Lists, sets, enums, bytes and other unions are refused with `unsupported field type`. Use another model, a `Literal` or
a `dict`.

### `str`

Text. Without `max_length` it can be any length. Longer text than `max_length` is refused, never cut short, and so are a
number and text with a NUL character.

```python title="Model"
from bast import Model, field


class Item(Model):
    title: str = field(max_length=200)
```

```python title="Query"
item = Item(title="Groceries")
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, title="Groceries")
```

### `Id`

A `str` is a GraphQL `String`. When the string is an identifier, such as the reference another system gives a
record, type it `Id` and GraphQL shows it as `ID`:

```python title="Model"
from bast import Id, Model, field


class Member(Model):
    external_ref: Id = field(max_length=64, unique=True)  # GraphQL ID!
    badge: Id | None = None  # GraphQL ID
```

`Id` and `Id | None` work on a model field, where they type the field, its create and update arguments and its list
filter. On an action they work on parameters, results and the fields of the
[input and result classes](../how-to/rest-and-graphql.md#how-graphql-fields-are-chosen) it uses, and so does `list[Id]`
(a model field cannot be a list). Name it as `Id` itself: an input typed with an alias (`type MemberId = Id`) is
`JSON` on GraphQL, as for any `type` alias.

- **It is a `str`** in your code and to the type checker. REST, MCP and the WebSocket take, refuse, send and
  describe it exactly as they do a `str`, and its column is a `str`'s, so changing a field from one to the other
  needs no migration.
- **Changing an existing `str` to `Id` changes your GraphQL schema.** A client that declares a variable `$ref: String!`
  for that argument is refused until it declares `$ref: ID!`. REST and MCP clients see no difference.
- **It checks nothing.** Bast does not look the record up or ask whether the caller may use it: that is your
  action's work. To have Bast load a record from its id, take a
  [record parameter](../actions.md#record-parameters) instead.
- **GraphQL takes an integer for any `ID`** and passes it on as text, by its specification: `memberId: 5` arrives as
  `"5"`. REST, MCP and the WebSocket refuse the number `5`, as for a `str`. Send a string and every door agrees. See
  [Identifiers on each door](../architecture/doors.md#identifiers-on-each-door).
- **To limit its length,** use `field(max_length=64)` on a model and `Annotated[Id, Field(max_length=64)]` on an
  action's parameter.

The keys Bast adds are not `Id` fields: a model's `id` is GraphQL `ID` when the model has a [public id](../models.md#public-ids),
and `Int` when it does not, and a relation's `<name>_id` follows the model it points to.

### `int`

A whole number, from -2^63 to 2^63 - 1. GraphQL's `Int` and numbers in JavaScript hold less: see [`BigInt`](#bigint) when
the value can pass 2,147,483,647.

```python title="Model"
from bast import Model


class Item(Model):
    words: int
```

```python title="Query"
item = Item(words=3)
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, words=3)
```

### `BigInt`

A JSON number loses integers past 2^53 in JavaScript, and GraphQL's `Int` holds only 32 bits
(-2,147,483,648 to 2,147,483,647). A plain `int` field is a 64-bit column, so an `int` field can hold a
value GraphQL cannot send. `bast.types` has three ways to say what the API should do. None of them changes
the column: every one is the same 64-bit integer (or `NUMERIC`) column as before, so switching costs no
migration.

```python title="Model"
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
  GraphQL type error. A value the app sets on a model itself and saves (`Model(...).save()`) is held
  to 64 bits only, and one written with SQL is not checked: past 32 bits, it fails that field on GraphQL. It is a
  number on the wire, as an `int` is; its JSON Schema adds `minimum` and `maximum`.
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
[public id](../models.md#public-ids): see [Known limitations](../limitations.md#graphql).

A value GraphQL's `Int` cannot hold is never cut short or sent as a float. Sent in, it is refused
(`bad_request`, "Argument 'count': an Int is a whole number from -2147483648 to 2147483647"). Sent out, the
field fails with `internal_error` and "The value of Ledger.count does not fit Int", and the server logs a
warning naming the field; a mutation [saves nothing](../how-to/rest-and-graphql.md#when-graphql-cannot-send-a-mutations-result)
then. REST, MCP and the WebSocket send a plain `int` of any size as a number.

How each door reads and writes a `Decimal` is in [Numbers on each door](../architecture/doors.md#numbers-on-each-door).

### `Annotated[int, Int32]`

An `int` whose value fits 32 bits, so GraphQL can always send it. [`BigInt`](#bigint) explains when to use it.

```python title="Model"
from typing import Annotated

from bast import Model
from bast.types import Int32


class Item(Model):
    words: Annotated[int, Int32]
```

```python title="Query"
item = Item(words=3)
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, words=3)
```

### `bool`

Yes or no.

```python title="Model"
from bast import Model


class Item(Model):
    pinned: bool = False
```

```python title="Query"
item = Item(pinned=True)
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, pinned=True)
```

### `float`

A number with a fraction. Every database stores it in 64 bits, as Python does, so you read back the value you saved, and a
filter finds it. SQLite and MariaDB give back `-0.0` as `0.0`, which is equal to it.

A `float` cannot hold every decimal number exactly: `0.1 + 0.2` is `0.30000000000000004`. Use [`Decimal`](#decimal) for money.

```python title="Model"
from bast import Model


class Item(Model):
    score: float
```

```python title="Query"
item = Item(score=0.25)
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, score=0.25)
```

### `Decimal`

An exact number. Your code gives a `Decimal` or a whole number. A `float` or text is refused.

```python title="Model"
from decimal import Decimal

from bast import Model, field


class Item(Model):
    price: Decimal = field(max_digits=10, decimal_places=2)
```

```python title="Query"
from decimal import Decimal

item = Item(price=Decimal("3.50"))
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, price=Decimal("3.50"))
```

A `Decimal` field is `NUMERIC(18, 2)` unless it says otherwise: 18 digits in all, 2 of them after the decimal
point. Declare its own with `field(max_digits=..., decimal_places=...)`, the same names Pydantic's `Field` uses:

```python title="Model"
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
  zeros do not count: `"1.23450"` fits 4 places. A bulk [`update()`](bulk-and-locks.md#change-every-match) refuses such a
  value too, and so does [`save()`](../models.md#what-save-checks), with the same codes. A list filter takes any
  decimal, since comparing with more places (`>= 9.995`)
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

### `Annotated[Decimal, AsString]`

A `Decimal` that GraphQL shows as a `String`, for clients that cannot read the `Decimal` type.

```python title="Model"
from decimal import Decimal
from typing import Annotated

from bast import Model
from bast.types import AsString


class Item(Model):
    price: Annotated[Decimal, AsString]
```

```python title="Query"
from decimal import Decimal

item = Item(price=Decimal("3.50"))
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, price=Decimal("3.50"))
```

### `datetime`

A moment, stored in UTC and returned in UTC. In JSON it ends in `Z`: `"2026-03-01T09:30:00Z"`. A client must send a time
zone.

```python title="Model"
from datetime import UTC, datetime

from bast import Model


class Item(Model):
    sent_at: datetime
```

```python title="Query"
from datetime import UTC, datetime

item = Item(sent_at=datetime(2026, 3, 1, 9, 30, tzinfo=UTC))
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, sent_at=datetime(2026, 3, 1, 9, 30, tzinfo=UTC))
```

### `date`

A day, with no time. In JSON: `"2026-03-01"`.

```python title="Model"
from datetime import date

from bast import Model


class Item(Model):
    due: date
```

```python title="Query"
from datetime import date

item = Item(due=date(2026, 3, 1))
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, due=date(2026, 3, 1))
```

### `UUID`

A long id that does not repeat. `field(default=uuid4)` makes a new one for each record.

```python title="Model"
from uuid import UUID, uuid4

from bast import Model


class Item(Model):
    code: UUID
```

```python title="Query"
from uuid import UUID, uuid4

item = Item(code=UUID("0b7e1a9c-3f52-4d1e-9a41-5b6c7d8e9f00"))
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, code=UUID("0b7e1a9c-3f52-4d1e-9a41-5b6c7d8e9f00"))
```

### `Literal[...]`

One of the words you list. They must all be text. Adding a longer choice later needs a migration, because the column
grows.

```python title="Model"
from typing import Literal

from bast import Model


class Item(Model):
    status: Literal["draft", "final"] = "draft"
```

```python title="Query"
item = Item(status="final")
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, status="final")
```

### `dict[str, Any]`

Any JSON object. You cannot filter or sort by it. A field without `| None` refuses `None`. With `| None`, saving `None`
stores the JSON value `null`, which the database counts as a value: `isnull` and `=None` do not find it.

```python title="Model"
from typing import Any

from bast import Model


class Item(Model):
    extra: dict[str, Any]
```

```python title="Query"
item = Item(extra={"shop": "corner"})
await item.save()
item = await Item.query().first()
```

```python title="Response"
Item(id=1, extra={"shop": "corner"})
```

### `SomeModel`

A link to one record of another model. The column is the field's name with `_id`. See [Relations](relations.md).

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

```python title="Query"
note = Note(notebook_id=1)
await note.save()
```

```python title="Response"
Note(id=1, notebook_id=1)
```

### `HasMany["SomeModel"]`

The other side of a link: the records that point at this one. It has no column. The other model must have exactly one field
that points back. See [The other side](relations.md#the-other-side-hasmany).

```python title="Model"
from bast import HasMany, Model, field


class Notebook(Model):
    name: str = field(max_length=100)
    notes: HasMany["Note"]


class Note(Model):
    notebook: Notebook
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

Rows in `Note`:

| id | notebook_id |
|---|---|
| 1 | 1 |

```python title="Query"
home = await Notebook.find_or_fail(1)
notes = await home.related("notes")
```

```python title="Response"
[
    Note(id=1, notebook_id=1),
]
```

## Field options

Options go in `field(...)`, by name: `title: str = field(max_length=200, index=True)`.

### `default`

The value a new record gets when you give none. A function, such as `uuid4`, is called for each record. A `dict` is copied
for each record. A relation takes no default.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(default="Untitled", max_length=200)
```

```python title="Query"
note = Note()
await note.save()
```

```python title="Response"
Note(id=1, title="Untitled")
```

A default its own field cannot hold stops the app when it starts:

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(default="Untitled", max_length=5)
```

```text title="Error"
ConfigurationError: Note.title: default 'Untitled' is not a value this field holds: String should have at most 5 characters
```

### `unique`

`unique=True`: no two records may have the same value. Several may have no value at all. In an app with organizations, the
rule holds inside each organization, except for a [public id](../models.md#public-ids), which is unique in the whole
table. Text needs [`max_length`](#max_length).

```python title="Model"
from bast import Model, field


class Tag(Model):
    name: str = field(max_length=50, unique=True)
```

```python title="Query"
await Tag(name="family").save()
await Tag(name="family").save()
```

```text title="Response"
InvalidInput: This Tag conflicts with existing data or is missing a required value
```

### `index`

`index=True`: the database can find rows by this field without reading the whole table. Text needs
[`max_length`](#max_length). For several fields together, use [`Meta.indexes`](#metaindexes).

```python title="Model"
from datetime import date

from bast import Model, field


class Note(Model):
    due: date | None = field(default=None, index=True)
```

### `max_length`

The most characters a `str` may have. Longer text is refused on every database. It is needed for `unique` and `index`,
where it can be at most 768, or 766 for a `unique` field of a model that belongs to an organization. See
[why](../features/database.md#a-unique-or-indexed-string-needs-max_length).

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=5)
```

```python title="Query"
note = Note(title="Groceries")
await note.save()
```

```text title="Response"
InvalidInput: This Note has an invalid value: title
```

### `max_digits`

How many digits a `Decimal` holds in all, before and after the point. From 1 to 38. The default is 18.
`max_digits=5, decimal_places=2` holds up to 999.99.

```python title="Model"
from decimal import Decimal

from bast import Model, field


class Expense(Model):
    price: Decimal = field(max_digits=5, decimal_places=2)
```

```python title="Query"
from decimal import Decimal

expense = Expense(price=Decimal("1000.00"))
await expense.save()
```

```text title="Response"
InvalidInput: This Expense has an invalid value: price
```

### `decimal_places`

How many of a `Decimal`'s digits come after the point. From 0 to 30, and never more than `max_digits`. The default is 2.
See [`Decimal`](#decimal).

```python title="Model"
from decimal import Decimal

from bast import Model, field


class Stock(Model):
    weight: Decimal = field(max_digits=8, decimal_places=3)
```

```python title="Query"
from decimal import Decimal

stock = Stock(weight=Decimal("1.125"))
await stock.save()
```

```python title="Response"
Stock(id=1, weight=Decimal("1.125"))
```

A value with more places is refused, not rounded:

```python title="Query"
from decimal import Decimal

stock = Stock(weight=Decimal("1.1255"))
await stock.save()
```

```text title="Response"
InvalidInput: This Stock has an invalid value: weight
```

### `read_only`

`read_only=True`: clients see the field and cannot set it. Sending it is a `422`. Your code can set it. A hidden field is
read-only unless you add `read_only=False`.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    views: int = field(default=0, read_only=True)
```

```python title="Query"
fields = list(Note.input_model().model_fields)
```

```python title="Response"
["title"]
```

### `hidden`

`hidden=True`: the field is left out of every record sent to clients, and they cannot set it, filter by it or
[search](../features/search.md#declaring-what-is-searched) it. It is left out of [audit](../features/audit.md) records,
and [encrypted](../features/jobs.md#secret-inputs) when a job takes it, which needs `APP_KEY`. Your code can read and
write it.

- `paginate()` does not sort by a hidden field, because the [cursor](long-lists.md) would show the value: it raises
  `ConfigurationError`. `get()`, `first()` and `page()` still do.
- A field that is not hidden, but that your action leaves out of its own result, is still in the cursor when you sort by
  it.
- A [filter](queries.md#filter-by-a-relation) or a [sort](queries.md#sort-by-something-related) through a relation refuses a
  hidden field of the other model.
- For a value the client sends and must never read back, such as a PIN, use `hidden=True, read_only=False`. Then everyone
  who may update the record may replace the value.
- When the model exposes `create`, a hidden field needs a default or `| None`, because the client cannot send one. The app
  stops with a `ConfigurationError` otherwise.
- If you hide a field that was searched, run `panther search:reindex`. Until then its old text can still be found.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    share_code: str | None = field(default=None, max_length=40, hidden=True)
```

```python title="Query"
fields = list(Note.output_model().model_fields)
```

```python title="Response"
["id", "title", "created_at", "updated_at"]
```

### `requires`

The field exists only when the feature you name is on. Without the feature it has no column.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    cost: int | None = field(default=None, requires="ai")
```

### `on_delete`

For a link to another model: what happens to this record when the one it points at is deleted. [Relations](relations.md#delete-a-record-others-point-at)
shows each choice with its result.

By default a belongs-to's foreign key has no `ON DELETE` clause, so the database treats it as `NO ACTION`.
Deleting a record that other rows still point at is refused with `InvalidInput`: "This Clerk is still
referenced by other records", a `422` on REST. Give the belongs-to `on_delete=` to choose what happens instead:

| `on_delete=` | Deleting the target |
|---|---|
| not set | Refused while a row points at it |
| `"set_null"` | Keeps each row that points at it, and sets its reference to null. The relation must be optional (`Clerk \| None`) |
| `"cascade"` | Deletes each row that points at it. Their own references act in turn: a `cascade` deletes further down, a `set_null` nulls |
| `"restrict"` | Refused while a row points at it, the same as not set |

```python title="Model"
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
- `"cascade"` on a tenant model's relation to a [global model](../architecture/tenant-isolation.md#global-models), with the `organizations`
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
  database runs the action itself. The [cache](../features/cache.md) is the exception: deleting the record also
  invalidates the tags of the models the action changes (across organizations for a global target). If the child model is [searchable](../features/search.md), its index keeps the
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

## `Meta` options

Settings for the whole model go in a class called `Meta` inside it. All of them are optional.

### `Meta.table`

The table's name. The default is `plural`. Changing only this leaves URLs and policy names as they were.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        table = "old_notes"
```

### `Meta.plural`

The plural name, used for the table, the URLs, the generated actions and the policies. The default is the class name in
lower case with `_` between words, made plural.

```python title="Model"
from bast import Model, field


class Person(Model):
    name: str = field(max_length=100)

    class Meta:
        plural = "people"
```

### `Meta.expose`

The operations to serve over the API: any of `list`, `get`, `create`, `update` and `delete`. Each needs a policy. The default
is none. See [Exposing a model over the API](../models.md#exposing-a-model-over-the-api).

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        expose = ["list", "get"]
```

### `Meta.tools`

Which of the exposed operations AI agents may use over [MCP](../features/mcp.md). The default is none.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        expose = ["list", "get"]
        tools = ["list"]
```

### `Meta.pagination`

How the served list is split into pages: `"cursor"` (the default) or `"offset"`. See
[Long lists](long-lists.md#choose-how-the-api-pages-a-list).

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        expose = ["list"]
        pagination = "offset"
```

### `Meta.cached`

How long the answers of the served `list` and `get` may be reused. Needs the `cache` feature. See
[`Meta.cached`](../features/cache.md#models-metacached).

<!-- features: cache -->
```python title="Model"
from bast import Model, field
from bast.cache import Cached


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        expose = ["list", "get"]
        cached = {"list": Cached(ttl=30)}
```

### `Meta.subscriptions`

The changes GraphQL clients may listen for: `True`, or a list of `created`, `updated` and `deleted`. Needs the `realtime`
feature, and `list` and `get` in `expose`. See [GraphQL subscriptions](../features/graphql-subscriptions.md).

<!-- features: realtime -->
```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        expose = ["list", "get"]
        subscriptions = ["created"]
```

### `Meta.search`

What the `search` feature searches, filters by and counts. See
[Search](../features/search.md#declaring-what-is-searched).

<!-- features: search -->
```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        search = {"text": {"title": 3}}
```

### `Meta.public_id`

The field clients use to name a record, instead of its `id`. Needs `APP_KEY`. See [Public ids](../models.md#public-ids).

```python title="Model"
from uuid import UUID, uuid4

from bast import Model, field


class Note(Model):
    code: UUID = field(unique=True, default=uuid4, read_only=True)
    title: str = field(max_length=200)

    class Meta:
        public_id = "code"
```

### `Meta.global_model`

`True`: one table shared by every organization, with no `organization_id`. It matters only in an app with
[organizations](../features/organizations.md). See [Global models](../architecture/tenant-isolation.md#global-models).

```python title="Model"
from bast import Model, field


class Country(Model):
    name: str = field(max_length=100)

    class Meta:
        global_model = True
```

### `Meta.requires`

The features this model needs. When one is off, the model has no table.

```python title="Model"
from bast import Model, field


class TeamNote(Model):
    title: str = field(max_length=200)

    class Meta:
        requires = ["organizations"]
```

### `Meta.excluded_by`

The features that remove this model. When one is on, the model has no table.

```python title="Model"
from bast import Model, field


class PersonalNote(Model):
    title: str = field(max_length=200)

    class Meta:
        excluded_by = ["organizations"]
```

### `Meta.indexes`

Indexes over several fields, only some rows, or lower case: a list of `Index(*fields, unique=False, where=None, name=None)`.

- For a relation, name its column: `"notebook_id"`.
- `Lower("title")` ignores upper and lower case. PostgreSQL, SQLite and MySQL have it.
- `where` is SQL that picks the rows to index: one text for every database, or a dict by database. With `unique=True`, only
  those rows must differ. PostgreSQL, SQLite and SQL Server have it. MySQL and MariaDB index every row instead, and
  cannot have it with `unique=True`.
- In an app with organizations, Bast puts `organization_id` first.

On a database that cannot have the index, `panther migration:run` stops and names the reason. Then:

- without `Lower`, index the field itself, or keep a lower-case copy of the text in a field of its own;
- without `where` on a unique index, leave `where` out so that every row must differ, or check the rule in your action.

See [Indexes, checks and triggers](../features/database.md#indexes-checks-and-triggers).

This model uses both forms, so it works on PostgreSQL and SQLite only:

<!-- only: postgresql sqlite -->
```python title="Model"
from bast import Index, Lower, Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False

    class Meta:
        indexes = [
            Index("pinned", "title"),
            Index(Lower("title"), unique=True, where={"postgresql": "pinned = true", "sqlite": "pinned = 1"}),
        ]
```

Rows in `Note`:

| id | title | pinned |
|---|---|---|
| 1 | Groceries | True |

```python title="Query"
note = Note(title="GROCERIES", pinned=True)
await note.save()
```

```text title="Response"
InvalidInput: This Note conflicts with existing data or is missing a required value
```

### `Meta.checks`

Rules every row must meet: a list of `Check(sql, name=...)`. The database refuses a row that breaks one.

```python title="Model"
from bast import Check, Model, field


class Note(Model):
    title: str = field(max_length=200)
    priority: int = 0

    class Meta:
        checks = [Check("priority >= 0", name="priority_not_negative")]
```

```python title="Query"
note = Note(title="Groceries", priority=-1)
await note.save()
```

```text title="Response"
InvalidInput: This Note conflicts with existing data or is missing a required value
```

### `Meta.triggers`

SQL the database runs by itself when a row changes: a list of `Trigger(name, create=..., drop=...)`. Give the SQL for each
database you use: on one you leave out, `panther migration:run` stops and names the trigger. A migration creates it once:
to change it later, give it a new name, and drop the old one yourself.
This one refuses every update of a saved row. It does not stop a delete. To refuse both on every database, inherit
[`AppendOnly`](../how-to/append-only.md), which writes the triggers for you:

```python title="Model"
from bast import Model, Trigger, field


class Entry(Model):
    memo: str = field(max_length=200)

    class Meta:
        triggers = [
            Trigger(
                "keep_entries",
                create={
                    "sqlite": "CREATE TRIGGER keep_entries BEFORE UPDATE ON entries "
                    "BEGIN SELECT RAISE(ABORT, 'entries never change'); END",
                    "postgresql": [
                        "CREATE FUNCTION keep_entries() RETURNS trigger LANGUAGE plpgsql AS "
                        "$$ BEGIN RAISE EXCEPTION 'entries never change' USING ERRCODE = 'restrict_violation'; END $$",
                        "CREATE TRIGGER keep_entries BEFORE UPDATE ON entries FOR EACH ROW EXECUTE FUNCTION keep_entries()",
                    ],
                    "mysql": "CREATE TRIGGER keep_entries BEFORE UPDATE ON entries FOR EACH ROW SIGNAL "
                    "SQLSTATE '23000' SET MYSQL_ERRNO = 1451, MESSAGE_TEXT = 'entries never change'",
                    "mariadb": "CREATE TRIGGER keep_entries BEFORE UPDATE ON entries FOR EACH ROW SIGNAL "
                    "SQLSTATE '23000' SET MYSQL_ERRNO = 1451, MESSAGE_TEXT = 'entries never change'",
                    "mssql": "CREATE TRIGGER keep_entries ON entries INSTEAD OF UPDATE AS "
                    "THROW 50000, 'entries never change', 1;",
                },
                drop={
                    "sqlite": "DROP TRIGGER IF EXISTS keep_entries",
                    "postgresql": ["DROP TRIGGER IF EXISTS keep_entries ON entries", "DROP FUNCTION IF EXISTS keep_entries()"],
                    "mysql": "DROP TRIGGER IF EXISTS keep_entries",
                    "mariadb": "DROP TRIGGER IF EXISTS keep_entries",
                    "mssql": "DROP TRIGGER IF EXISTS keep_entries",
                },
            )
        ]
```

Rows in `Entry`:

| id | memo |
|---|---|
| 1 | Opened |

```python title="Query"
entry = await Entry.find_or_fail(1)
entry.memo = "Closed"
await entry.save()
```

<!-- on: mssql ProgrammingError: entries never change -->
```text title="Response"
InvalidInput: This Entry conflicts with existing data or is missing a required value
```

A trigger's error becomes `InvalidInput` when it has the code of a broken constraint, as `restrict_violation` and `1451` do
here. SQL Server lets a trigger raise only codes of your own, so there you get SQLAlchemy's `ProgrammingError`, and a
client gets a `500`.

On MySQL and MariaDB with binary logging on, which is MySQL's default, creating a trigger needs the server setting
`log_bin_trust_function_creators=1`, or a migration user with `SUPER`.

### `Meta.external`

Names of indexes, constraints and triggers on the table that you made by hand in a migration. `migration:create` leaves them
alone.

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        external = ["ix_notes_title_words"]
```

## Next

- [Reference: queries and records](reference-queries.md): every lookup and method.
- [Fields](fields.md) and [Table settings](table-settings.md): the same, explained in order.
- [Indexes, checks and triggers](../features/database.md#indexes-checks-and-triggers): what each database can do.
