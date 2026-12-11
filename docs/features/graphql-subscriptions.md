# GraphQL subscriptions

With the [`realtime` feature](realtime.md) on, the GraphQL door has a third root type next to `Query` and
`Mutation`: **`Subscription`**. A client opens a WebSocket at `/graphql`, subscribes with an ordinary GraphQL
document, and receives an event each time a record it may read is created, updated or deleted, or each time
your code raises an event you declared. The protocol is `graphql-transport-ws`, the one Apollo Client, urql
and GraphiQL speak through the [graphql-ws](https://github.com/enisdenjo/graphql-ws) library.

Nothing is hand-written. You say which models and events can be subscribed to, and Bast generates the
fields, as it generates queries and mutations. The guarantees of a query hold for the life of a
subscription: the subscribe is checked with the model's policy, and **every event is read again as the
subscriber** (their organization, their list scopes, their `get` policy) before anything is sent.

Subscriptions use the WebSocket door's machinery: the same authentication in the first message, the same
connection limits, re-checks and close codes, and the same broker to reach every process. Read
[Realtime (WebSockets)](realtime.md) for those; this page says what is specific to GraphQL.

## Turning it on

Subscriptions are served only with `realtime` in `features`, and only when there is something to subscribe
to:

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "realtime"]
```

Set up the broker as [Realtime](realtime.md#turning-it-on) says (`REDIS_URL`, or `REALTIME_BROKER=memory` for
one process). With `realtime` on and at least one subscription declared, the schema gets its `Subscription`
type and `/graphql` also accepts WebSocket connections. `POST /graphql` is unchanged.

Without `realtime`, declarations are allowed and do nothing: the schema has no `Subscription` type, nothing is
published, and `/graphql` takes no WebSocket. So a model can declare its subscriptions in an app that turns
`realtime` on only in some deployments.

## Declaring subscriptions

### Model changes

A model opts in on its `Meta`, as it does for `tools` and `cached`:

```python
# models/orders.py
from bast import Model, field


class Order(Model):
    item: str = field(max_length=80)
    status: str = field(max_length=20, default="new")

    class Meta:
        expose = ["list", "get", "create", "update", "delete"]
        subscriptions = ["created", "updated", "deleted"]  # or True: all three
```

`Meta.subscriptions` is `True` (all three), or a list of distinct names from `created`, `updated` and
`deleted`. `False`, `None` or an empty list is none. It needs `list` and `get` in `expose`, because subscribing
is checked with the `list` policy and delivery with the `get` policy; without them it is a
`ConfigurationError` that says which to add. A model whose `list` or `get` is not served (an operation a
feature turned off, say) has no subscription fields.

### Domain events

An event your code raises with `ctx.emit` can be a subscription too. Declare it with `graphql.subscription`,
in a module the app imports before it is built (the model's own module is the simplest place, or one listed in
`Bast(modules=[...])`):

```python
# models/orders.py, below the model
from bast import graphql

graphql.subscription("order.approved", model=Order)  # field orderApproved: Order
graphql.subscription("alerts.raised", policy="alerts.read")  # field alertsRaised: JSON
graphql.subscription("order.shipped", model=Order, field="shipped")  # field shipped: Order
```

| Argument | Meaning |
|---|---|
| `event` | The event name, as `ctx.emit` raises it: lowercase letters, digits and `_ . : -`, starting with a letter, at most 64 characters |
| `model=` | The event's payload is a saved record of this model. Subscribing is checked with the model's `list` policy; each event is read again as the subscriber and checked with its `get` policy. The model must have `list` and `get` served (`ConfigurationError` when the schema is built otherwise) |
| `policy=` | Without `model=`: the payload is JSON, sent as it is, and this policy (checked with no record) decides who may subscribe. With `model=`: it replaces the `list` policy as the subscribe check |
| `field=` | The GraphQL field name. Default: the event name in camelCase, with `.`, `:` and `-` read as `_` (`order.approved` is `orderApproved`) |

One of `model=` and `policy=` is required. Declaring the same event again the same way changes nothing;
differently, it is a `ConfigurationError`. Two fields with one name (two events `a.b` and `a-b`, or an event
named like a generated field) are a `ConfigurationError` when the schema is built, naming both. A declaration
imported after the app is built has no field.

Raise the event as any other, after the change it reports:

```python
# actions/approve_order.py
from bast import Action, Context


