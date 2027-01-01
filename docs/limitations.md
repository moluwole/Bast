# Known limitations

Bast 2 is a first release. Know these before you depend on it. The list is grouped by where you will meet
each limit. What Bast does not have at all (federated login, live queries and the
rest) is on [Not in Bast yet](project/not-yet.md). This page covers things that exist but have an edge.

- Eighteen features exist (`observability`, `database`, `auth`, `organizations`, `audit`, `jobs`, `mail`, `storage`,
  `notifications`, `mcp`, `oauth`, `realtime`, `views`, `rate_limits`, `cache`, `reports`, `ai`, `search`). Reports have no file exports or schedules yet.
- The `mcp` tool door has no approval step (a mutating tool runs straight away), serves tools only (no resources
  or prompts): see [MCP](features/mcp.md#not-built-yet) and [AI safety](ai-safety.md). The `oauth` feature
  has no rate limiting on `/oauth/authorize`, `/oauth/token` or its metadata documents (plain routes,
  which the `rate_limits` feature does not reach: limit them at your proxy), no dynamic client registration, and cannot fetch
  client documents through a proxy or with a private certificate authority:
  see [OAuth sign-in](features/mcp-oauth.md#client-documents-and-testing-locally).
- Bast runs one app per process. Settings, hooks, registries and the database configuration are
  process-wide, so a second `Bast(...)` in the same process replaces the first one's state
  ([build](architecture/build.md#consequences)).

## GraphQL

- GraphQL requests are bounded by depth (10, `GRAPHQL_MAX_DEPTH`), by root fields per operation (20,
  aliases and root fragments included; `GRAPHQL_MAX_ROOT_FIELDS`), by relation loads per request (2000,
  past which relation fields fail with `bad_request`; `GRAPHQL_MAX_RELATION_LOADS`) and by the has-many
  cap (100 records per parent). Relation fields are loaded in batches (one query per relation per level
  within a root field), but the relation-load limit still counts relation fields, not queries. There is
  no finer cost analysis.
- **A document is parsed and validated on the event loop.** Its size and shape are bounded first, on both doors
  (`GRAPHQL_MAX_DOCUMENT_BYTES`, 64 KiB on HTTP; `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES`, 8 KiB, on the
  WebSocket; `GRAPHQL_MAX_DOCUMENT_LINES`, 5000; then `GRAPHQL_MAX_TOKENS`, `GRAPHQL_MAX_SELECTIONS`, `GRAPHQL_MAX_OVERLAPS`), so the slowest
  document let through at the defaults takes a few milliseconds of loop time, not seconds. Raising them raises that.
  Variables are not covered by these bounds: they are checked as the operation runs, within `REQUEST_MAX_BYTES`
  and `REQUEST_MAX_JSON_DEPTH` (64 levels, the whole body counted).
- A GraphQL request holds at most `GRAPHQL_MAX_CONNECTIONS` (1) database connections at once: root fields
  and relation loads wait their turn, so a wide query cannot take the pool (while the setting stays below
  the pool size). At the default, its root fields read one after another rather than in parallel.
- The GraphQL door takes `POST` with a JSON body only, and also multipart (the GraphQL multipart
  request spec) when the `storage` feature is on and an action takes an `Upload`: no `GET` queries, no
  batching. Subscriptions are served over a WebSocket at `/graphql` only, with the [`realtime`](features/realtime.md)
  feature ([below](#graphql-subscriptions)). Introspection is always on and cannot be turned off from
  settings. GraphiQL is served at `GET /graphql` only when `GRAPHQL_IDE` is on, which by default means
  when `DEBUG` is on.
- GraphQL answers `200` even when a field fails. The errors are in the response body
  ([errors](reference/errors.md#the-graphql-error-shape)).
- GraphQL object inputs (a Pydantic model or `TypedDict`, alone or in a list, such as a checkout's
  `items`) are typed as `<Class>Input` with camelCase fields. Their constraints are still checked by
  the action, with the same errors as REST. A value the schema rejects (wrong type, unknown field,
  missing required field) is `bad_request`; a Decimal field is the `Decimal` scalar there, so a float such as
  `1.5` is refused while REST, MCP and the WebSocket accept it and read it exactly
  ([one type, three doors](architecture/doors.md#one-type-three-doors-a-decimal-sent-as-a-json-number)). A model with `extra="allow"`, or a before-validator that
  accepts other shapes, only receives the declared shape over GraphQL. A few aliasing configurations
  keep the field as `JSON`, and so does the field closing a cycle of required object fields (such
  as `next: "Chain"` on `Chain`, which GraphQL cannot type): its value is written with REST keys.
  A string forward reference is resolved when the schema is built, as Pydantic resolves it at the
  model's first validation (rebuilding the model). A reference that cannot be resolved (or names a
  class Pydantic cannot validate) stops the app at startup with a `ConfigurationError` naming the
  action, the class that holds the reference and the missing name (or why Pydantic cannot validate the class it names). This covers a model, `TypedDict` or
  dataclass nested in the input, and a model defined in a function that names a local class defined
  after it, unless a class of that name exists at module level, which is then used. An action the app
  does not run (its feature is off) is not checked, and neither is an action defined in a module
  imported after `Bast(...)` is built: the check runs once, over the actions registered by then, so import
  every module that defines actions before (or through) `Bast(...)`, as the `modules=` argument does. A schema built directly (`build_schema`) still
  types such a reference `JSON`.
- A typed GraphQL result (a Pydantic model, dataclass or `TypedDict` an action returns) is an object type, but
  a class with a custom serializer, a union of object classes, and a dataclass or `TypedDict` that renames
  fields by an alias stay `JSON`. A model with `extra="allow"` sends its extra fields over REST, and they
  cannot be selected on GraphQL. A `BigInt` inside one of two union members that both dump to an object may be
  sent as a number, not a string, and so may one in a named tuple that holds itself (`next: "Chain | None"`),
  past its first level. A Pydantic model or dataclass returned inside the result of an action declared `-> Any`
  or `-> dict` is written as Pydantic writes it, so a `Decimal` in it may keep an exponent: declare the return type. A result class with a
  serializer that runs only in JSON mode (`when_used="json"`) or a `ser_json_*` setting is refused when the app
  starts, and so is one whose own code looks at `info.mode`: a typed result is dumped in Python mode. So too a class that takes extra fields and
  has a `field_serializer` for `"*"` or for a name it does not declare, which Pydantic does not run on an extra field. See [typed results](how-to/rest-and-graphql.md#typed-results-payloads-value-objects-and-read-models).
- **A mutation is saved even if one of its relations cannot be sent.** Bast checks a mutation's own result before the
  commit and saves nothing if GraphQL cannot send it, but relation fields load after the commit: one that fails is
  `null` with an error. See [when GraphQL cannot send a mutation's
  result](how-to/rest-and-graphql.md#when-graphql-cannot-send-a-mutations-result).
- The relation-load limit counts relation fields resolved, not queries, and there is no finer cost
  analysis.
- **GraphQL's `Int` is 32 bits** (-2,147,483,648 to 2,147,483,647), and a plain `int` is `Int` there, though
  its column holds 64 bits. A value past the range is refused coming in and fails its field going out
  (`internal_error`); it is never cut short. Declare a field that can grow `BigInt` (a string of digits on every
  door) or accept the limit with `Annotated[int, Int32]`: the start-up warning names each plain `int` model
  field ([numbers](orm/reference-fields.md#bigint)).
- A float sent to an `Annotated[Decimal, AsString]` argument is refused by GraphQL's `String` with graphql-core's
  own message, which repeats the value ("String cannot represent a non string value: 1.5"); so is any wrong
  value for another built-in scalar. Removing the value from those messages is planned.
- **Keys are `Int` when the model has no public id.** `id`, `organization_id`, a relation's `<name>_id` and
  record arguments (`noteId`) are GraphQL `Int`, though the columns are 64-bit, and the start-up warning does
  not name them. A key past 2,147,483,647 cannot be sent or read over GraphQL. With
  [public ids](models.md#public-ids) on, they are `ID`. Typing keys without a public id is planned.

## Hidden fields

**Some results still send a field marked `exclude=True` or `exclude_if`.** Pydantic ignores or loses the mark in these
forms, or Bast cannot apply it without showing something else, and Bast does not warn you. A start-up check is planned
([17tnw2bwgqz](https://app.clickup.com/t/17tnw2bwgqz)). In the table, `Hidden` is
`Annotated[str, Field(exclude=True)]`, `CardRow` is a `TypedDict` with a hidden field, `Row` is a generic one, and `Box` is
a generic dataclass.

| Still sends the hidden value | Write instead |
|---|---|
| A mark inside another type: `Hidden \| None`, `dict[str, Hidden]`, a `type` alias or a `NewType` of `Hidden` | The mark around the whole type: `Annotated[str \| None, Field(exclude=True)]` |
| `Row[Hidden]`, where `Row` is a generic `TypedDict` or dataclass | The mark on the field in `Row` |
| A marked field of a `NamedTuple` | A dataclass, a `TypedDict` or a Pydantic model |
| A computed field that returns `Hidden` | A plain property, which is not sent |
| `-> Hidden`, `-> list[Hidden]`, `RootModel[Hidden]` | A class with a hidden field |
| A child of a filled generic dataclass, `TypedDict` or `NamedTuple`: `class CardBox(Box[CardRow])` | `Box[CardRow]` itself; or, in a dataclass or `TypedDict`, the field again in the child: `item: CardRow` (a dataclass child needs `@dataclass` too) |
| A dataclass's child that marks a field again but has no decorator of its own, or no annotation on the field | `@dataclass` on the child, standard or Pydantic's, and `token: Annotated[str, Field(exclude=True)]` |
| A generic class or alias used bare, as a return type or a field: `-> Box`, `box: Box`, `-> Page` | `Box[CardRow]`, `Page[CardRow]` |
| A generic base action whose `handle` returns its own type variable (`-> T`) | `handle` again in the concrete action: `-> CardRow` |
| A generic `TypedDict` with anything but [plain types](#what-hides-the-key-of-a-generic-typeddict) in it or beside it: `Row[Any]`, `Row[Color]`, `Box[Row[int]]`, `Sequence[Row[int]]` | A Pydantic model in place of the `TypedDict`; or a `TypedDict` that is not generic |
| A `TypedDict` in a `NamedTuple`, behind a `NewType` or an alias made by `typing_extensions`, or in a page of `CardRow \| None` or of lists, with anything but plain types in it or beside it | A Pydantic model in place of the `TypedDict` |
| A generic dataclass with a hidden field, inside another generic dataclass: `Box[Data[int]]` | A Pydantic model for the inner class |
| A record or a `BigInt` in a union with a `TypedDict` or a standard dataclass: `Note \| CardRow`, `BigInt \| Card` | A Pydantic model for the class |
| A child class that hides or masks a field, where its parent is declared, in a return type or a field: `-> Card`, returning `HiddenCard` | The child as the declared type |
| A type variable as the type of a computed field, in a generic Pydantic dataclass | The class itself: `def first(self) -> CardRow` |
| `SerializeAsAny[CardRow]` | `CardRow` |
| A field of a class whose type holds a serializer that Pydantic does not apply: `token: SerializeAsAny[Masked]`, or `tokens: Collection[Masked]` with `arbitrary_types_allowed=True` | `token: Masked`, `tokens: list[Masked]` |
| A class of your own based on a container: `class Cards(list[CardRow])` | `list[CardRow]` |
| A `type` alias that names a class in quotes: `type Cards = list["CardRow"]` | The name without quotes |
| A union in which an earlier member also takes the `dict` and shows the key: `Row \| HiddenRow`, `dict[str, str] \| CardRow` | A Pydantic model for each class; or a `Literal` key that tells them apart |
| A union with a loose type: `JsonValue \| CardRow`, `Any \| Card`, `Box[Any] \| Box[CardRow]` | The class alone |
| `Any`, `object`, a container that does not name the class (`dict`, `list[Any]`), and every place with no declared type, such as the payload of an event | See [where no type names the class](#where-no-type-names-the-class) |

- **A child of a filled generic `TypedDict` loses its parent's serializer.** With `class CardRow(Row[int])`, where `Row` has a
  `@field_serializer`, Pydantic does not pass it on, so the value is sent as it is. Return `Row[int]` itself, or
  write the serializer again in the child. A child of a filled generic dataclass (`class CardBox(Box[Masked])`) loses the
  serializer too: declare the field again in it (`item: Masked`). A class of your own based on a container (`class Names(list[Masked])`) loses it too:
  return `list[Masked]`.
- **A serializer for extra fields is not seen in a child that the return type does not name.** A class that takes extra fields and has a
  `field_serializer` for `"*"`, or for a name it does not declare, is refused when the app starts. Bast cannot see a child at start
  where the type names only its parent. The child's extra fields are sent as they are where the parent takes extra fields too, or with
  `polymorphic_serialization=True` or `SerializeAsAny`. Declare the child as the type. Or give the extra fields a masked type
  (`__pydantic_extra__: dict[str, Masked]`): on the parent if it takes extra fields, on the child in the other two cases.
- **A `model_dump()` that you override is not called where a result is written by its declared type:** a result class, a page of
  one, or a type that holds a serializer. A field it leaves out is sent. Declare the field with `Field(exclude=True)`, or write
  a `@model_serializer`.
- **A generic class used bare whose type variable is bound to a mask** (`class Box[T: Masked]`, `-> Box`) does not apply it: the
  value is sent as it is. Write `-> Box[Masked]`.
- **A generic class whose type variable has a mask as its default** (`class Box[T = Masked]`) counts as an ordinary class when it
  is used bare (`-> Box`). The mask applies, but a child of `Box` is sent with the fields of `Box`, also one that the child
  hides. Write `-> Box[Masked]`, which refuses the child. See [a serializer in the return
  type](how-to/rest-and-graphql.md#a-serializer-in-the-return-type).
- **`to_string_ser_schema()` runs only in JSON mode unless you say `when_used="always"`,** so by default it does not apply, and
  Bast does not warn you. Pydantic writes some of its own types that way, and the two look the same.
- **On GraphQL only, inside a result class, a serializer set in `__get_pydantic_core_schema__` is ignored, and a value it masks
  is sent raw.** This is the mark on a field, or the class of a field, with that method of its own. A mark that sets one in the
  return type itself is refused at start. Write a `@field_serializer`, a `@model_serializer` or a
  `PlainSerializer` instead.
- **A `TypedDict` made in a class or a function loses data when it is named like a type that its parent uses.** For
  `class Views: class Row(Base)`, where `Base` is in another module and has `row: "Row"`, Pydantic takes `"Row"` for the
  nested class and sends `row` as `{}`. With `rows: list["Row"]` the app does not start, unless the nested class's module has
  a `Row` of its own: that one is then used. Give the nested class another name.
- **A validator that takes the value out of its class also takes it out of the mask.** `Card` masks
  its `token`, but where a validator returns `card.token`, the field holds text, and the text is sent as it is. The validator
  can stand in four places: on one member of a union (`Annotated[Card, AfterValidator(token_of)] | str`), on the whole union,
  on the field (`@field_validator`), or in the class itself (a `@model_validator(mode="wrap")`). Bast does not run your
  validators at start, so it cannot see this. Return the class from the validator.
- **In a union, put a class before a `TypedDict` that has a `@model_serializer`.** The `TypedDict`'s serializer may be given an
  object of a class that stands after it, and write a field that the class masks. Or use a Pydantic model in place of the
  `TypedDict`. Beside [a serializer in the return type](how-to/rest-and-graphql.md#a-serializer-in-the-return-type), the app
  does not start with such a union.
- **Your own serializer writes what it likes.** With a `model_serializer`, or a serializer on a field that holds the
  class, leave the value out yourself.

### Where no type names the class

**A class does not always hide or mask its own fields where no declared type names it.** There are two such places:

- **An open type** in a result: `Any`, `object`, or a container that does not name the class (`dict`, `list`, `tuple`,
  `dict[str, Any]`, `list[Any]`). An extra field of a model with `extra="allow"` counts too.
- **A value with no declared type:** the payload of `ctx.emit` or `realtime.publish`, the `details` of an error, and a value
  in the [cache](features/cache.md).

A field marked `exclude=True` or `exclude_if`, or masked by a serializer, can then be sent or stored as it is. Bast does not
warn you:

| The object | Where its value can go out |
|---|---|
| A `TypedDict` or a `NamedTuple` | In both places |
| A standard `@dataclass` | In both places, when another object holds it in a field with an open type |
| A class whose serializer runs only for JSON (`when_used="json"` or `"json-unless-none"`), or masks only when `info.mode` is `"json"` | In a field with an open type of a result class, and in a page template |
| A child class that hides or masks more than its parent, when another object holds it and declares the parent, in a field, a computed field or an iterator | In both places, and where the type names the object that holds it |

**Name the class.** Declare it in the return type and in each field on the way to it: `details: Card`, not `details: Any` or
`dict[str, Any]`. For a child, declare the child. A few forms still send the value: see the table and the list under
[hidden fields](#hidden-fields). A serializer that masks only when `info.mode` is `"json"` is refused when the app starts, where the
return type names its class and its own code looks at the mode. If the check is in a helper function or under a decorator, Bast does
not see it, and the value is sent as it is: let it mask always.

**Where there is no type to declare, pick each value yourself,** and only what the receiver may see:
`ctx.emit("card.added", {"label": card.label})`. Do not turn the whole object into a `dict`: `dataclasses.asdict(card)` keeps
the hidden fields, and `card.model_dump()` does not run a serializer that is for JSON only.

**Do not use an object as a dictionary key:** a record, a Pydantic model or a dataclass, also inside a tuple or an enum member.
Use a plain key, such as the object's id. Bast refuses many of these, but not all, so do not rely on it, also where the return
type is declared.

**Where Bast refuses a result,** the caller gets `internal_error`. The log often shows `unhashable type: 'dict'` or
`Cannot serialize a dict key of type Card`, and for a record often a `ResultMismatch`.

**Where it does not,** the key is sent or stored as the object's text, which can show its hidden fields. Some of these places:

- an object that holds such a dictionary, where the whole result has an open type, or where the object is in a published
  payload, in the `details` of an error or in a cached value;
- a field of a record, and the value of an enum member;
- an object that a serializer in the return type returns, unless the serializer declares a return type that names the class
  (`-> Card`, not `-> Any`);
- an enum member that holds the object, as the key, also in a `deque`.

A page template can get the object itself as the key.

**A cached report** refuses a parameter with an excluded field at start, but cannot see one under an open type
([reports](features/reports.md)). Its key is a hash of the parameters, so a hidden value may be part of what is hashed.

**`polymorphic_serialization=True` on a Pydantic dataclass can end the process.** With Pydantic 2.14.4, this happens when
Bast writes an object of a child class that does not have Pydantic's own `@dataclass`, where the parent or an open type is
declared. Put that decorator on every child (the standard `@dataclass` is not enough), or use a Pydantic model.

### What hides the key of a generic `TypedDict`

The value of a `TypedDict` is a plain dict, so only the declared type can hide its key. When a hidden key sits in one that is
generic, or is behind a `NewType` or an alias made by `typing_extensions`, in a `NamedTuple` or in such a page, Bast is sure
to write the result by its type only if every part of it is one of these. Otherwise it could show what another class hides:

- `str`, `int`, `float`, `bool`, `bytes`, `None`, `date`, `datetime`, `time`, `timedelta`, `Decimal` and `UUID`, but not a
  subclass of one;
- `list`, `tuple`, `dict`, `Mapping`, a union, a `Page` or an `OffsetPage`, each with its types given;
- a `type` alias, a `NewType`, a `NamedTuple` or another `TypedDict` made of these, with no settings or methods for
  Pydantic, and not a generic child of a filled one (`class Wide(Row[int], Generic[T])`). `Annotated` may add a `Field(...)`, a limit from `annotated_types` or a text.

## Realtime

- **`REALTIME_BROKER=memory` reaches one process only.** A push made in one process is never seen by the
  connections of another. With several workers or servers, use Redis (`REALTIME_BROKER=redis`).
- **Pushes have no replay and no delivery guarantee.** The broker is Redis pub/sub (or memory): a client that
  is disconnected, or too slow (closed `1013`), misses what was published meanwhile, and Bast keeps no
  history. Read the current state on connect, then subscribe.
- **Connection limits are counted per process.** `REALTIME_MAX_CONNECTIONS_PER_USER` applies in each
  process, so a caller can hold that many in each of N processes. Anonymous connections are counted per
  client address, which is the proxy's own unless it is in `TRUSTED_PROXIES`.
- **A record push re-reads the record once per (actor, roles) group per process.** A publish costs one read
  for every distinct group of subscribers in each process, not one per publish. Many subscribers with
  different actors mean many reads. Pushes are delivered one at a time per process, so a burst waits its
  turn, and a delivery that falls too far behind drops publications (logged).
- **A revocation Bast is not told about** (an account your own code deactivates, a membership row deleted by
  hand) closes the connection at the next periodic re-check, up to `REALTIME_RECHECK_INTERVAL` (30 seconds)
  later. Known revocations and token expiry are immediate. Calls re-check the caller every time.
- **A server restart looks like `1006`, not `1001`.** Under Granian (`panther run`), stopping the server drops
  open WebSocket connections without a close frame, before the app's lifespan can close them with `1001`.
  Clients should treat `1001` and `1006` alike and reconnect with backoff.
- **No uploads over a WebSocket**, no presence, and no automatic push to a `/realtime` record channel when a
  record is saved: call `realtime.publish_record`. See [Realtime](features/realtime.md). (GraphQL
  subscriptions are published by `save()` and `delete()`: below.)

## GraphQL subscriptions

[GraphQL subscriptions](features/graphql-subscriptions.md) run on the realtime door, so every limit of the
[Realtime](#realtime) section above applies to them too: the memory broker reaches one process, there is no
replay, connection limits are per process, and revocations Bast is not told about wait for the periodic
re-check. Beyond those:

- **Only `save()` and `delete()` publish model changes.** Raw SQL, statements built on the session, changes
  the session flushes without a `save()`, and rows a database cascade deletes publish nothing. Every `save()`
  of a saved record publishes `updated`, even when nothing changed; repeated saves of one record in one action
  are one event. A new record added to the session and autoflushed before its `save()` publishes `updated`,
  not `created`.
- **One commit publishes at most 1,000 changes.** A commit's changes and declared events travel as one broker
  message (split per 1,000 entries). Past the first 1,000 distinct changes of subscribed models in one commit,
  `save()` and `delete()` publish nothing, and a warning with the count is logged after the commit: commit
  bulk writes in chunks (`ctx.chunks`, 500 a chunk by default), or raise a declared event for the batch. Not a
  setting. Each published change is read again per receiver group.
- **At most once.** Events can be dropped under load with no word to the client: a process with 10,000
  publications waiting (each change of a commit's message counted) drops the next message whole (logged with its
  count), a broker that cannot be reached loses that commit's message, a receiver group whose re-read fails or
  takes over 5 seconds misses that event, and a subscription whose queue of `REALTIME_SEND_QUEUE` events is full
  closes its connection `1013`. Waiting `updated` events of one record are coalesced into the latest; `created`,
  `deleted` and declared events are not.
- **An event shows the record as it is at delivery,** read again then, not as it was at the change: two quick
  updates may arrive showing the same, later state.
- **One read per receiver group per event.** Each event costs a re-read, and one load of each selected
  relation, for every distinct (caller, organization) among its subscribers in each process. Distinct callers
  multiply the cost: a busy model with many different subscribers means many reads, about eight in flight per
  process, and publications past what that sustains wait (up to 10,000, then are dropped). Within a group,
  subscriptions with the same document, variables and operation name run their selection once per event and
  share the result; a group is never merged with another caller's, even one whose policies would answer the
  same, because a policy or scope may read the actor's id, not only its roles.
- **Subscription work shares the database pool and the event loop with requests.** Per process, re-reads,
  relation loads, subscribe checks (both doors) and subscription re-checks can each hold up to eight
  connections at once, and credential re-checks up to four: 36 in a burst, against a default pool of 15. Size
  `DATABASE_POOL_SIZE` and `DATABASE_MAX_OVERFLOW` for it. Peak server memory per benchmark configuration is
  in [What it costs](features/graphql-subscriptions.md#what-it-costs).
- **Subscribe checks and re-checks wait their turn, within 5 seconds.** Beside each connection's pace (20,
  then 5 a second) and `GRAPHQL_MAX_SUBSCRIPTIONS`, at most eight subscribe checks run at once across the
  process; the others wait. A check that has not had its turn and finished within 5 seconds, waiting included,
  is answered `busy` (subscribe again, after a backoff). A process therefore admits about eight subscribes
  per check's latency (some 160 a second at 50 ms per check), shared by every caller and organization: one
  slow kind of check lowers it for everyone, and a mass reconnect is spread over that rate. Credential
  re-checks (expiry, revocation, removal) have turns of their own, so subscription re-checks stalled on the
  database never delay noticing a revoked credential. None of these bounds is a setting.
- **One event may run for 5 seconds per subscription**, not a setting; past it that subscription ends with
  `busy`.
- **`<model>Deleted` needs `id`** and sends only the id, then completes. It is checked when it subscribes (and
  again when the caller's roles change), and ends with `not_found` once an update of the record shows the
  subscriber can no longer see it. The deletion itself is not checked: a subscriber who lost sight of the
  record with no update since (a policy over other state changed, with no role change) still receives the id.
  The deletion also completes that record's `<model>Updated(id)` subscriptions.
- **A JSON event's policy is checked at delivery, not its data.** The declared `policy=` runs once per
  receiver group per event (one read-only context each); every group it allows receives the same data.
  Declare the event with `model=` for per-subscriber reads.
- **A declared event with `model=` and `policy=` is checked against its declared policy only when subscribed
  to and at a re-check**; each of its events is read again through the model's `get` policy, not the declared
  one.
- **A re-check that cannot run ends the subscription** (`busy` past 5 seconds, waiting for a turn included, or
  `internal_error`). The `/realtime` door drops a channel whose re-check cannot run the same way.
- **One root field per subscription**, as GraphQL requires, and no filter arguments beyond `id`.
- **WebSocket and `graphql-transport-ws` only.** No server-sent events, no `subscriptions-transport-ws`. A
  browser offering only `graphql-ws` (the older protocol's name) fails at the handshake with `1006`, not
  `4406`.
- **GraphiQL's subscriptions pass the origin check only at `APP_URL`'s origin** (or one in
  `CORS_ALLOWED_ORIGINS`). With the default `APP_URL=http://127.0.0.1:8000`, a page opened at
  `http://localhost:8000` is refused.

## Data and databases

- Four databases are tested on every change: PostgreSQL, MySQL/MariaDB, SQL Server and SQLite. Oracle,
  CockroachDB and other SQLAlchemy async databases are best-effort: nothing tests them. SQLite is for
  development and tests (a single writer); use a server database in production. String equality, trailing
  spaces and sort order follow each database's own rules in a few places, DDL is not transactional on
  MySQL, MariaDB and Oracle, and an existing database needs a few hand steps to move to this release:
  see [Database](features/database.md).
- When a call is cancelled while the database commits, and the database does not answer within 5 seconds, Bast cannot
  tell whether the change was saved. The call is audited as `unknown`, its events are not dispatched, and a job is
  retried. See [cancelled during the commit](features/database.md#cancelled-during-the-commit).
- An event handler can be cut off when the process stops. The handlers of a cancelled call may still be running after the
  call has ended, and nothing limits how many or how long. An app that stops waits up to 10 seconds for them. Give a
  handler a time limit of its own, and send work that must not be lost as a [job](features/jobs.md).
- An in-memory SQLite database is lost when a statement on it is cancelled
  ([configuring in code](configuration.md#configuring-in-code)).
- Turning `organizations` on in a project that already has rows needs
  `panther organizations:backfill --name NAME` (`panther migration:create` refuses and says so);
  it puts every row and user in one organization.
- Organization isolation holds for what goes through Bast's model API in a context. Raw SQL and
  statements you build yourself on the session are not filtered or checked
  ([tenant isolation](architecture/tenant-isolation.md#what-you-can-still-get-wrong)).
- A read-only action (`mutates = False`) cannot write through its session, the session's connection
  included ([writes are noticed](architecture/transactions-and-events.md#writes-are-noticed-not-declared)).
  On MySQL, MariaDB, SQLite and SQL Server that rests on reading the SQL, so a function that writes
  (called from a `SELECT`) is not caught there; on PostgreSQL the database refuses it. A connection you
  open yourself from the engine, and the driver's own connection (`get_raw_connection()`), are outside
  any context and not checked. Some reads are refused because they look like writes: a row lock,
  transaction control other than a savepoint, and a column or function named like a write word or, on SQL Server, a
  lock hint, that the database lets go unquoted (`merge` on MySQL, `serializable` on SQL Server; `t.serializable` is fine). PostgreSQL with `standard_conforming_strings = off`
  (not the default since 9.1) is not supported: its SQL is read as if the setting were on. A function
  of your own (or a built-in that runs SQL from a string that Bast does not know) that changes the session (calls `set_config(..., false)` or takes a session advisory
  lock) runs in a read-only action on PostgreSQL: `READ ONLY` allows it, and the state stays on the
  pooled connection for its next user. `set_config(..., true)` (transaction-local) is refused like
  `set_config(..., false)`, and so is `pg_notify`: set the session up, or notify, in a mutating action.
- Bast sets no transaction isolation level and has no optimistic locking: two actions that read then write
  the same row race, and the last one wins. SQL Server must have `READ_COMMITTED_SNAPSHOT` on.
- Without `DATABASE_LOCK_TIMEOUT`, lock waits are not limited on PostgreSQL and SQL Server (SQL Server
  waits forever). A lock timeout is a `503` (`Busy`).
- The audit entry is written after the action's transaction, so the change and its entry are two commits.
  A crash between them leaves a change with no entry, and a failed audit write after a successful commit
  is an error for a caller whose change stuck ([pipeline](architecture/action-pipeline.md#9-audit)).
- A policy sees the first record parameter only. Further record parameters are scoped and
  organization-filtered, but not policy-checked.
- Events are in process and at most once: a crash between the commit and the dispatch loses them, and a
  failing handler is logged and swallowed. A handler registered with `queued=True` runs as a job when
  `jobs` is on, but the event is still lost if the process crashes after the commit and before the queue
  write (there is no outbox), queued handlers have no ordering, and a hand-built
  `dispatch([(name, payload)])` does not reach them ([durable handlers](features/events.md#durable-handlers)).

## Auth

- Login, registration and password reset are rate limited only with the `rate_limits` feature on. Registration
  reveals whether an email is already registered.
- With the feature on, the built-in per-email limits on `login` and `request_password_reset` count every
  attempt, not only failed ones, from any address. Someone who knows a user's email can keep that account
  refused at sign-in and password reset for as long as they keep trying. To trade some of that protection for
  availability, override `login` with `by=("input:email", "ip")` and keep `fail="closed"` (see
  [the built-in auth limits](features/rate-limiting.md#the-built-in-auth-limits)). Counting only failed
  attempts is planned.
- No cookies or sessions on the API (the [cookie sign-in](features/sign-in.md) is for pages only), no federated login (Google, GitHub, SAML), no multi-factor
  authentication. See [Not in Bast yet](project/not-yet.md). A cross-site guard, on by default, refuses
  state-changing requests a browser marks as sent from another origin, a sibling subdomain included
  ([CSRF](how-to/csrf.md)). It covers `/api`, every path under `/api/` (a feature module's route there
  included), `/graphql` and, with `storage`, every path under `/storage/`. It does not cover any other path: not `/mcp`
  (which has its own `Origin` check), not `/health`, not `/oauth/` or `/.well-known/` (`oauth`), and not a route a feature module adds elsewhere.
- Replacing a leaked `APP_KEY` refuses every access token it signed (clients refresh). A planned rotation does not: see [Rotating `APP_KEY`](deployment/configuration.md#rotating-app_key).
- Email verification has its own limits (access tokens and API keys are not re-checked, rare deadlocks
  under concurrent confirms): see [Email verification](features/auth.md#email-verification) and the
  auth [limitations](features/auth.md#limitations).
- Policies can answer "may this actor touch this record?" only. They get neither the input values nor the
  request. Check input-dependent rules in `handle`.

## Jobs and mail

- Mail is sent through named mailers (`config/mail.py`, `MAIL_MAILER`). Without the `jobs` feature it is
  sent in the request after the commit: a slow provider shows up as request latency, and a failed
  send is logged, not raised. With `jobs` it is queued on the `mail` queue (which `panther worker`
  serves by default) and retried; the queued message is encrypted with a key from `APP_KEY` (which
  `mail` with `jobs` therefore requires), and mail jobs are not audited. A queued message's attachments are capped at 10 MiB. See
  [Mail](features/mail.md).
- Jobs: a planned `APP_KEY` rotation keeps queued jobs valid; replacing a leaked key parks the jobs it
  signed as `EnvelopeRejected` until you review each with `jobs:reseal`. Delivery is at least once: a job whose worker dies is
  run again, so write jobs that can safely run twice. A job queued from an action is queued after
  the commit; if Redis is down at that moment the job is lost and the failure is logged. A read-only
  action (`mutates = False`) cannot queue a job that writes (`ConfigurationError`, audited like a
  refused write); it may queue a job that is itself `mutates = False`. Jobs are
  signed, not encrypted (mail jobs and secret inputs excepted, see [secret inputs](features/jobs.md#secret-inputs)): their inputs sit in Redis as plain JSON, and the status records are not
  signed (only the jobs themselves are). Without `APP_KEY` nothing is signed: anyone who can write to Redis can run any job as a system actor with every role, so keep Redis private. A job queued from an event handler runs as the system actor `dispatch` (every role, no organization), not as the user whose action raised the event. `QUEUE_DRIVER=memory` keeps jobs in the process that queued
  them and runs nothing by itself: only `run_pending()` (tests and scripts) runs them. It is not for production, and `panther worker` refuses it. The Redis
  queue needs one Redis or Valkey 7+ server, not a cluster, and the clocks of worker hosts must
  agree to well within `JOB_VISIBILITY_MARGIN` (30 seconds). There are no job priorities.
  Recurring jobs are queued at most once per fire (see
  [Scheduling](features/scheduling.md#recurring-jobs)); the hosts running `panther scheduler` must
  keep their clocks within two hours of each other.
- A job's [chunked commits](features/jobs.md#chunked-commits) (`ctx.chunks`) are at least once, not
  exactly once: the checkpoint is written to Redis after the chunk commits, so a worker that dies in
  between does that chunk again on the retry. One chunked loop per attempt; the rows must be the same,
  in the same order, on every attempt; and the time limit still covers the whole attempt.
- A timeout cancels a job at an `await`. Synchronous work that blocks the event loop is not interrupted
  by it.
- A crash between the commit and the queue write loses the job, and Bast has no outbox. See
  [where a job can still be lost](architecture/jobs.md#where-a-job-can-still-be-lost).

## Storage

- Storage links are secrets that access logs record, and local upload links can be reused until they
  expire: see [Storage](features/storage.md).
- Files sent to an action ([Uploads in actions](features/storage.md#uploads-in-actions)):
    - No resumable or chunked uploads. A file sent inside the request is capped, with the rest of the
      request, at `REQUEST_UPLOAD_MAX_BYTES` (10 MB); larger files go by upload link.
    - MCP tools take upload references only: no file bytes (no base64 in tool arguments).
    - An upload reference can be used again until it expires (`UPLOAD_REFERENCE_LIFETIME`, 24 hours by
      default). There is no record of spent references.
    - Files uploaded by link and never used are not cleaned up: leave them to a bucket lifecycle rule.
    - `REQUEST_UPLOAD_MAX_BYTES` caps multipart bodies on REST routes whose action takes an `Upload`,
      and multipart GraphQL requests. Every other body is capped at `REQUEST_MAX_BYTES` (1 MiB).
- Disks come from `config/storage.py` with two drivers, `local` and `s3`. There is no way to register a
  disk of your own ([extension points](architecture/extension-points.md#custom-disks)).
- A disk you create yourself does not get the per-organization `org-<id>/` prefix. `disk(unscoped=True)`
  is the whole disk with paths as given.

## Operations

- Rate limits ([Rate limiting](features/rate-limiting.md)) are opt-in. The memory store counts per process, so each
  worker has its own allowance; use Redis in production, a single Redis or Valkey server, not a cluster. Failed
  credentials (a bad token or API key) are refused with `401` before the limiter runs and are not counted. Jobs,
  `run_action` calls, storage links and `/health` are never limited.
- Per-address limits count an IPv6 client per `/64`, so a holder of a larger allocation (a `/48` holds 65,536
  of them) gets that many separate allowances. They are no defence against large allocations or botnets; keep
  a limit at the proxy or the network edge too.
- With no peer address (a server on a unix socket behind a proxy), every client counts as one address and a
  per-address limit applies site-wide. Connect the proxy over TCP.
- The Redis key prefix of the rate limiter is fixed (`bast:rl:`): give each app its own Redis database.
- The cache ([Cache](features/cache.md)) is opt-in. The memory store is one process: entries and invalidations are
  not shared between workers, so use Redis in production. Automatic invalidation sees ORM writes, not raw SQL. A
  store that cannot be reached is a miss, and an invalidation it did not take leaves entries until their TTL.
  Only reads can be cached, and GraphQL runs an action whose result holds records uncached. It has not been
  tested on Redis Cluster.
- CORS is built in and closed by default ([how](how-to/cors.md)). The cross-site guard is built in and on
  by default ([how](how-to/csrf.md)). Action middleware cannot use the
  database, does not run for jobs, and cannot change an action's input or result.
- JSON is nested at most `REQUEST_MAX_JSON_DEPTH` (64) arrays and objects deep, on every door (REST, GraphQL over
  HTTP and the WebSocket, `/realtime`, `/mcp`): deeper is refused before it is decoded. There is no per-field depth.
- Every request body is capped: at `REQUEST_MAX_BYTES` (1 MiB) on every door, at
  `REQUEST_UPLOAD_MAX_BYTES` (10 MB) for multipart bodies on upload routes and GraphQL, and at the link's own
  `max_bytes` on a signed upload link. One cap covers the whole body: there is no per-action or
  per-field limit. An oversized body is refused (`413 too_large`) before the caller is resolved and is
  **not audited**: no caller is known yet, and auditing it would let anyone without credentials fill
  the audit log. It shows only as a `413` in the access log and the request metrics.
- Bast sets no limit on how long a request or action may run, or on how slowly a body may arrive: set
  them in the proxy in front.
- `GET /health` answers `{"status": "ok"}` and checks nothing: not the database, not the queue. It tells
  you the process is up and nothing more. With the `observability` feature on, `GET /ready` checks the
  database and Redis (when `jobs` uses Redis) and nothing else: not workers, the scheduler, mail or storage.
- Bast uses Python's `logging`. `bast.logging` gives JSON logs with no feature; a request id, HTTP and
  action spans and metrics, job spans and job metrics come with the opt-in `observability` feature. The
  spans and metrics record nothing until your app sets up an OpenTelemetry SDK; the request id does not
  need one. Server errors are
  logged on the `bast.rest` and `bast.graphql` loggers with their traceback; their messages are never
  sent to the client. [Error reporting](deployment/error-reporting.md) sends errors to Sentry, an OpenTelemetry
  backend or a reporter of your own; it does not send traces, and collects no breadcrumbs or sessions.
- The build does not check that the database or Redis is reachable, that migrations have been applied, or
  that the credentials of a mail provider or storage bucket are valid. Those fail on first use. (An
  unreachable database at start-up is a warning, not a refusal.)
- One worker is what the benchmark measured, and `panther run` starts Granian with its default worker
  count. For more workers, start Granian yourself. See [performance](architecture/performance.md#granian).
