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
- **With [public ids](../models.md#public-ids)** the `id` argument is `ID` (the record's public id) on
  `orderUpdated` and `orderDeleted`, and `orderDeleted` answers that public id. An integer, a public id of
  another organization's record and an unknown one all end the subscription with `not_found`.
  `connection_ack` names the actor and the organization by their public ids, and `connection_init`'s
  `organization` must be the organization's public id.
- **`orderDeleted` needs `id`.** A deleted row cannot be read again, so the subscriber is checked, when it
  subscribes, for that record. The event is the id alone, and once it is sent the subscription ends: the server
  sends `complete` and the slot is free. While it waits, it also watches that record's updates (sending none
  of them): when an update shows the record has left the subscriber's sight, it ends with `error`, code
  `not_found`. See [What a subscriber is guaranteed](#what-a-subscriber-is-guaranteed).
- **`orderUpdated(id:)` completes when that order is deleted.** It can never fire again, so once the events
  before the deletion have been sent the server sends `complete` and the slot is free.
- **A subscription to one record ends when the subscriber can no longer see it.** `orderUpdated(id:)` and
  `orderDeleted(id:)` end with `error`, code `not_found` (the message `order(id:)` would give), when an update
  of that record is read again as the subscriber and they can no longer read it while the record still
  exists.
- An event carries the record **as it is when the event is delivered**, read again then. Two quick updates may
  both arrive showing the later state, and an `updated` of one record still waiting to be run is replaced by
  the newer one (see [What delivery promises](#what-delivery-promises)).
- Relation fields work as in a query (`orderCreated { id customer { name } lines { sku } }`), loaded in batches
  and checked against their own policies. For one event, each relation is loaded once per receiver group (the
  same caller in the same organization) and shared by that group's subscriptions, whatever their selections.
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

- `id` is a string of 1 to 64 characters you choose. `operationName` names the operation to run: a document
  of one operation needs none, and one of several without it is answered `error` (`bad_request`), nothing run.
- `complete` from the client ends a subscription; the server answers nothing. A `complete` for an id that is
  not running is ignored. The server sends `complete` when a subscription ends on its own (after a refused
  subscribe check, below, once `orderDeleted` has sent its id, or when the order an `orderUpdated(id:)` watches
  is deleted), and the id may then be used again.
- `ping` is answered `pong`. After half of `REALTIME_IDLE_TIMEOUT` (60 seconds) with no message from the client,
  the server sends one `ping`, because graphql-ws clients do not ping on their own; the client's `pong` counts as
  a message and keeps the connection open.

## Errors

Errors have the shape a query's have: a `message`, and the same `extensions.code` (`forbidden`, `not_found`,
`unauthenticated`, `session_expired`, `bad_request`, `rate_limited`, `busy`, `internal_error`). How one reaches the client depends on
when it happens:

| What | Sent | Then |
|---|---|---|
| The document is refused before anything runs: a syntax error, an unknown field, wrong variables, past `GRAPHQL_MAX_DEPTH`, more than one root field, not a subscription | `error`, a list of errors with code `bad_request` | the subscription never started; the id is free |
| The document (`query`) is over `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` (8 KiB) or `GRAPHQL_MAX_DOCUMENT_LINES` (5000): refused before it is parsed or validated | `error`, code `bad_request` | as above |
| The document is over `GRAPHQL_MAX_TOKENS`, `GRAPHQL_MAX_SELECTIONS` or `GRAPHQL_MAX_OVERLAPS`: refused before it is validated | `error`, code `bad_request` | as above |
| More than `GRAPHQL_MAX_SUBSCRIPTIONS` subscriptions at once | `error`, code `bad_request` | as above |
| `subscribe` sent faster than the connection's pace (a burst of 20, then 5 a second, as on `/realtime`) | `error`, code `rate_limited` | as above; send it again later |
| The subscribe check refuses: the policy says no (`forbidden`), the record is not visible (`not_found`) | `next` with `{"data": null, "errors": [...]}`, the body a refused query gets | `complete`; the id is free |
| A re-check after the caller's roles changed refuses a running subscription | `error`, with `forbidden` or `not_found` | it has ended; the connection and the other subscriptions go on |
| The subscribe check has not had a turn and finished within 5 seconds, waiting included (at most eight run at once in a process, across every connection of both doors) | `next` with `{"data": null, "errors": [...]}`, code `busy` (and a warning in the log) | `complete`; the id is free: subscribe again, after a backoff |
| A re-check that cannot run: it takes longer than 5 seconds for that subscription, waiting for a turn included (`busy`; the subscriptions are checked at the same time, each within that bound), or the database is unavailable or an unexpected error occurs (`internal_error`) | `error`, with `busy` or `internal_error` | as above: a subscription that could not be checked again is ended, never kept; subscribe again |
| An update shows that the record an `orderUpdated(id:)` or `orderDeleted(id:)` watches has left the subscriber's sight | `error`, code `not_found` | as above |
| One event takes longer than 5 seconds to run for a subscription (its relation loads included; not a setting) | `error`, code `busy`, "An event took too long to run: subscribe again" (and a warning in the log) | as above |
| A relation field in one event fails or passes `GRAPHQL_MAX_RELATION_LOADS` ("This event loads more than N relations") | `next` with the data, that field `null`, and its error | the subscription goes on |
| An unexpected error while waiting for or taking the next event (a bug in Bast, not in a field) | `next` with `{"data": null, "errors": [...]}`, code `internal_error`, message "Internal server error" (the exception is logged, with the field, never sent); as with a refused subscribe check, the subscription's last result, not an `error` frame | `complete`; the id is free; the connection and the other subscriptions go on |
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
  connections that have none. So a global model's change made by a job or a system context with no
  organization reaches only connections authenticated with no organization, not the subscribers in
  organizations; made in an organization, it reaches only that organization's subscribers. When the model's rows
  [belong to an organization](../actions.md#records-that-belong-to-an-organization), a change to another
  organization's row is skipped, whichever organization it was made in.
- **The connection's credential is held as on `/realtime`.** An access token's expiry closes `4440` at `exp`; a
  revoked key or a sign-out everywhere closes `4441`; a removed member closes `4442`; every subscription ends
  with its connection. See [How a connection learns it must end](realtime.md#how-a-connection-learns-it-must-end).
- **A role change re-checks each subscription.** When a re-check finds the caller's roles changed, every
  subscription runs as the new caller from then on, and each is checked again: one now refused is answered
  `error` and ended. A re-check that cannot run ends the subscription too: `busy` when its check takes
  longer than 5 seconds (each subscription's check is bounded on its own, and they run at the same time), or
  `internal_error`: it fails closed. Events that were read, or JSON events that were checked, for the old
  caller and are still waiting to be run are dropped, not delivered.
- **A subscription to one record ends when the record leaves the subscriber's sight.** When an update of the
  record is read again as the subscriber and they can no longer read it, Bast checks (as the system, with no
  scopes, an answer it never sends) whether the record still exists. If it does, `orderUpdated(id:)` and
  `orderDeleted(id:)` for that record end with `error`, code `not_found`, as `order(id:)` would answer. If it
  has been deleted meanwhile, nothing ends and the `deleted` that follows delivers the id.
- **`orderDeleted` sends only the id**, and only to subscribers of that record, then completes; the same
  deletion completes that record's `orderUpdated(id:)` subscriptions, with nothing sent before `complete`. They were
  checked for it when they subscribed (and again at a role change), and lose it, as above, when an update shows
  they can no longer see it. The deletion itself is never read again, so what is not covered: a subscriber
  who lost sight of the record with no update published since (a policy that reads other state changed, with
  no role change), or whose last update was read only after the record was already deleted, still receives
  the id.
- **A JSON event is checked at delivery.** Its declared `policy=` runs again, with no record, once per receiver
  group in each process, in a read-only context of its own; only the groups it allows receive the event, as it
  was emitted (the data is the same for everyone allowed, not filtered field by field). A check that fails or
  times out skips that group for that event. Declare the event with `model=` when receivers should each see
  only what they can read.
- **A declared event with both `model=` and `policy=`** is checked against its declared policy when it is
  subscribed to and at each re-check, and each of its events is read again through the model's `get` policy
  (as a model change is), not the declared one. Put any rule that depends on more than roles in the `get`
  policy too.

One read is made per group of receivers (the same caller in the same organization) per process, however many
of that group's subscriptions want the record, with the WebSocket door's timeouts: see [What delivery
promises](realtime.md#what-delivery-promises) and [What it costs](#what-it-costs).

## What is captured

Model changes are captured by `Model.save()` and `Model.delete()`, for models that opted in, so every write
path that uses them feeds subscriptions: the generated create, update and delete, your own actions, jobs and
event handlers.

- **Nothing is sent until the transaction commits.** A change rolled back sends nothing. A job that commits in
  chunks sends each chunk's changes when that chunk commits.
- **One broker message per commit.** Every change and declared event one transaction captures travels in a
  single broker message, sent after the commit, in the order they were captured (a commit with more than 1,000
  of them is split into messages of 1,000, in order; declared events are not capped, so a commit of large JSON
  events makes large broker messages). Each process keeps only the entries it has subscribers for, and delivers
  them one at a time, each re-read as below. Processes of the app must all run a Bast with this message format
  (`graphql.batch`): during a rolling deploy from an earlier development build with subscriptions, the older
  processes miss the newer ones' events.
- **One event per record and change per commit.** A record saved five times in one action is one `updated`;
  created then saved again is one `created` and one `updated`. A job's `ctx.chunks` loop commits each chunk:
  a record changed in two chunks is published in each.
- **Every `save()` of a saved record is an `updated`,** even when no field changed.
- **Only `save()` and `delete()` count.** Raw SQL, statements you build on the session yourself, changes
  flushed by the session without a `save()`, and rows a database cascade deletes (`ON DELETE CASCADE`) publish
  nothing. After such a write, raise a declared event yourself.
- **A new record flushed before its `save()` is an `updated`.** Whether a `save()` is a create is decided by
  whether the row is in the database yet. A new record you added to the session yourself (`session.add`),
  which the session then flushed (a query autoflushes it) before `save()`, publishes `updated`, not
  `created`: `orderCreated` subscribers miss it. Save new records with `save()` alone.
- **At most 1,000 changes per commit are published.** One commit publishes the first 1,000 distinct
  (model, record, change) of subscribed models. Past that, a `save()` or `delete()` publishes nothing, a
  deletion included: no subscriber hears of it (an `orderUpdated(id:)` of a record deleted past the cap does
  not complete), and once the commit is out Bast logs one warning (logger `bast.subscriptions`) with the number
  of saves and deletes left out ("4000 more changes (saves and deletes) to models with GraphQL subscriptions
  were not published"). A bulk write of a subscribed model should commit in chunks of at most 1,000: `ctx.chunks`
  commits 500 rows at a time by default, so each chunk is published whole. For a write too large for that,
  raise a declared event for the batch (declared events are not capped) and have clients query the current
  state when it arrives. Each published change is still read again for every receiver group.
- A model that did not opt in costs nothing on write, and nor does any model without `realtime`.

## What delivery promises

Exactly what [the WebSocket door promises](realtime.md#what-delivery-promises): pub/sub, fire-and-forget,
**at most once, no replay and no delivery guarantee**. A client that is disconnected misses what happened
meanwhile. Within one process, the events of one subscription arrive in the order they were published; across
processes there is no order. When a client (re)connects, have it query the current state, then subscribe, and
treat an event as "this changed, here is how it looks now".

A commit that also takes someone's access away (a member removed, a key revoked) reaches them with none of its
changes: [its re-checks win over its data](realtime.md#what-delivery-promises).

Events can be lost under load, with no message to the client:

- **A process too far behind drops publications.** Each process holds at most 10,000 publications waiting to be
  delivered, counting each change or event a commit's message carries that this process has subscribers for. A
  message that would pass that is dropped whole and logged with its count ("Realtime delivery is 9998
  publications behind: 3 were dropped").
- **Changes past 1,000 in one commit are not published** (logged once per commit): see
  [What is captured](#what-is-captured) above. A write past the cap can therefore hide a later change of the
  same commit from its subscribers: subscriptions are a live view, not an audit trail (that is the
  [audit log](audit.md)).
- **A broker message that cannot be sent loses its whole commit.** With Redis down, the publish is logged and
  dropped, as before; it now carries every change of that commit (up to 1,000) instead of one.
- **A receiver group whose re-read fails or takes longer than 5 seconds misses that event** (logged), as on
  `/realtime`.
- **A subscription whose queue fills is closed.** Each subscription holds at most `REALTIME_SEND_QUEUE` events
  waiting to be run; when it is full the connection is closed `1013`.
- **Waiting updates of one record are coalesced.** An `updated` of a record that arrives while an earlier
  `updated` of the same record is still waiting in that subscription's queue replaces it, in its place: since
  an event shows the record as it is at delivery, nothing is lost, and a burst of saves to one record does not
  fill the queue. `created`, `deleted` and declared events are never coalesced, so a burst of those can still
  fill it.

With `REALTIME_BROKER=memory` an event reaches only the subscribers connected to the process that made the
change. Use Redis with more than one process. Redis is then inside your trust boundary: a JSON event's data
travels through it in clear, and whoever can publish to it can send events to subscribers. Give it a password
and TLS: see [Security](../project/security.md#what-bast-leaves-to-you).

## Limits and settings

| Limit | Setting (default) | What happens past it |
|---|---|---|
| Subscriptions per connection | `GRAPHQL_MAX_SUBSCRIPTIONS` (20) | the `subscribe` is answered `error`, `bad_request` |
| Size of a subscription's document (the `query` string, in UTF-8 bytes) | `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` (8192) | the `subscribe` is answered `error`, `bad_request`, before the document is parsed or validated |
| Lines in a subscription's document | `GRAPHQL_MAX_DOCUMENT_LINES` (5000) | the `subscribe` is answered `error`, `bad_request`, before the document is parsed or validated |
| Tokens in a subscription's document | `GRAPHQL_MAX_TOKENS` (1000) | the `subscribe` is answered `error`, `bad_request`, when parsing reaches the first token over |
| Selections once fragments are expanded | `GRAPHQL_MAX_SELECTIONS` (600) | the `subscribe` is answered `error`, `bad_request`, before the document is validated |
| Overlapping pairs (two fields with one response name, two fragment spreads, or a field and a fragment spread, at one place) | `GRAPHQL_MAX_OVERLAPS` (1000) | the `subscribe` is answered `error`, `bad_request`, before the document is validated |
| Selection depth of a subscription | `GRAPHQL_MAX_DEPTH` (10) | the `subscribe` is answered `error`, `bad_request` |
| Root fields | one per subscription (GraphQL's rule; `GRAPHQL_MAX_ROOT_FIELDS` cannot raise it) | the `subscribe` is answered `error`, `bad_request` |
| Relation loads | `GRAPHQL_MAX_RELATION_LOADS` (2000), **per event** | further relation fields in that event are `null` with a `bad_request` error |
| Subscribes | a burst of 20, then 5 a second | the `subscribe` is answered `error`, `rate_limited` |
| Time to run one event, per subscription | 5 seconds (not a setting) | the subscription is ended with `error`, `busy` |
| Events waiting to be run, per subscription | `REALTIME_SEND_QUEUE` (256); a waiting `updated` of the same record is replaced, not added | the connection is closed `1013`, as a slow reader is |
| Messages waiting to be written | `REALTIME_SEND_QUEUE` (256) | closed `1013` |
| Connections per caller | `REALTIME_MAX_CONNECTIONS_PER_USER` (10), counted with `/realtime` connections, per process | the new connection is closed `4429` |
| JSON nesting (arrays and objects from the message's root; a variable's value sits three levels down) | `REQUEST_MAX_JSON_DEPTH` (64) | closed `4400`, before the message is decoded |
| Message size, silence, time to `connection_init`, connections waiting for it | `REALTIME_MAX_MESSAGE_BYTES`, `REALTIME_IDLE_TIMEOUT`, `REALTIME_AUTH_TIMEOUT`, `REALTIME_MAX_PENDING_PER_ADDRESS`, `REALTIME_MAX_PENDING` | as on [`/realtime`](realtime.md#limits) |

`GRAPHQL_MAX_SUBSCRIPTIONS` and `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` are the two settings of their own (each at
least 1). The subscribe pace still applies to the first: a connection reaches its first 20 subscriptions in a
burst, and any above 20 at 5 a second. The second exists because a document is parsed and validated on the event
loop, in time that grows with its size and faster still with its shape: without it a document could be as large as a message
(`REALTIME_MAX_MESSAGE_BYTES`, 64 KiB), and one client's burst of 20 could hold the loop, and every other request,
for seconds. A refused document still spends its subscribe from the pace. Raise it only as far as your largest
real subscription needs; whichever of it and `REALTIME_MAX_MESSAGE_BYTES` is smaller applies.

The size cap, and `GRAPHQL_MAX_DOCUMENT_LINES`, shared with HTTP, bound how much there is to parse. What bounds validation is the document's shape, checked after
parsing and before validation, as on `POST /graphql`: `GRAPHQL_MAX_TOKENS`, `GRAPHQL_MAX_SELECTIONS` and
`GRAPHQL_MAX_OVERLAPS`, kernel settings shared by both doors and explained with the [GraphQL door's
limits](../architecture/doors.md#limits). Validation's slowest rule compares every pair of fields sharing a
response name at one place, every pair of fragment spreads there, and every field against every spread, so a
document under 8 KiB (263 small fragments spread into one selection, say) used to hold the event loop for a large
part of a second. Within the bounds, the slowest document validates in about 7 ms on an Apple M-series laptop; over them, counting takes under a millisecond and the
`subscribe` still spends its subscribe from the pace. Everything else is a
`REALTIME_*` or `GRAPHQL_*` setting: see [Realtime settings](realtime.md#settings) and the [settings
reference](../reference/settings.md). `REALTIME_MAX_SUBSCRIPTIONS` counts `/realtime` channels and does not apply
here. How subscription work shares the database pool is in [What it costs](#what-it-costs).

## What it costs

Subscriptions run in the same process as requests, on the same event loop and the same database pool. Per
event, in each process that has subscribers for it:

- **One re-read per receiver group.** A receiver group is one caller (actor) in one organization. Every
  subscriber of the change in that group shares one read of the record and its policy checks, and the
  group's subscriptions share one load of each relation their selections ask for. Distinct callers multiply
  the cost: `orderCreated` with 1,000 signed-in users subscribed costs 1,000 re-reads (and 1,000 loads of each
  relation selected) per order created, where 1,000 sockets of one caller cost one. A JSON event costs one
  policy check, in a read-only context, per group. An `orderDeleted(id:)` subscriber's group also re-reads that record on each of its
  updates (to notice when it loses sight of it), though no update is sent to it.
- **About eight re-reads in flight per process.** One task delivers the process's publications one at a time,
  in order; each re-reads at most eight groups at once, each within 5 seconds, all within 30. A busy model
  with many distinct subscribers therefore delivers on the order of (eight divided by the time of one re-read)
  groups a second in all, and publications past that wait, up to 10,000 (then are dropped).
- **The database pool is shared with requests.** Group re-reads (and JSON policy checks), relation loads,
  subscribe checks and subscription re-checks can each hold up to eight database connections at once in a
  process, and credential re-checks up to four (turns of their own, so a revoked credential is noticed even
  while subscription re-checks hold theirs), so subscription work can hold 36 at a burst, against a default
  pool of 15 (`DATABASE_POOL_SIZE` 5 plus `DATABASE_MAX_OVERFLOW` 10). Size the pool for your requests plus
  that, or a burst makes requests wait for a connection (up to `DATABASE_POOL_TIMEOUT`). A check or re-check
  waits for its turn within its 5-second bound, so a stalled database cannot queue one past it.
- **A statement that outlives its event is stopped by the database.** An event that takes more than 5 seconds
  ends its subscription with `busy`, but its relation loads are shared by the receiver group, so ending one
  subscription cannot cancel them. So every read-only context delivery opens (group re-reads, the existence check
  for a subscriber that lost sight of its record, JSON policy checks, and relation loads) asks the database to
  stop any one of its statements after 5.5 seconds (the event bound plus half a second). The statement fails
  (a subscriber still waiting on it gets `busy`), and its relation-load slot and pool connection are free again
  at most 5.5 seconds (6 on SQL Server) after it started (about half a second after the event bound, for a statement that started
  with its event), however long the stalled query would have taken. The bound is per statement, not per event:
  a load made of several statements can hold its slot for 5.5 seconds from the start of the last one. How each
  database stops a statement:

  | Database | How | Past the bound |
  |---|---|---|
  | PostgreSQL | `SET LOCAL statement_timeout` at the start of the context's transaction (one statement more per context) | error 57014 (query canceled) |
  | MySQL | the `MAX_EXECUTION_TIME` optimizer hint on each statement that starts with SELECT (MySQL takes it nowhere else, so a CTE or a parenthesised query in your own policy or scope goes unbounded) | error 3024; a statement that is only `SLEEP()` returns 1 instead |
  | MariaDB | `SET STATEMENT max_statement_time=5.5 FOR` before each read (a SELECT, a CTE, a parenthesised query) | error 1969 |
  | SQL Server | the ODBC driver's query timeout (whole seconds: 6), which cancels the statement on the server | `HYT00` (query timeout expired) |
  | SQLite | not bounded: it runs in the app's own process, with no server-side statement to stop | (a lock wait is bounded by `DATABASE_LOCK_TIMEOUT`) |

  Nothing is left on the connection for the next context to use it: the PostgreSQL setting ends with the
  transaction, MySQL's and MariaDB's travel with each statement, and the SQL Server timeout is put back when the
  connection next begins a transaction or goes back to the pool. Requests, jobs, subscribe checks and re-checks
  are not bounded this way: the last two are cancelled at their own 5-second bound, and whether that also stops
  a statement already sent depends on the database driver.
- **Then the selection runs once per group and document** over the shared row, in memory: the group's
  subscriptions with the same document, variables and operation name share one run and its result, and each
  other document runs its own. Two different callers never share a run, even when their roles and policies
  would give the same answer: a policy or list scope may read the actor's id as well as its roles (as an
  owner check does), so only one caller (the same actor type, id and roles, in the same organization) is known to
  see the same thing. Policies and scopes must decide from those and the record alone. What still grows with every
  subscriber is handing the result over: Strawberry's per-event result handling and one frame per subscription.
- **Memory**: the benchmark records the server's peak memory per configuration, all at 200 subscribers: 257
  MiB with a flat selection and events sent one at a time (that run also served 200 `/realtime` sockets), and
  474 MiB (flat), 657 MiB (one relation) and 423 MiB (ten callers) when events were sent with up to 200 in
  flight. Those three peaks include the backlog of events waiting to be delivered, so they show memory under
  overload, not a cost per subscriber.

The [subscriptions benchmark](https://github.com/moluwole/Bast/blob/main/bench/ladder/results-subscriptions.json)
(`bench/ladder/subscriptions.py`) measures one process (one Granian worker, SQLite, memory broker) with its
load client on the same machine, so read its figures as a floor on that machine, not a promise. At 200
subscribers to `tickCreated`, the delivered rate stopped rising at about **33,000 events a second** (a
selection of two scalar fields, every socket one anonymous caller, creates sent with 8 in flight). Beside it:
about 18,000 a second when the selection adds one belongs-to relation, and about 19,000 when the 200 sockets
belong to 10 distinct signed-in callers. One create at a time reached the last of the 200 subscribers in
10.5 ms (median, end to end from before the create request was sent).

Sharing a run within a group was measured against the code before it: a selection with one belongs-to relation,
one create request in flight at a time (the next is sent when the previous returns, not when it is delivered),
median of three runs, the code before first and then this code for each setting. The load client shares the
machine's CPU with the server, and the machine was busier than for the figures above, so compare the pairs, not
their rates with those. The exact figures are in the results file, under the `relation_*` keys.

| Subscribers | Distinct callers | Before (events/s) | After (events/s) | Median to the last subscriber, before → after |
|---|---|---|---|---|
| 200 | 1 | 12,400 | 24,300 | 23 → 13 ms |
| 200 | 10 | 7,400 | 10,400 | 54 → 41 ms |
| 1,000 | 10 | 8,300 | 19,300 | 200 → 104 ms |
| 1,000 | 100 | 4,900 | 6,900 | 601 → 522 ms |
| 1,000 | 1,000 | 910 | 890 | 57 s both |

The fewer distinct callers, the more is shared. With 1,000 callers, each with one socket, nothing is shared: the
rates are within 2% of each other, which three runs cannot tell apart from noise. That setting is far past what
one process can deliver (each create is 1,000 re-reads and 1,000 runs), so the 57 s is time spent queued behind
earlier events, not the cost of one; one of its open-loop rounds after the change ran past the benchmark's 120 s
limit for a round. The 24,300 a second at one caller is about 120 creates a second, near what the create
request itself sustains here, so do not read it as a ceiling for delivery. Many signed-in subscribers to a busy model are still bounded by
the per-group re-read, not by this.

## Close codes

The codes of [`/realtime`](realtime.md#ending-connections), with three of the protocol's own:

| Code | When | Reconnect? |
|---|---|---|
| `1001` | the app's lifespan shuts down (under Granian clients see `1006`; treat them alike) | yes, with backoff |
| `1009` | a message over `REALTIME_MAX_MESSAGE_BYTES` | fix the client |
| `1011` | an unexpected error, or the database was unavailable at `connection_init` | yes, after a pause |
| `1013` | the client read too slowly, or a subscription had `REALTIME_SEND_QUEUE` events waiting | yes, and keep up |
| `4400` | a message the door cannot read (not JSON, an unknown `type`, a `subscribe` without `id` or `query`, a binary frame), or a `connection_init` payload it cannot use | fix the client |
| `4401` | the credential in `connection_init` is refused (no frame is sent first: the close reason is the refusal's message, such as "Your session has expired; sign in again"), or a `subscribe` or `complete` arrived before `connection_ack` | sign in again |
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

The headers are not kept. They live in the tab's memory only: Bast's GraphiQL page turns off GraphiQL's
`shouldPersistHeaders` (Strawberry's own page turns it on), which also hides its toggle in the settings dialog,
and drops the headers GraphiQL saves with each query in its history, favourites and tabs. Close or reload the
tab and the headers editor is empty again. The query, variables, history and favourites are still kept in the
browser's `localStorage`; two runs of one query with different headers are one history entry.

Development snapshots of `main` before 2.0.0a1 kept the headers. The page removes what they saved (the headers
editor, and the headers in the history, favourites and tabs) when it next loads, so open GraphiQL once on each
origin you used it on, or clear the site's data.

The page does this with a short inline script in its `<head>`. A `Content-Security-Policy` you add in front of
GraphiQL that allows inline scripts by hash needs that script's hash too.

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
  WebSocket only. A subscription operation sent to `POST /graphql` (as JSON, in a batch, or asking for
  `multipart/mixed` or `text/event-stream`) is answered with `data: null` and one error, code `bad_request`:
  "Subscriptions are served over WebSocket at /graphql."
- **No `subscriptions-transport-ws`** (the older protocol, subprotocol `graphql-ws`). Only
  `graphql-transport-ws`.
- **No actions, so no `ctx`.** The GraphQL WebSocket runs subscriptions only; actions are not called over it. Its connection limit counts the client address after `TRUSTED_PROXIES`, as the other doors do.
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
| `error` with `busy` on a running subscription | one event took over 5 seconds to run (a slow relation load), or its re-check after a role change took over 5 seconds | subscribe again; look for slow relation or policy queries |
| `error` with `not_found` on `orderUpdated(id:)` or `orderDeleted(id:)` | an update showed the subscriber can no longer see that record | stop watching it, or query it to see why |
| closed `1013` during a bulk write | a subscription had `REALTIME_SEND_QUEUE` events waiting (`created`, `deleted` and declared events are not coalesced) | commit bulk writes in chunks, or raise `REALTIME_SEND_QUEUE` |
| subscribed, but no event arrives | the change was rolled back, made with raw SQL, in another organization, or the subscriber may not read the record; or another process made it with `REALTIME_BROKER=memory` | check the record's `get` policy and scopes, and use Redis with several processes |

## Related

- Features: [Realtime (WebSockets)](realtime.md), [Events](events.md), [Organizations](organizations.md),
  [Auth](auth.md).
- How-to: [One action, REST and GraphQL](../how-to/rest-and-graphql.md#subscribe-to-changes-over-graphql).
- Concepts: [REST, GraphQL, MCP and WebSocket doors](../architecture/doors.md#subscriptions), [Known
  limitations](../limitations.md#graphql-subscriptions).
- Reference: [Settings](../reference/settings.md), [Errors](../reference/errors.md#the-graphql-error-shape),
  [Testing](../reference/testing.md#graphql-subscriptions).