class ApproveOrder(Action):
    """Approve an order and tell its subscribers."""

    policy = "orders.approve"

    async def handle(self, ctx: Context, order: Order) -> Order:
        order.status = "approved"
        await order.save()
        ctx.emit("order.approved", order)
        return order
```

A declared event is still an event: handlers registered with `on("order.approved")` run as before. The
subscription is one more receiver. With `model=`, the payload must be a saved record of exactly that model;
anything else is a `ConfigurationError` at the `ctx.emit` call, which fails and rolls back the action (with or
without `realtime`, so the mistake shows in tests). Without `model=`, the payload must be JSON, and it is taken
at the moment of the `emit`. Events raised in a queued handler or a job (`ctx.emit` there too) are published
the same way.

## The generated fields

For a model `Order` (plural `orders`) with all three changes, and the events declared above:

| Field | Arguments | Type | Subscribing is checked with | An event is sent when |
|---|---|---|---|---|
| `orderCreated` | none | `Order` | the `orders.list` policy, with no record | an order is created, and the subscriber can read it |
| `orderUpdated` | `id: Int` (optional) | `Order` | `orders.list`; with `id`, what `order(id:)` needs: the record visible to the caller and the `orders.get` policy | an order (or, with `id`, that order) is saved, and the subscriber can read it |
| `orderDeleted` | `id: Int!` (required) | `Int` (the id) | what `order(id:)` needs, for that record | that order is deleted |
| `orderApproved` | none | `Order` | `orders.list` (or the declaration's `policy=`) | `order.approved` is raised, and the subscriber can read the record |
| `alertsRaised` | none | `JSON` | `alerts.read`, with no record | `alerts.raised` is raised |

- Field names are the model's class name in camelCase plus the change: `OrderItem` gives `orderItemCreated`.
- **`orderDeleted` needs `id`.** A deleted row cannot be read again, so the only way never to tell a subscriber
  about a record it could not see is to check, when it subscribes, that it can see that record. The event is
  the id alone.
- An event carries the record **as it is when the event is delivered**, read again then. Two quick updates may
  both arrive showing the later state.
- Relation fields work as in a query (`orderCreated { id customer { name } lines { sku } }`), loaded in batches
  and checked against their own policies.
- Every root field is nullable, as in `Query`.
- **One field per subscription.** GraphQL allows a subscription operation exactly one root field, so a
  document such as `subscription { a: orderCreated { id } b: orderCreated { id } }` is refused. Subscribe
  twice instead.

## Connecting

Open a WebSocket to `/graphql`, offering the subprotocol `graphql-transport-ws`. The first message must be
`connection_init`, within `REALTIME_AUTH_TIMEOUT` (5 seconds). Its `payload` carries the credential, never the
URL. Two spellings are accepted, and may not be mixed for one credential:

=== "Realtime keys"

    ```json
    {"type": "connection_init", "payload": {"token": "<access token>", "organization": 12}}
    {"type": "connection_init", "payload": {"api_key": "bast_..."}}
    ```

=== "Header names (what GraphiQL sends)"

    ```json
    {"type": "connection_init", "payload": {"Authorization": "Bearer <access token>", "X-Organization": "12"}}
    {"type": "connection_init", "payload": {"X-API-Key": "bast_..."}}
    ```

- `token` or `Authorization: Bearer <token>` is an access token; `api_key` or `X-API-Key` is an API key. Not
  both. No credential (no payload, or an empty one) is an anonymous connection.
- `organization` is a positive integer; the header form uses the name of `ORGANIZATION_HEADER`
  (`X-Organization` by default) and a string of digits. Header names match whatever their case.
- Other keys are ignored. A value of the wrong kind, one credential given twice, or a token and an API key
  together close the connection `4400`.

The server answers `connection_ack`, with who the connection belongs to:

```json
{"type": "connection_ack", "payload": {"actor": {"type": "user", "id": "3"}, "organization": 12}}
```

The caller is resolved by the same steps as REST, and the connection belongs to that caller and organization
for its whole life, as on `/realtime`. A refused credential closes `4401` and an organization the caller may not
act in closes `4403`, **with nothing sent first**: the protocol has no error message before `connection_ack`,
so read the close code. A refused credential is audited as action `realtime.connect`.

### From Apollo Client or urql

Both use the `graphql-ws` client. Put the credential in `connectionParams`; as a function it is called on every
connection, so a reconnect after a token refresh sends the new token:

=== "Apollo Client"

    ```js
    import { GraphQLWsLink } from "@apollo/client/link/subscriptions";
    import { createClient } from "graphql-ws";

    const wsLink = new GraphQLWsLink(
      createClient({
        url: "wss://api.example.com/graphql",
        connectionParams: () => ({ token: getAccessToken(), organization: 12 }),
      }),
    );
    ```

=== "urql"

    ```js
    import { Client, cacheExchange, fetchExchange, subscriptionExchange } from "urql";
    import { createClient as createWSClient } from "graphql-ws";

    const wsClient = createWSClient({
      url: "wss://api.example.com/graphql",
      connectionParams: () => ({ token: getAccessToken(), organization: 12 }),
    });

    const client = new Client({
      url: "https://api.example.com/graphql",
      exchanges: [
        cacheExchange,
        fetchExchange,
        subscriptionExchange({
          forwardSubscription(request) {
            const input = { ...request, query: request.query || "" };
            return {
              subscribe(sink) {
                const unsubscribe = wsClient.subscribe(input, sink);
                return { unsubscribe };
              },
            };
          },
        }),
      ],
    });
    ```

Queries and mutations still go over `POST /graphql` with an `Authorization` header (Apollo's `split` link, or
urql's `fetchExchange`). The WebSocket carries subscriptions only: a query or mutation sent on it is answered
`error` with code `bad_request`.

**The origin check applies.** A browser's `Origin` must be `APP_URL`'s origin or one of
`CORS_ALLOWED_ORIGINS` (a wildcard does not count), or the handshake is refused with HTTP `403`, as on
[`/realtime`](realtime.md#connecting).

**Offer the right subprotocol.** A client that offers no subprotocol is accepted and closed `4406` at once.
A browser that offers only another one, such as `graphql-ws` (the name of the older
`subscriptions-transport-ws` protocol, which Bast does not speak), fails at the handshake instead: the browser
refuses a connection whose server picked none of the subprotocols it offered, and the client sees `1006`, not
`4406`. Use the `graphql-ws` library, not `subscriptions-transport-ws`.

## The messages

After `connection_ack`, the client sends:

```json
{"id": "1", "type": "subscribe", "payload": {"query": "subscription { orderCreated { id item } }"}}
{"id": "2", "type": "subscribe", "payload": {"query": "subscription($id: Int) { orderUpdated(id: $id) { id status } }", "variables": {"id": 42}}}
{"id": "1", "type": "complete"}
{"type": "ping"}
{"type": "pong"}
```

and receives:

```json
{"id": "1", "type": "next", "payload": {"data": {"orderCreated": {"id": 42, "item": "tea"}}}}
{"id": "3", "type": "error", "payload": [{"message": "Cannot query field 'nope' on type 'Order'.", "locations": [{"line": 1, "column": 31}], "extensions": {"code": "bad_request"}}]}
{"id": "4", "type": "complete"}
{"type": "ping"}
{"type": "pong"}
```

- `id` is a string of 1 to 64 characters you choose. `operationName` may name the operation to run.
- `complete` from the client ends a subscription; the server answers nothing. A `complete` for an id that is
  not running is ignored. The server sends `complete` when a subscription ends on its own (after a refusal,
  below), and the id may then be used again.
- `ping` is answered `pong`. After half of `REALTIME_IDLE_TIMEOUT` (60 seconds) with no message from the client,
  the server sends one `ping`, because graphql-ws clients do not ping on their own; the client's `pong` counts as
  a message and keeps the connection open.

## Errors

Errors have the shape a query's have: a `message`, and the same `extensions.code` (`forbidden`, `not_found`,
`unauthenticated`, `bad_request`, `rate_limited`, `internal_error`). How one reaches the client depends on
when it happens:

| What | Sent | Then |
|---|---|---|
| The document is refused before anything runs: a syntax error, an unknown field, wrong variables, past `GRAPHQL_MAX_DEPTH`, more than one root field, not a subscription | `error`, a list of errors with code `bad_request` | the subscription never started; the id is free |
| More than `GRAPHQL_MAX_SUBSCRIPTIONS` subscriptions at once | `error`, code `bad_request` | as above |
| `subscribe` sent faster than the connection's pace (a burst of 20, then 5 a second, as on `/realtime`) | `error`, code `rate_limited` | as above; send it again later |
| The subscribe check refuses: the policy says no (`forbidden`), the record is not visible (`not_found`) | `next` with `{"data": null, "errors": [...]}`, the body a refused query gets | `complete`; the id is free |
| A re-check after the caller's roles changed refuses a running subscription | `error`, with `forbidden` or `not_found` | it has ended; the connection and the other subscriptions go on |
| A relation field in one event fails or passes `GRAPHQL_MAX_RELATION_LOADS` | `next` with the data, that field `null`, and its error | the subscription goes on |
| An unexpected error in the door | `error`, code `internal_error` | the subscription has ended |

A refused subscribe check looks like this:

```json
{"id": "5", "type": "next", "payload": {"data": null, "errors": [{"message": "You are not allowed to do this", "locations": [{"line": 1, "column": 16}], "path": ["alertsRaised"], "extensions": {"code": "forbidden"}}]}}
{"id": "5", "type": "complete"}
```

The connection itself closes only for the reasons in [Close codes](#close-codes).

## What a subscriber is guaranteed

These are the guarantees of a query, held for the life of the subscription:

- **The subscribe is checked as a query would be.** Without `id`, with the model's `list` policy (or the
  event's `policy=`) and no record. With `id`, the record must be visible to the caller in their organization
  through the list scopes, and the `get` policy must allow it: the same answer `order(id:)` would give,
  `not_found` or `forbidden` included.
- **Every event is read again as the subscriber.** A record event carries no data through the broker. Each
  process reads the record in the subscriber's organization, through their list scopes, in a read-only context
  of their own, and checks their `get` policy. A record they may not read is skipped without a word. Then the
  subscription's own selection runs over it, as the subscriber. So an event never shows more than `order(id:)`
  would show them at that moment, and an update that moves a record out of someone's scope stops reaching them.
- **No event crosses organizations.** A connection receives only what was published in the organization it
  authenticated in. A tenant model's change goes to the record's own organization; any other change, and a JSON
  event, to the organization of the context that made it. A change made in no organization reaches only
  connections that have none.
- **The connection's credential is held as on `/realtime`.** An access token's expiry closes `4440` at `exp`; a
  revoked key or a sign-out everywhere closes `4441`; a removed member closes `4442`; every subscription ends
  with its connection. See [How a connection learns it must end](realtime.md#how-a-connection-learns-it-must-end).
- **A role change re-checks each subscription.** When a re-check finds the caller's roles changed, every
  subscription runs as the new caller from then on, and each is checked again: one now refused is answered
  `error` and ended.
- **`orderDeleted` sends only the id**, and only to subscribers of that record, who were checked for it when
  they subscribed (and again at a role change). It is never read again.
- **A JSON event is sent as it was emitted** to everyone whose subscribe passed its policy. It is not filtered
  per subscriber: declare it with `model=` when receivers should see only what they can read.

One read is made per group of receivers (the same caller in the same organization) per process, however many
of that group's subscriptions want the record, with the WebSocket door's timeouts: see [What delivery
promises](realtime.md#what-delivery-promises).

## What is captured

Model changes are captured by `Model.save()` and `Model.delete()`, for models that opted in, so every write
path that uses them feeds subscriptions: the generated create, update and delete, your own actions, jobs and
event handlers.

- **Nothing is sent until the transaction commits.** A change rolled back sends nothing. A job that commits in
  chunks sends each chunk's changes when that chunk commits.
- **One event per record and change per action.** A record saved five times in one action is one `updated`;
  created then saved again is one `created` and one `updated`.
- **Every `save()` of a saved record is an `updated`,** even when no field changed.
- **Only `save()` and `delete()` count.** Raw SQL, statements you build on the session yourself, changes
  flushed by the session without a `save()`, and rows a database cascade deletes (`ON DELETE CASCADE`) publish
  nothing. After such a write, raise a declared event yourself.
- A model that did not opt in costs nothing on write, and nor does any model without `realtime`.

## What delivery promises

Exactly what [the WebSocket door promises](realtime.md#what-delivery-promises): pub/sub, fire-and-forget,
**no replay and no delivery guarantee**. A client that is disconnected misses what happened meanwhile. Within
one process, the events of one subscription arrive in the order they were published; across processes there is
no order. When a client (re)connects, have it query the current state, then subscribe, and treat an event as
"this changed, here is how it looks now".

With `REALTIME_BROKER=memory` an event reaches only the subscribers connected to the process that made the
change. Use Redis with more than one process.

## Limits and settings

| Limit | Setting (default) | What happens past it |
|---|---|---|
| Subscriptions per connection | `GRAPHQL_MAX_SUBSCRIPTIONS` (20) | the `subscribe` is answered `error`, `bad_request` |
| Selection depth of a subscription | `GRAPHQL_MAX_DEPTH` (10) | the `subscribe` is answered `error`, `bad_request` |
| Root fields | one per subscription (GraphQL's rule; `GRAPHQL_MAX_ROOT_FIELDS` cannot raise it) | the `subscribe` is answered `error`, `bad_request` |
| Relation loads | `GRAPHQL_MAX_RELATION_LOADS` (2000), **per event** | further relation fields in that event are `null` with a `bad_request` error |
| Subscribes | a burst of 20, then 5 a second | the `subscribe` is answered `error`, `rate_limited` |
| Events waiting to be run, per subscription | `REALTIME_SEND_QUEUE` (256) | the connection is closed `1013`, as a slow reader is |
| Messages waiting to be written | `REALTIME_SEND_QUEUE` (256) | closed `1013` |
| Connections per caller | `REALTIME_MAX_CONNECTIONS_PER_USER` (10), counted with `/realtime` connections, per process | the new connection is closed `4429` |
| Message size, silence, time to `connection_init`, connections waiting for it | `REALTIME_MAX_MESSAGE_BYTES`, `REALTIME_IDLE_TIMEOUT`, `REALTIME_AUTH_TIMEOUT`, `REALTIME_MAX_PENDING_PER_ADDRESS`, `REALTIME_MAX_PENDING` | as on [`/realtime`](realtime.md#limits) |

`GRAPHQL_MAX_SUBSCRIPTIONS` is the one setting of its own (at least 1). Everything else is a `REALTIME_*` or
`GRAPHQL_*` setting: see [Realtime settings](realtime.md#settings) and the [settings
reference](../reference/settings.md). `REALTIME_MAX_SUBSCRIPTIONS` counts `/realtime` channels and does not apply
here. Relation loads of every subscription in a process share eight database connections at most, so a burst of
events to many subscribers cannot take the pool.

## Close codes

The codes of [`/realtime`](realtime.md#ending-connections), with three of the protocol's own:

| Code | When | Reconnect? |
|---|---|---|
| `1001` | the app's lifespan shuts down (under Granian clients see `1006`; treat them alike) | yes, with backoff |
| `1009` | a message over `REALTIME_MAX_MESSAGE_BYTES` | fix the client |
| `1011` | an unexpected error, or the database was unavailable at `connection_init` | yes, after a pause |
| `1013` | the client read too slowly, or a subscription had `REALTIME_SEND_QUEUE` events waiting | yes, and keep up |
| `4400` | a message the door cannot read (not JSON, an unknown `type`, a `subscribe` without `id` or `query`, a binary frame), or a `connection_init` payload it cannot use | fix the client |
| `4401` | the credential in `connection_init` is refused, or a `subscribe` or `complete` arrived before `connection_ack` | sign in again |
| `4403` | the caller may not act in the organization `connection_init` named | no |
| `4406` | the client did not offer `graphql-transport-ws` (accepted, then closed at once) | fix the client |
| `4408` | no `connection_init` within `REALTIME_AUTH_TIMEOUT`, or nothing from the client for `REALTIME_IDLE_TIMEOUT` | yes |
| `4409` | a `subscribe` with the id of a subscription still running | fix the client |
| `4429` | a second `connection_init`, or the caller holds `REALTIME_MAX_CONNECTIONS_PER_USER` connections already | close one first |
| `4440` | the access token expired | refresh the token, then reconnect |
| `4441` | the credential no longer authenticates (revoked, rotated, signed out everywhere, account gone) | sign in again |
| `4442` | the caller may no longer act in the organization | no |
| HTTP `403` / `429` | the handshake is refused: a foreign `Origin`, or too many connections waiting for `connection_init` | fix the origin / back off |

The names are the members of `bast.realtime.CloseCode` (`SUBPROTOCOL`, `DUPLICATE_ID` and the others).
graphql-ws's client decides which closes to retry with its `shouldRetry` option; return `false` for `4403` and
`4442`, which a retry cannot fix.

## GraphiQL

With `GRAPHQL_IDE` on (it follows `DEBUG`), the GraphiQL page at `GET /graphql` runs subscriptions too. It
opens the WebSocket on the page's own URL (`ws://` or `wss://` plus the same host and `/graphql`) and sends
the contents of its headers editor as the `connection_init` payload, so put the credential there:

