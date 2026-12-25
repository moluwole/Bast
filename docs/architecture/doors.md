# REST, GraphQL, MCP and WebSocket doors

Bast serves every action through two doors, REST and GraphQL (an app may [turn one off](#turning-a-door-off)). Neither is hand-written per action.
Both are generated from the same list of `ActionSpec`s when the app is built, and both call
`run_action` ([the pipeline](action-pipeline.md)). This page says how the generation works, what the
two doors have in common and where they differ.

Two more doors exist behind features:

- With the [`mcp` feature](../features/mcp.md) on, a third door serves the actions marked as tools at
  `/mcp`. It resolves the caller the same way and calls the same `run_action`, with `via = "tool"`.
- With the [`realtime` feature](../features/realtime.md) on, a fourth door, a WebSocket at `/realtime`,
  serves any served action as a `call` message, and pushes records and topics to subscribers. It
  resolves the caller from the first message (`auth`) and again on every call, and runs the same
  pipeline with `via = "websocket"`. It is the only door that is not a request and a response: see
  [the WebSocket door](#the-websocket-door). The same feature serves GraphQL subscriptions over a WebSocket at
  `/graphql`: see [Subscriptions](#subscriptions).

Source: [`doors.py`](https://github.com/moluwole/Bast/blob/main/src/bast/doors.py),
[`rest.py`](https://github.com/moluwole/Bast/blob/main/src/bast/rest.py),
[`graphql.py`](https://github.com/moluwole/Bast/blob/main/src/bast/graphql.py).

```mermaid
flowchart LR
    spec[(ActionSpec list<br/>served actions)] --> plan["plan_routes<br/>rest.py"]
    spec --> schema["build_schema<br/>graphql.py"]
    plan --> routes["Starlette routes<br/>under /api"]
    schema --> gql["POST /graphql"]
    routes --> shared["resolve_caller<br/>doors.py"]
    gql --> shared
    shared --> run["run_action<br/>pipeline.py"]
```

## Turning a door off

Every app serves both doors unless it says otherwise. An app whose clients use only one of them can turn
the other off, so there is no second door to guard, test and keep in step:

```python
# config/app.py
features = ["database", "auth", "organizations"]
doors = ["graphql"]  # no REST door; "rest" alone would turn GraphQL off
```

`Bast(doors=["graphql"])` does the same in code, and wins over the file (read like `middleware`: an app
given `features=[...]` without a `config_package` reads no file). Leaving `doors` out means both,
`["rest", "graphql"]`, so an app that never sets it is unchanged. `doors = []` turns both off: an app
that serves its actions only over MCP or the WebSocket door.

What changes when a door is off:

- **None of its routes is served.** With REST off none of its routes is mounted under `/api`, so every
  `/api/...` path, with any method and any query string, is the app's plain `404 not_found`, never a
  `405`, `401` or `403`. With GraphQL off, `/graphql` is a `404` (`GET` too, with the GraphiQL playground
  on, and `bast run` prints no playground URL), and the GraphQL subscriptions WebSocket at `/graphql` is
  not served either. A closed door is kept over those paths, so a page with path parameters
  (`@page("/{name}")`, `@form("/{a}/{b}")`) never catches them. The GraphQL schema is still built (its
  names are still checked); the REST routes are not even planned, so a REST route clash does not stop a
  GraphQL-only app.
- **A CORS preflight is still answered.** With CORS on, `CorsLayer` answers a preflight (`OPTIONS` with
  `Access-Control-Request-Method`) before any routing, for any path, as it does for a path the app never
  had: a preflight to `/api/...` with REST off gets its `204`, and the request itself is the `404`.
- **Everything scoped by door follows.** `Bast.doors` is the action doors on and `Bast.served_doors` every
  door served (the names `Middleware(doors=...)` takes). The cross-site guard covers only the doors served
  (none at all when it serves neither door nor `storage`), and a `Middleware(doors=["rest"])` in an app
  without REST is a start-up error. So is `Middleware(doors=["rest", "graphql"])` with either one off,
  as for a door whose feature is off: list only the doors the app serves.
- **GraphQL subscriptions stop.** With GraphQL off and `realtime` on, no subscription message is queued
  for a save or an emitted event, and start-up logs one warning naming the subscriptions not served.
  The WebSocket door (`/realtime`) and its channels work as before.

What does not change:

- **The actions.** The same served actions run, with the same caller steps, policies and audit, on every door
  still on. Caller steps belong to the `auth` and `organizations` features, not to REST, so the MCP door
  (`mcp`) and the WebSocket door (`realtime`) work the same with REST off.
- **`/health`** is always served. `mcp`, `storage` (its signed links) and `realtime` (`/realtime`) follow
  their features, not `doors`.
- **`/api` stays reserved** for pages (`views`): a page still may not take `/api`, so turning REST back on
  can never shadow one.

Nothing in Bast needs the REST door. What needs which door:

| Needs | Door |
|---|---|
| GraphQL subscriptions (`realtime` with subscription actions) | GraphQL |
| `ETag` and `304` on reads (`cache`) | REST: GraphQL answers every read in full |
| A rate limit with `doors=("rest",)` | REST: with REST off it could never count, so a limit whose doors meet none the app serves, and name one turned off, is a start-up error (an app serving no rate-limit door at all, `doors = []` without `mcp`, `realtime` or `views`, keeps Bast's own limits) |

Start-up refuses, with a `ConfigurationError` that says where the value came from: anything but a list
or set of door names (a bare string like `"graphql"` too, or a generator), an unknown name, a name listed twice, `"health"`
(always served), and `"mcp"`, `"storage"` or `"realtime"` (each is turned on or off in `features`).

In tests, `TestClient.call` goes through REST by default, or through GraphQL when the app serves no REST
door, so a GraphQL-only app's tests need no `via=`. Asking for a door that is off (`via="rest"`, or
`graphql()`, `graphql_socket()` and `subscribe()` with GraphQL off) is a `LookupError` that says the
door is turned off, and `bast.testing.doors_for` lists only the doors on.

## What the doors share

[`doors.py`](https://github.com/moluwole/Bast/blob/main/src/bast/doors.py) holds the logic that must
not differ between doors:

- **Which actions are served:** every registered action that is not `internal`, whose `requires`
  features are on and whose `excluded_by` features are off.
- **Caller resolution:** headers to actor and organization, including the organization header rules,
  the `public` policy case and the audit of a refused caller. See the [request
  lifecycle](request-lifecycle.md#5-resolve-the-caller).
- **Error details:** the `details` of a validation error are built by one function, so a client sees
  the same shape over both doors.

Everything after the caller is resolved is the pipeline. The consequence is the main promise of
Bast: **there is no second code path for a policy to be missing from.** If a rule holds over REST, it
holds over GraphQL, because both reach the same `policies.check` call.

## Numbers on each door

A number keeps its type on every door, and no door rounds it, cuts it short or turns it into a float
without telling you. The type is chosen by the annotation (see [Numbers](../models.md#numbers-bigint-int32-and-asstring)
on the models page):

| Python | GraphQL | Sent out (every door) | Taken in |
|---|---|---|---|
| `int` | `Int` (32 bits) | a JSON number; on GraphQL a value past 32 bits fails the field (`internal_error`, naming `Type.field`), and a mutation saves nothing | a JSON integer; on GraphQL past 32 bits is refused (`bad_request`) |
| `BigInt` | `BigInt` | a string of base-10 digits, from -2^63 to 2^63 - 1 | a string of digits or a JSON integer, within 64 bits |
| `Decimal` | `Decimal` | a decimal string, never with an exponent (`Decimal("1E+3")` is `"1000"`); a model field's at its [declared places](../models.md#decimal-digits-and-places) (`"1.2000"`) | a decimal string or an integer; see below for a JSON number with a fraction. A model field's create and update refuse more places or whole digits than it declares |
| `Annotated[Decimal, AsString]` | `String` | a decimal string, as for `Decimal` | as for `Decimal` on REST, MCP and the WebSocket; a string on GraphQL |

A refusal names the argument or variable and the rule, never the value: "Argument 'total': a Decimal is a
decimal string or an integer", "Variable '$count': an Int is a whole number from -2147483648 to 2147483647".

### Identifiers on each door

A `bast.Id` is a `str` that GraphQL types as `ID`; see [Identifiers](../models.md#identifiers-id). The doors differ in
one value, a number:

| Sent for an `Id` | GraphQL | REST, MCP and the WebSocket |
|---|---|---|
| a string, `"007"` or `""` | the same text | the same text |
| an integer, `5` | the text `"5"`, as GraphQL's specification asks of an `ID` | refused (`validation_error`) |
| `5.0` | the text `"5"` in a variable; refused (`bad_request`) when written in the query | refused (`validation_error`) |
| `5.5`, `true`, a list, an object | refused (`bad_request`) | refused (`validation_error`) |

A number sent with a point or an exponent is read as a float, so a large one can arrive changed: send a string.
A public id's `ID` arguments take an integer the same way. The JSON Schema of an `Id` is a `str`'s, `{"type":
"string"}`. A multipart form value for one is kept as text, so `123` in a form is `"123"`.

### One type, three doors: a decimal sent as a JSON number

The schemas document a decimal string: GraphQL's `Decimal` scalar, and `{"type": "string", "format":
"decimal"}` in an MCP tool's `inputSchema` and `outputSchema`. Send `"12.50"`. The doors differ only in what
they do with a JSON number that has a fraction, such as `12.50`:

- **GraphQL refuses it**, as a literal (`total: 12.50`) or in a variable. An integer (`total: 12`) is
  accepted. A variable for a `Decimal` argument is declared `Decimal`, not `String`.
- **REST, MCP and the realtime WebSocket accept it and read it exactly, from its text**, never through a
  float: `12345678901234567.89` arrives as `Decimal("12345678901234567.89")`. This holds for a JSON body, a
  multipart body's `_json` part and its form fields, MCP tool arguments, and the `input` of a WebSocket `call`,
  for an action whose input holds a `Decimal` anywhere (a parameter, a nested model, a list). A `float` field,
  and an `Any` or `dict` value, in the same input still receives a float, made from the number's text once. An
  action that takes no `Decimal` reads its body as before, and so does every other WebSocket message.
- **A union that holds a `Decimal` reads the number as Pydantic reads a float there.** `float | Decimal` gets
  the float, and `Decimal | str` or `Decimal | int` the exact `Decimal` (for `int | Decimal`, a whole number such
  as `1.0` is the int `1`). Declare the field `Decimal` (or `Decimal | None`) for an exact decimal. A validator
  that runs before its type (`BeforeValidator`) sees the float too, which keeps the number's text (`str()` gives
  it), and a strict `Decimal` field refuses a JSON number, as before.
- A query-string or path parameter is text, so a `Decimal` there is read exactly too.

The action always receives an exact `Decimal`.

**The exact read has a limit.** For an action that takes a `Decimal`, a body may hold at most 131,072
containers (`{` and `[`) plus JSON numbers with a fraction or an exponent (`12.50`, `1E+3`), counted outside its
strings. On multipart the count is per form field or `_json` part, and a refusal names the field (`details`:
`{"<field>": "Too many values"}`). A decimal sent as a string (`"12.50"`) does not count, nor does any text inside a string; when the body
holds an integer too long for 64 bits (20 digits, or a minus and 19), every number counts. That is roughly 65,000 ledger lines of
`{"amount": 12.50}`. The count is of the whole body or frame, so a door's own wrapping counts too and the limit
falls a little differently on each: for `{"values": [1.5, ...]}`, REST reads 131,070 numbers, the WebSocket
131,069 (its `call` message is one more object) and MCP 131,068 (its JSON-RPC `params` and `arguments` are two).
The WebSocket counts the whole `call` message, and only one within
`REALTIME_MAX_MESSAGE_BYTES` (64 KiB by default) gets that far: a larger frame closes the connection `1009`
first, before any count. Past the limit, the body is refused, never read through
a float: REST answers 422 `validation_error`, MCP error `-32602`, and the WebSocket an `error` answering that
call (`validation_error`, the connection stays open), all with "The request body holds too many values to read its
decimals exactly". The refusal repeats no value from the body or message. The limit keeps the exact read no slower than reading
the costliest ordinary 1 MiB body, and it is not a setting: send fewer lines per call, or send the decimals as
strings. A body with no such number outside its strings and no integer too long for 64 bits is read as any other
body and not counted, and so is the body of an action that takes no `Decimal`. An integer too long for 64 bits
alone sends a body to the exact read, where it is counted. Numbers read for a union that holds a `Decimal`
(`Decimal | int`, `float | Decimal`) or for a `Decimal` with a validator before it cost more to read, so an input
may hold at most 8,192 of them; past that it is refused with the same answer. An integer is never counted.
A number a `Decimal` cannot hold (`1e-99999999999999999999`) is invalid input, a validation error naming the field,
even in a union of number types (`Decimal`, `int`, `float`, `bool`, `None`) whose other arm would take it:
`Decimal | int` does not read it as the integer 0. Not yet covered: a union with a validator around it or a
non-number arm (`Decimal | int | str`, `Decimal | datetime`, `Decimal | Literal[0]`), and a GraphQL union argument,
which is typed `JSON`; these still read the number through a float (17tnw2buzqp).

**A `Decimal` is at most 1,000 characters written out.** The length is that of the text a door sends for it
(`1E+3` is `"1000"`), sign and point included, and it is computed from the value's digits and exponent
(`bast.serialization.decimal_text_length`), never by writing it, so `1E+999999999` is refused as fast as `1E+1001`.
Exactly 1,000 is accepted and 1,001 refused (`DECIMAL_TEXT_MOST`), on the way in and on the way out:

- **An input** past it is a validation error that repeats no value: on REST (a JSON body, a multipart field, a
  query parameter), MCP and the WebSocket's `call`, 422 `validation_error` (MCP's tool error, the WebSocket's
  call error) with "A Decimal is at most 1000 characters written out, without an exponent" at its location in
  `details`. The check is the pipeline's, after validation, for each `Decimal` the input holds in a model, a
  dataclass, a dict (as a key or a value), a list, a deque, a tuple (a named tuple included) or a set, and an
  `AsString` value; a `Decimal` inside another class under `Any` is not met, and is still refused if a result
  writes it. GraphQL's `Decimal` scalar refuses it first, `bad_request` naming the argument or variable.
  A call from code (`via="internal"`) or a job is the app's own input and is not checked.
- **A result** past it (a value the action computes) is an `internal_error`, as any result that does not match
  its declared type (`ResultMismatch`, naming no value), on every door.

A model's `Decimal` field never comes near it (18 digits). Like the exact read's limit, it is not a setting: it
keeps one request from costing far more than another. `NaN`, `sNaN` and `Infinity` are refused on the way in.

## REST

Every route is under `/api`. `{plural}` and `{name}` are kebab-cased (`order_items` becomes
`order-items`).

| Action | Method and path | Success |
|---|---|---|
| Generated list | `GET /api/{plural}` | 200, a page |
| Generated get | `GET /api/{plural}/{id}` | 200 |
| Generated create | `POST /api/{plural}` | 201 |
| Generated update | `PATCH /api/{plural}/{id}` | 200 |
| Generated delete | `DELETE /api/{plural}/{id}` | 204, empty body |
| Your action with a record parameter | `POST /api/{plural}/{id}/{verb}` | 200 |
| Your action with a `path` | `POST /api{path}` | 200 |
| Any other action | `POST /api/{name}` | 200 |

Rules that follow from the code:

- **One route per action.** Two actions that could match the same method and path are a
  `ConfigurationError` at build time that names both. A path with a `{` or `}`, a `//`, or a bare `/`
  is refused too.
- **The URL id fills the first record parameter.** It must match `[0-9]{1,18}`; anything else is
  `404 not_found`. The same field in the body or the query is `422`.
- **`GET` and `DELETE` read query parameters** (each at most once). **`POST` and `PATCH` read a JSON
  object body.**
- **A non-mutating custom action is still a `POST`.** `mutates = False` makes its context read-only
  (and stops it being audited by default). It does not change its method. Only the generated list
  and get routes are `GET`.
- **Pages** are `{"items": [...], "next_cursor": "..." | null}`. The cursor is passed back as the
  `after` query parameter, and `first` sets the page size (see [performance](performance.md#paging)).
  A model with `Meta.pagination = "offset"` takes `page` and `page_size` instead and answers
  `{"items": [...], "total_count": ..., "page": ..., "page_size": ..., "has_next_page": ...}`, as does an
  action returning an `OffsetPage`.

The steps from socket to response are in the [request lifecycle](request-lifecycle.md).

## GraphQL

[`graphql.py`](https://github.com/moluwole/Bast/blob/main/src/bast/graphql.py) builds one Strawberry
schema from the specs. It is served at `POST /graphql`.

### Naming

Field and argument names are camelCase (`customer_id` becomes `customerId`).

| Action | Root | Field |
|---|---|---|
| Generated list | `Query` | `<plural>(first, after, <filters>)`, returning `<Type>Page!`; with `Meta.pagination = "offset"`, `<plural>(page, pageSize, <filters>)`, returning `<Type>OffsetPage` |
| Generated get | `Query` | `<singular>(id)`, returning `<Type>!` |
| Any other action that does not mutate | `Query` | `<camelName>(<inputs>)` |
| Every mutating action, generated create, update and delete included | `Mutation` | `<camelName>(<inputs>)` |
| A model change a model opted into (`Meta.subscriptions`), with `realtime` | `Subscription` | `<singular>Created`, `<singular>Updated(id)`, `<singular>Deleted(id)` (`id` optional on updated, required on deleted) |
| An event declared with `graphql.subscription(...)`, with `realtime` | `Subscription` | its `field=`, or the event name in camelCase |

So the `Query` and `Mutation` split follows `mutates`, not the HTTP method. `<Type>Page` has `items`
and `nextCursor`. `<Type>OffsetPage` has `items`, `totalCount`, `page`, `pageSize` and `hasNextPage`, and is
also the type of an action returning `OffsetPage[<Type>]`. A page of a result class is named after the class in the
same way (`MemberRowPage`), or as `bast.graphql_name(page=, offset_page=)` says. For the generated get, update and delete, `id` fills the first record parameter.
Other actions take their record parameters as `<param>Id`. An action that returns nothing answers
`true`. A result that is a Pydantic model, a dataclass or a `TypedDict` is an object type named after the class (see below). Any other result that is not a model, a page or a scalar is the `JSON` scalar.

Two fields or types with the same name are a `ConfigurationError` when the schema is built.

Every root field is nullable, so one failing field does not erase the data of its siblings.

### Types

- A model is an object type with its output fields. `Decimal` is the `Decimal` scalar, `BigInt` the
  `BigInt` scalar, `int` is `Int` (32 bits), datetimes are `DateTime` in the REST spelling, JSON dicts are
  `JSON`, a `Literal` is `String`. Arguments, input object fields, filters and typed results use the same
  scalars. See [Numbers on each door](#numbers-on-each-door).
- A relation becomes a field when the target model is itself served through a `get` or `list`:
  belongs-to as a nullable object, has-many as a nullable list of at most `max_page_size` records.
- **Typed results.** A Pydantic model (not a Bast model or a `RootModel`), a dataclass or a `TypedDict` in an
  action's return annotation is an object type named after the class, with camelCase fields that are non-null
  unless the type is optional. A Bast model inside it keeps its output fields and its relations run the
  policies of the caller. REST, MCP and the WebSocket render the same declared type, and a value that does
  not match it is refused as `internal_error` on every door. A `Page` or `OffsetPage` of such a class, as an
  action's whole result, is typed and checked by its rows. See [typed results](../how-to/rest-and-graphql.md#typed-results-payloads-value-objects-and-read-models).
- **Typed inputs.** An argument annotated with a Pydantic model (not a Bast model or a `RootModel`) or
  a `TypedDict` becomes an input object type named `<ClassName>Input`, once per class however many
  actions use it. Lists and nested objects work. Constraints stay with the Pydantic model, so
  validation errors carry the same `details` as over REST.
- **Where a type has no GraphQL shape,** it stays `JSON`: `dict` annotations, a class with a custom serializer, a union of
  object classes, a class whose names are not valid GraphQL names, and a field that would close a cycle of required object fields (it stays
  non-null `JSON`, because GraphQL refuses a type that no finite value can fill).

### Relation fields run the policies again

A relation field loads the related records in a new, ordinary context for the same actor and
organization as the field that produced the parent. The organization filter and the target model's
scopes apply as they do to a top-level query, and the target's own `get` (or `list`) policy is
checked too. A record hidden by either resolves to `null`. A relation does not leak what a direct
query would refuse. A load the database refuses as busy (a lock wait that timed out, or a statement
stopped at its bound) resolves each of its rows to `null` with a `busy` error, retryable: the same
refusal an action answers as `busy`. Any other failure is `internal_error`.

Relation fields load in batches. Within one root field, the parents of a relation at one level
are collected and the relation is read with one query for all of them, not one query per parent. A
list of 100 notes that each ask for `notebook { name }` reads the notebooks with one query. Nested
relations cost one query per relation per level. A query only splits when the keys do not fit in one
chunk (at most 500 keys for a belongs-to, 50 parents for a has-many, fewer when a policy scope adds many
values of its own, so a query stays under the database's bind-parameter limit). Hidden fields and the has-many cap (`MAX_PAGE_SIZE` records per parent, by id) apply
as before. When a policy refuses one related record, that record is `null` with its own error and its
siblings are unaffected.

Each root field has its own loaders, and they keep nothing after the field is done. A later root field
in the same mutation reads what the earlier ones wrote. Relation loads run one batch at a time within
a request, each taking one of the request's `GRAPHQL_MAX_CONNECTIONS` turns (see the limits below).

### Limits

| Limit | Setting | Default | What happens past it |
|---|---|---|---|
| Selection depth | `GRAPHQL_MAX_DEPTH` | 10 | Refused before anything runs, `bad_request` |
| Root fields (aliases and root fragments included) | `GRAPHQL_MAX_ROOT_FIELDS` | 20 | Refused before anything runs, `bad_request` |
| JSON nesting of an HTTP body or a WebSocket message (arrays and objects from its root; `variables` included) | `REQUEST_MAX_JSON_DEPTH` | 64 | Refused before the JSON is decoded: `400 bad_request` on `POST /graphql`, closed `4400` on the WebSocket. An HTTP body must be UTF-8 |
| Document size of an HTTP request (the `query` string, UTF-8 bytes; variables not counted) | `GRAPHQL_MAX_DOCUMENT_BYTES` | 65536 | Refused before parsing, `bad_request` |
| Lines in a document (`\n`, `\r` and `\r\n` each end one, inside a block string too) | `GRAPHQL_MAX_DOCUMENT_LINES` | 5000 | Refused before parsing, `bad_request` |
| Tokens in a document (names, punctuation, values and comments; a string or a comment is one token, commas and whitespace are none) | `GRAPHQL_MAX_TOKENS` | 1000 | Parsing stops at the first token over: refused before validation, `bad_request` |
| Selections once fragments are expanded (fields, fragment spreads, inline fragments) | `GRAPHQL_MAX_SELECTIONS` | 600 | Refused before validation, `bad_request` |
| Overlapping pairs: two fields with one response name, two fragment spreads, or a field and a fragment spread, at one place | `GRAPHQL_MAX_OVERLAPS` | 1000 | Refused before validation, `bad_request` |
| Relation loads per request | `GRAPHQL_MAX_RELATION_LOADS` | 2000 | Further relation fields resolve to `null`, with a `bad_request` error |
| Database connections held at once | `GRAPHQL_MAX_CONNECTIONS` | 1 | Nothing is refused: root fields and relation loads wait their turn inside the request |
| Subscriptions per WebSocket connection | `GRAPHQL_MAX_SUBSCRIPTIONS` | 20 | The `subscribe` is answered `error`, `bad_request` |
| Document size of a WebSocket `subscribe` (UTF-8 bytes) | `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` | 8192 | The `subscribe` is answered `error`, `bad_request`, before parsing or validation |

The tokens, selections and overlaps limits bound the work of reading a document, on HTTP and on the WebSocket
alike (one schema, one check).
graphql-core parses and validates a document on the event loop, and validation compares every pair of fields that
share a response name at one place in the response, every pair of fragment spreads there, and every field against
every fragment spread there, fragments expanded.
That grows with the square of the pairs, not with the document's size: 263 fragments of `x: id`, spread into one
selection, fit in 8 KiB and took a large part of a second. So Bast counts before it validates. A selection is a
field, a fragment spread or an inline fragment, counted in every operation and every fragment definition, and a
fragment counts again wherever it is spread; each operation and fragment definition counts four more, about what
validation spends on one, so a document holds at most 120 definitions of one selection each. A place is one point of the response, where the fields of one
response name merge: `{ a { x } a { x } }` has two places with one pair each. At the defaults, the slowest document
let through validates in about 7 ms of the loop thread's CPU time (Apple M-series; a shared CI runner running the
test suite in parallel takes about four times as long), and counting a refused one takes under a millisecond. One
selection may hold 25 spreads of one-field fragments before its pairs pass the default.
GraphiQL's introspection query uses about 500 of the 600 selections and under 200 of the 1000 tokens. Parsing is still linear in the document's
size, and one comment or string is one token however long, so `GRAPHQL_MAX_DOCUMENT_BYTES` bounds what is parsed:
64 KiB of text in a block string is answered in about 5 ms. Line breaks cost more, because graphql-core builds a block
string a line at a time: 64 KiB of them took about 12 ms. `GRAPHQL_MAX_DOCUMENT_LINES` keeps such a document near
the cost of text. It is checked by each door, after its cap on bytes, by counting the breaks as graphql-core does;
a document over either cap is never parsed. Escapes in a quoted string (`"\n\n"`, on one line) cost about as much as
line breaks did, and only the cap on bytes bounds them. The limit is on the document, not on `variables`: a long text sent as a
variable is not counted. A subscription sent over HTTP is refused after one
parse, before validation. Validation reports at most 100 errors, and each is located in the document by bisecting
a table of its line breaks rather than by scanning it from the start (for an error at several nodes, such as a
name defined twice, Bast replaces graphql-core's `get_locations` to do the same), so a document padded with newlines (which
are not tokens) costs no more than one without them. Its "Did you mean" suggestions, which compare an unknown name
with every name of its type, are only computed with `DEBUG` on. A fragment name defined twice is an error, but
validation reads both definitions, so both are counted.

The limits bound the shape of a query. They are not a cost model: a query within them can still ask
for 2000 relation loads. `GRAPHQL_MAX_RELATION_LOADS` counts relation fields resolved, not queries run,
so batching does not change what it counts. Pagination caps (`MAX_PAGE_SIZE`) apply per list.
Query root fields run concurrently, but each root field's database work (its caller lookup and its
action) and each relation batch takes one of the request's `GRAPHQL_MAX_CONNECTIONS` turns, so however
many root fields a query has, one request never holds more connections than that. The setting is refused above the pool size;
keep it below, since a value equal to the pool lets one request hold every connection.

### What the GraphQL door does not do

- **No batching.** One operation per request.
- **No guessing which operation.** A document may define several operations, but then `operationName` must
  name the one to run, as GraphQL over HTTP asks. Without it the request is answered 400 `bad_request` (a
  WebSocket `subscribe` is answered `error`, `bad_request`) before an operation is picked: nothing is
  validated, no policy is checked, no action runs. A document of one operation needs no name.
- **No `GET` queries.** The door is `POST` with a JSON body only.
- **No multipart uploads.** Files go through [storage](../limitations.md#storage) links.
- **Subscriptions only over a WebSocket, and only with `realtime`.** No server-sent events, no live
  queries, no `@defer` or `@stream`. See [Subscriptions](#subscriptions).
- **Introspection is always on.** It cannot be turned off from settings. GraphiQL (the browser IDE) is
  served at `GET /graphql` only when `GRAPHQL_IDE` is on; unset, that follows `DEBUG`, so it is off by
  default and on in a project made by `panther new`.

### Subscriptions

With the [`realtime` feature](../features/realtime.md) on, the schema has a `Subscription` root type when
something can be subscribed to: the changes a model opts into with `Meta.subscriptions`, and the domain
events declared with `graphql.subscription(...)`. They are served over a WebSocket at `/graphql`, with the
`graphql-transport-ws` protocol; `POST /graphql` is unchanged. The full guide is [GraphQL
subscriptions](../features/graphql-subscriptions.md).

A subscription is a long-lived query, and it keeps a query's guarantees for its whole life:

- **Subscribing is checked like a query.** Without `id`, with the model's `list` policy and no record; with
  `id`, the record must be visible to the caller and pass the `get` policy, as `<singular>(id:)` would.
  A refusal is answered with the body a refused query gets (`data: null`, the same `extensions.code`).
- **Every event is read again as the subscriber.** A change travels through the broker as the model and id
  only. Each process re-reads the record once per receiver group (caller and organization) through the
  caller's organization and list scopes, checks the `get` policy, and runs the subscription's own selection
  over it with the generated object types, so relation fields load in batches and run their policies, as in
  a query. A record the subscriber cannot read is not sent. A deleted record cannot be re-read, so
  `<singular>Deleted` needs `id`, is checked when it subscribes, and ends with `not_found` when an update
  shows the subscriber has lost sight of the record. A JSON event's declared policy is checked again per
  receiver group at delivery.
- **No event crosses organizations.** Delivery goes only to connections authenticated in the event's
  organization.
- **The credential is held.** The connection is the WebSocket door's: expiry, revocation, member removal and
  role changes end it, or the subscriptions the caller may no longer hold.

Changes are captured in `Model.save()` and `Model.delete()` of the models that opted in, and published after
the transaction commits, so every write path through the model API feeds them; raw SQL does not. Why
subscriptions are on the WebSocket door rather than Strawberry's own handler: the door already holds the
caller, counts connections, re-checks them, bounds what it sends and fans out through the broker, and a
second handler would have to do all of that again.

### Status codes and errors

GraphQL answers `200` even when a field fails. The errors are in the body:

- A `BastError` becomes a GraphQL error with its message and `extensions.code` (and
  `extensions.details` for `validation_error`).
- A problem with the request itself (syntax, an unknown field, bad variables, a value the schema
  refuses) is code `bad_request`.
- Anything else is logged on the `bast.graphql` logger and shown as `Internal server error` with code
  `internal_error`.

A request with no operation to run is answered `400` with the REST error body
(`{"error": {"code": "bad_request", ...}}`): no `query`, an `operationName` the document does not define, or
a document of several operations without `operationName`.

See the [errors reference](../reference/errors.md) for the full shape.

## The WebSocket door

The [`realtime` feature](../features/realtime.md) adds one route, a WebSocket at `/realtime`, through the
same list of specs (and a second, at `/graphql`, for [GraphQL subscriptions](#subscriptions)). It differs from
the other doors in what it holds, not in the rules it applies.

| | REST, GraphQL, MCP | WebSocket |
|---|---|---|
| Unit | one request, one answer | a connection with many messages |
| Credential | a header on every request | the first message (`auth`), never the URL |
| Caller resolved | on every request | at `auth`, and again on every `call` |
| `via` | `rest`, `graphql`, `tool` | `websocket` |
| Errors | an HTTP status, or a GraphQL error | an `error` message with REST's error body |
| Server to client | only the answer | the answer, and **pushes** the app publishes |
| Uploads | multipart (REST, GraphQL) | refused: `unsupported_media_type` |

Every `call` goes through `run_served`, the function REST uses, so the caller steps, organization,
action middleware (and with it rate limits), policy, transaction, audit and events are the ones REST runs.
A connection also ends when its credential stops working: see [Ending
connections](../features/realtime.md#ending-connections). Pushes are the part with no REST counterpart: a
record push re-reads the record as each receiver and applies their list scopes and `get` policy, so a push
shows no one more than `get` would.

## Why one pipeline

Bast could have given each door its own handler and tested them to agree. It did not, for three
reasons:

1. **A guarantee that depends on two implementations agreeing is a guarantee you re-test on every
   change.** One pipeline means one place to audit.
2. **Adding a door is adding a translator**, not a copy of the rules. The `via` value in the audit
   entry says which door it was; nothing else differs.
3. **Policies and scopes are written once.** An action's policy name is on the spec, and the same name
   is checked whichever door ran it.

The cost: the doors are as capable as the pipeline and no more. Anything REST or GraphQL could do on
its own (per-route behaviour, a streaming response) is something Bast does not offer. The WebSocket door
is a door in this sense: it has no rules of its own.
[Middleware](../features/middleware.md) runs around the doors, the same for each, not inside one.
The [design decisions](design-decisions.md) page covers this trade.

## Related

- [The action pipeline](action-pipeline.md): what both doors call.
- [Request lifecycle](request-lifecycle.md): REST step by step.
- [Realtime (WebSockets)](../features/realtime.md): the WebSocket door.
- [GraphQL subscriptions](../features/graphql-subscriptions.md): `Subscription` over the WebSocket door.
- [Errors reference](../reference/errors.md): the error body and the GraphQL error shape.
- [Settings reference](../reference/settings.md): the limit settings.