```json
{"Authorization": "Bearer <access token>", "X-Organization": "12"}
```

The browser sends the page's origin, which the origin check compares with `APP_URL`. Open GraphiQL at the
address `APP_URL` names: with the default `APP_URL=http://127.0.0.1:8000`, a page opened at
`http://localhost:8000` is refused at the handshake (`403`). Set `APP_URL` to the address you use, or list it in
`CORS_ALLOWED_ORIGINS`.

## Testing

`TestClient` drives subscriptions in process, through the whole app, with the memory broker the pytest plugin
sets. `client.subscribe(document, variables)` opens a connection as the view's caller, subscribes, waits until
the server has checked the subscription (so a change made right after is not missed) and ends it when the
block exits:

```python
from bast.testing import TestClient


async def test_a_new_order_reaches_its_owner(app) -> None:
    async with TestClient(app) as client:
        user = await client.users.create(org="Acme", role="admin")
        buyer = client.as_user(user)
        async with buyer.subscribe("subscription { orderCreated { id item } }") as orders:
            placed = await buyer.call("create_order", {"item": "tea"})
            event = await orders.next()
            assert event["data"]["orderCreated"] == {"id": placed.data["id"], "item": "tea"}
            await orders.no_event()
```

| `GraphQLSubscription` | Does |
|---|---|
| `await next(timeout=)` | the next `next` payload, `{"data": ..., "errors"?: ...}`. `TimeoutError` when none comes; `AssertionError` once the server answered `error` (carrying the errors), or once it completed |
| `await no_event(wait=0.1)` | assert nothing arrives for this subscription within `wait` seconds |
| `await complete()` | end it from the client's side |
| `events` | every `next` payload received so far, oldest first |
| `error` | the `error` frame's list of errors, once the server refused the document |
| `completed` | `True` once it has ended |

For several subscriptions on one connection, use `client.graphql_socket()`. It yields a `GraphQLSocket` that has
sent the view's credential in `connection_init` and received the ack (`AssertionError` if refused). Frames are
routed to their subscription by id, and the server's `ping` is answered:

```python
async with client.as_user(user).graphql_socket() as socket:
    orders = await socket.subscribe("subscription { orderCreated { id } }")
    alerts = await socket.subscribe("subscription { alertsRaised }")
```

With `authenticate=False` the test sends its own `connection_init` with `await socket.init(payload)`, which
answers the ack, or the close code (an `int`) when the server closed the connection instead:

```python
async with client.graphql_socket(authenticate=False) as socket:
    assert await socket.init({"token": "not-a-token"}) == 4401
```

`subscription_document` writes a document from the schema, with every scalar field of the event's type
selected and the arguments declared as variables:

```python
from bast.testing.graphql_docs import subscription_document

document, variables = subscription_document(client.app.graphql_schema, "orderUpdated", arguments={"id": 3})
# "subscription($id: Int) { orderUpdated(id: $id) { id item status ... } }", {"id": 3}
async with client.as_user(user).subscribe(document, variables) as updated:
    ...
```

`select=` replaces the selection. A field the schema does not have is a `LookupError`, an argument the field
does not take a `ValueError`. `client.subscribe` and `client.graphql_socket` raise `LookupError` when the app has
no `realtime` feature or nothing to subscribe to. The API is in the [testing
reference](../reference/testing.md#graphql-subscriptions).

## What it does not do

- **No replay, no delivery guarantee.** See [What delivery promises](#what-delivery-promises).
- **No filter arguments** beyond `id` on `updated` and `deleted`. Filter in the client, or declare an event for
  the case you need.
- **No changes from raw SQL or database cascades.** See [What is captured](#what-is-captured).
- **No live queries, `@defer` or `@stream`, and no subscriptions over HTTP** (server-sent events or multipart).
  WebSocket only.
- **No `subscriptions-transport-ws`** (the older protocol, subprotocol `graphql-ws`). Only
  `graphql-transport-ws`.
- **No credential in the URL or the handshake headers.** Only `connection_init` carries one.

## Common errors

| What you see | Why | Fix |
|---|---|---|
| the WebSocket to `/graphql` is not accepted, or `error` `Cannot query field 'orderCreated' on type 'Subscription'` | `realtime` is off, nothing is declared, or the model has no `Meta.subscriptions` (or not that change) | turn `realtime` on and opt the model in |
| `ConfigurationError: Order.Meta.subscriptions needs 'list' exposed ...` | subscribing is checked with `list`, delivery with `get` | add `list` and `get` to `Meta.expose` |
| `ConfigurationError: Event 'order.approved' is a subscription of Order: emit a saved Order with it` | the payload of a `model=` event is not a saved record of that model | emit the record itself, after `save()` |
| closed `4406` | the client offered no `graphql-transport-ws` subprotocol | use the graphql-ws client |
| `1006` at once from a browser | the client offered only `graphql-ws` (`subscriptions-transport-ws`) | use the graphql-ws client |
| HTTP `403` at the handshake | the page's origin is not `APP_URL` or in `CORS_ALLOWED_ORIGINS` | open the page at `APP_URL`, or list the origin |
| closed `4401` with no message | the credential in `connection_init` was refused, or `subscribe` was sent before `connection_ack` | send a valid credential and wait for the ack |
| closed `4408` after a minute | the client sent nothing, not even a `pong`, for `REALTIME_IDLE_TIMEOUT` | answer the server's `ping` (the graphql-ws client does) |
| subscribed, but no event arrives | the change was rolled back, made with raw SQL, in another organization, or the subscriber may not read the record; or another process made it with `REALTIME_BROKER=memory` | check the record's `get` policy and scopes, and use Redis with several processes |

## Related

- Features: [Realtime (WebSockets)](realtime.md), [Events](events.md), [Organizations](organizations.md),
  [Auth](auth.md).
- How-to: [One action, REST and GraphQL](../how-to/rest-and-graphql.md#subscribe-to-changes-over-graphql).
- Concepts: [REST, GraphQL, MCP and WebSocket doors](../architecture/doors.md#subscriptions), [Known
  limitations](../limitations.md#graphql-subscriptions).
- Reference: [Settings](../reference/settings.md), [Errors](../reference/errors.md#the-graphql-error-shape),
  [Testing](../reference/testing.md#graphql-subscriptions).
