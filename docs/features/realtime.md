# Realtime (WebSockets)

The `realtime` feature adds a **WebSocket door** at `/realtime`, next to `/api`, `/graphql` and `/mcp`. A
client opens one connection and then does two things on it: it **calls actions**, and it **receives pushes**
that your code publishes to channels. A call runs through the same pipeline as a REST call: the same
caller, organization, policy, transaction, audit entry and events. A push reaches only the connections whose
caller may read what it carries.

Use it for live updates: an order's status, a notification, a dashboard, output that is produced over time. It
is a push channel, not a message queue: see [What it does not do](#what-it-does-not-do).

The same feature serves [GraphQL subscriptions](graphql-subscriptions.md) at `/graphql`, on the same
connections, limits and broker: see [GraphQL subscriptions](#graphql-subscriptions) below.

## Turning it on

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "realtime"]
```

Needs: nothing in `features` beyond `"realtime"`. Calls and record channels need `database`, and callers
other than anonymous ones need `auth` (and `organizations` for tenancy), exactly as on REST.

Pushes are fanned out by a **broker**, chosen with `REALTIME_BROKER`:

| `REALTIME_BROKER` | Needs | Pushes reach |
|---|---|---|
| `redis` (the default) | `REDIS_URL` and `pip install "Bast[realtime]"` | the connections of **every process**, on every server that shares the Redis |
| `memory` | nothing | the connections of **the process that published**, and no others |

```sh
export REALTIME_BROKER=redis
export REDIS_URL=redis://localhost:6379/0
```

Without `REDIS_URL`, start-up stops with `'realtime' needs REDIS_URL (or REALTIME_BROKER=memory, one process
only): set it in the environment or .env`.

!!! warning "The memory broker is for one process"
    With `REALTIME_BROKER=memory`, a push made in one process reaches **only that process's connections**.
    Run several workers or servers and a client connected to another one never sees it, and nothing says
    so. Use `memory` for tests, development and a single process. Use Redis everywhere else.

Redis here is plain pub/sub on one channel (`REALTIME_REDIS_CHANNEL`, default `bast:realtime`). It uses the
same Redis or Valkey server as [jobs](jobs.md) and [rate limiting](rate-limiting.md), and it keeps nothing.
Apps that share one Redis need different channel names.

**The Redis channel is trusted.** Each process delivers whatever arrives on `REALTIME_REDIS_CHANNEL` as it is:
anyone who can `PUBLISH` there can push topic data to any organization's subscribers, and can make
connections re-check their caller. (A record push cannot leak a record: each receiver's copy is read from the
database.) Give Redis a password or an ACL, keep it on a private network, and never share it with code you do
not trust.

**With Redis, every process sees every publication.** A process drops one with no local subscriber before it
queues, but the publish still reaches every process: the work grows with the number of processes times the
rate of publications. Keep busy channels specific (a record channel, not one topic for everything).

## Connecting

Connect a WebSocket to `/realtime`. The first message must be `auth`:

```js
const ws = new WebSocket("wss://api.example.com/realtime");
ws.onopen = () => ws.send(JSON.stringify({type: "auth", token: accessToken, organization: 12}));
ws.onmessage = (event) => console.log(JSON.parse(event.data));
```

The server answers `ready`:

```json
{"type": "ready", "actor": {"type": "user", "id": "3"}, "organization": 12}
```

- **The credential goes in the first message, never in the URL.** URLs end up in logs. Anything in the
  handshake's `Authorization`, `X-API-Key` or organization header is ignored, so only the `auth` message
  carries a credential.
- `auth` takes an access token (`token`), an API key (`api_key`), or neither, which is an anonymous
  connection. Not both. `organization` is the organization to act in, as the organization header is on
  REST ([Organizations](organizations.md)).
- The caller is resolved by the same steps as REST. A credential Bast refuses closes the connection
  `4401`; a caller who may not act in that organization closes it `4403`. See [Ending
  connections](#ending-connections).
- A first message that is not `auth`, a binary frame, or a second `auth` closes the connection `4400`.
- No `auth` within `REALTIME_AUTH_TIMEOUT` (5 seconds) closes it `4408`.
- A credential refused at `auth` is audited, as action `realtime.connect`, the way REST audits a refused
  credential.

**Origin.** A browser always sends an `Origin` header. It must be the app's own origin (`APP_URL`), or one of
`CORS_ALLOWED_ORIGINS`; otherwise the handshake is refused with HTTP `403`. A wildcard
(`CORS_ALLOWED_ORIGINS=*`) does **not** admit sockets: it lets any page read open responses, but it would let
any page open a connection as a signed-in user's browser, so list the origins by name (origins named beside a
`*` are still let in). A client that sends no
`Origin` (a script, a server) is accepted: the credential is what protects the connection.

**One organization per connection.** The `auth` message fixes the organization for the life of the
connection. To act in another, open another connection. A connection only ever receives pushes published in
its own organization.

## The messages

Every message is a JSON text frame: an object with a `type`. Binary frames are not accepted.

### From the client

```json
{"type": "auth", "token": "<access token>", "organization": 12}
{"type": "auth", "api_key": "bast_..."}
{"type": "auth"}
{"type": "call", "id": "c1", "action": "place_order", "input": {"item": "tea"}}
{"type": "subscribe", "id": "s1", "channel": "orders.42"}
{"type": "unsubscribe", "id": "s2", "channel": "orders.42"}
{"type": "ping", "id": "p1"}
```

`id` is a string of 1 to 64 characters that you choose; the answer carries the same one. A `ping` may leave it
out. A channel name is at most 200 characters.

### From the server

```json
{"type": "ready", "actor": {"type": "user", "id": "3"}, "organization": 12}
{"type": "result", "id": "c1", "data": {"id": 42, "item": "tea", "owner_id": 3}}
{"type": "error", "id": "c1", "error": {"code": "forbidden", "message": "Not allowed", "details": null}}
{"type": "subscribed", "id": "s1", "channel": "orders.42"}
{"type": "unsubscribed", "id": "s2", "channel": "orders.42"}
{"type": "message", "channel": "orders.42", "event": "updated", "data": {"id": 42, "item": "tea"}}
{"type": "pong", "id": "p1"}
```

- `result.data` is exactly the body REST would answer with.
- `error.error` is [REST's error body](../reference/errors.md): the same `code`, `message` and `details`.
  `id` is `null` when the error answers no message (a refused `auth`).
- A message the door cannot read (not JSON, not an object, an unknown `type` or field, a bad `id`) gets an
  `error` with code `bad_request`. The connection stays open.
- `message` is a push. It has no `id`, because no one asked for it.

## Calling actions

A `call` runs the action named in `action`, with `input` as its JSON object, the way REST does with a body.
Inputs and results use REST's spelling (snake_case, a record as `<param>_id`).

```json
{"type": "call", "id": "c1", "action": "place_order", "input": {"item": "tea"}}
```

```json
{"type": "result", "id": "c1", "data": {"id": 42, "item": "tea", "owner_id": 3}}
```

It is the one pipeline, so:

- **The caller is resolved again on every call**, from the credential the connection authenticated with. An
  expired, revoked or removed caller is refused on its next call, even before the connection is closed.
- The **policy**, the **organization**, the **transaction**, the **audit entry** (with `via="websocket"`)
  and the **events** are the same as over REST.
- **Rate limits** apply. A `RateLimit` enforces on the WebSocket door unless its `doors` leave `"websocket"`
  out ([Rate limiting](rate-limiting.md#declaring-limits)).
- **Middleware** sees the connection. Request middleware sees the WebSocket scope, and action middleware sees
  each call with `via == "websocket"` ([Middleware](middleware.md)).
- **Errors** are REST's: `forbidden`, `not_found`, `validation_error` with its `details`, `rate_limited` with
  `details.retry_after`. A server error shows only `internal_error` and a generic message.

An action that takes **file uploads** is refused with `unsupported_media_type`: files are multipart, which a
WebSocket has no way to carry. Call it over REST, or send a [storage](storage.md) reference as JSON.

An action the app does not serve is `not_found`. An action that is `internal` cannot be called here, as over
REST.

A connection handles **one message at a time**, in order. A slow call holds up the messages behind it on that
connection (a `ping` waits too). A client that wants calls in parallel opens a second connection.

## Channels

You receive pushes by subscribing to a **channel**. There are two kinds.

### Topics

A topic is a name you declare, with the policy that decides who may subscribe:

```python
# config/realtime.py
from bast import realtime

realtime.channel("alerts", policy="alerts.read")
```

```python
from bast import policy
from bast._context import Actor


@policy("alerts.read")
def can_read_alerts(actor: Actor, record: object | None) -> bool:
    return "admin" in actor.roles
```

The policy is checked **with no record** (`record` is `None`), as a policy for a list is. The name is
lowercase letters, digits and `_ . : -`, starting with a letter, at most 200 characters. Declaring a name
again with the same policy changes nothing; with a different one, it is a `ConfigurationError`. A name that
looks like a record channel (`orders.42`) is refused.

An undeclared name is `not_found` when a client subscribes, and `ConfigurationError` when your code
publishes to it.

### Record channels

Every model with a served CRUD `get` has a channel per record: `"<plural>.<id>"`, with the plural from
`Meta` (`orders.42`, `order_items.7`). There is nothing to declare.

Subscribing needs **what `get` needs**: the record must be visible to the caller in their organization
through the list scopes, and the `get` policy must allow it. That includes a record of a
[global model whose rows belong to an organization](../actions.md#records-that-belong-to-an-organization):
another organization's is `not_found`. A record that does not exist, or that the
caller's scopes hide, is `not_found`. One the policy refuses is `forbidden`. The id is written as `str(id)`,
with **no leading zeros** (`orders.042` is not a channel), so one record has one name.

With [public ids](../models.md#public-ids), a record's channel is named by its public id instead
(`orders.0b7e9a1c-…`, the UUID in lowercase as the API writes it), and the integer names no channel
(`not_found`, as for a record that does not exist). A push names the record by its public id too:
`deleted` sends `{"id": "<public id>"}`. The `ready` message's `actor.id` and `organization` are the user's
and the organization's public ids, and `auth`'s `organization` must be the organization's public id. With a slug public id, do not declare a
topic named like one of a model's records (`orders.vip` when an order's slug may be `vip`): name topics
with a prefix that is no model's plural.

### Subscribing

```json
{"type": "subscribe", "id": "s1", "channel": "orders.42"}
```

```json
{"type": "subscribed", "id": "s1", "channel": "orders.42"}
```

Subscribing to a channel you already hold answers `subscribed` again. `unsubscribe` answers `unsubscribed`
(also when you were not subscribed). A connection may hold at most `REALTIME_MAX_SUBSCRIPTIONS` channels
(100); one more is `bad_request`. Each `subscribe` to a channel not yet held costs a policy check (and, for a
record channel, a database read), so they are paced per connection: a burst of 20, then 5 a second. Past
that a `subscribe` is answered `rate_limited` and nothing changes; wait and send it again.

Every channel is **per organization**. A name carries no organization id: a connection receives only what is
published in the organization it authenticated in, so there is nothing to guess.

## Publishing

Publish from an action, a job or any code that runs in a context:

```python
from bast import Action, Context, realtime


class Announce(Action):
    """Tell every admin who is watching."""

    policy = "authenticated"

    async def handle(self, ctx: Context, text: str) -> dict[str, bool]:
        realtime.publish("alerts", {"text": text})
        return {"ok": True}
```

```python
async def handle(self, ctx: Context, order: Order, owner_id: int) -> Order:
    order.owner_id = owner_id
    await order.save()
    realtime.publish_record(order, event="updated")
    return order
```

| Function | Sends |
|---|---|
| `realtime.publish(channel, data, *, event="published", organization_id=None)` | `data` (any JSON value) to the subscribers of the declared topic `channel` |
| `realtime.publish_record(record, *, event="updated", organization_id=None)` | a notice about `record` to the subscribers of its channel, `"<plural>.<id>"` |

`event` is lowercase letters, digits and `_ . : -`, starting with a letter, at most 64 characters. The
organization is the context's. For a record of a tenant model it is the record's own `organization_id`.
`organization_id=` overrides it, for system code that runs in none.

What to know:

- **Nothing is sent until the transaction commits.** A publish is queued as an event, like `ctx.emit`. If the
  action fails and rolls back, nothing goes out.
- **Topic data is taken at publish time**, as JSON. Changing the object afterwards does not change what is
  sent. Data that is not JSON is a `ConfigurationError` at the `publish` call.
- **A record push carries no data through the broker.** Each receiver reads the record again, **as
  themselves**, with their organization, list scopes and `get` policy, and gets it rendered as REST's `get`
  would. A record they may not see is skipped without a word. So a push never shows a connection more than a
  REST `get` would, and one record can reach two subscribers in different shapes if their fields differ.
- **`event="deleted"` sends only the id**, `{"id": 42}`, to whoever is subscribed: the record is gone, so
  there is nothing to read.
- A push to a channel nobody holds, or in an organization with no connection, goes nowhere. That is not an
  error.

A subscriber sees:

```json
{"type": "message", "channel": "orders.42", "event": "updated", "data": {"id": 42, "item": "tea", "owner_id": 3}}
{"type": "message", "channel": "orders.42", "event": "deleted", "data": {"id": 42}}
```

### What delivery promises

Within one process, pushes reach a connection **in the order they were published** (one worker delivers them,
one at a time). Across processes there is no order guarantee, and **there is no guarantee of delivery at
all**. Pub/sub is fire-and-forget: a client that is disconnected misses what was published meanwhile, a
process that restarts misses what it was not subscribed for, and a client that is too slow is closed, not
buffered for ([Limits](#limits)). Bast keeps no history and has no replay. When a client reconnects, have it
read the current state (with a `call`, or over REST) and then subscribe. Treat a push as "something changed,
look again", not as the only record of it.

One ordering is guaranteed everywhere: **a commit's re-checks win over its data.** When one commit both changes
data and changes someone's access (it removes a member, revokes or rotates an API key, signs a user out
everywhere, resets a password), the re-check reaches the broker before any of that commit's publications,
whatever order your code made the changes in. Each process starts the re-check as soon as it arrives, and a
publication for a connection being re-checked waits until that re-check ends. So the person whose access the
commit took away never receives what the same commit changed: their connection has closed by then. It fails
closed when the re-check cannot finish:

- A re-check still running 5 seconds after the change arrived (a stalled database) costs its connection every
  publication until it ends, and is logged once. Publications wait for it only within those 5 seconds, so it
  never holds up delivery to everyone else for longer.
- A re-check that fails with an error that is no refusal (see below: the connection is kept) costs its
  connection every publication until a later re-check succeeds.

This holds on `/realtime` and for GraphQL subscriptions, with the memory broker and with Redis. It relies on the
re-check being published: if Redis cannot be reached for that one publish (it is logged, "a publication was
dropped"), no process re-checks at once, and the connection may receive publications, including that commit's,
until the periodic re-check closes it within `REALTIME_RECHECK_INTERVAL`. A role change has no at-once re-check
(see below), so this ordering does not cover it.

A pushed record is read once per group of receivers (the same caller in the same organization), up to eight
groups at a time. A group whose read takes over five seconds misses that push, and so does every group not
read 30 seconds after the publication's delivery began; the others do not wait for them, and the miss is
logged with the channel and how many groups got it.

## GraphQL subscriptions

With `realtime` on, a model that sets `Meta.subscriptions`, or an event declared with
`graphql.subscription(...)`, can be subscribed to over GraphQL: a WebSocket at `/graphql` speaking
`graphql-transport-ws` (Apollo Client, urql, GraphiQL). It is this door with another protocol:

- **The same connection.** The credential arrives in the first message (`connection_init` instead of `auth`),
  is resolved by the same steps, and is held the same way: expiry `4440`, revocation `4441`, removal `4442`,
  the periodic and forced re-checks. The origin check and the caps on connections waiting to authenticate are
  the same.
- **The same limits.** `REALTIME_MAX_CONNECTIONS_PER_USER` counts `/realtime` and `/graphql` connections
  together. `REALTIME_AUTH_TIMEOUT`, `REALTIME_IDLE_TIMEOUT`, `REALTIME_MAX_MESSAGE_BYTES`, `REALTIME_SEND_QUEUE`
  and the subscribe pace apply as here. `GRAPHQL_MAX_SUBSCRIPTIONS` (20) takes the place of
  `REALTIME_MAX_SUBSCRIPTIONS`, and `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` (8 KiB) bounds a subscribe's document, whose lines and shape the GraphQL
  limits bound as on HTTP (`GRAPHQL_MAX_DOCUMENT_LINES`, `GRAPHQL_MAX_TOKENS`, `GRAPHQL_MAX_SELECTIONS`, `GRAPHQL_MAX_OVERLAPS`).
- **The same close codes**, plus the protocol's own: `4406` (no `graphql-transport-ws` subprotocol), `4409`
  (a subscription id already running) and `4429` also for a second `connection_init`.
- **The same delivery.** Through the same broker, after the commit, re-read as each receiver, with no replay.

Unlike a record channel, nothing is published by hand: `save()` and `delete()` of a model that opted in publish
its changes. See [GraphQL subscriptions](graphql-subscriptions.md).

## Ending connections

The server ends a connection with a close code. A client should read it to decide whether to reconnect.

| Code | Name | When | Reconnect? |
|---|---|---|---|
| `1001` | going away | the app's lifespan shuts down and closes the connections itself (see the note below) | yes, with backoff |
| `1006` | abnormal closure | not sent by Bast: the client sees it when the connection drops without a close frame, as when Granian stops | yes, with backoff |
| `1009` | too big | a message over `REALTIME_MAX_MESSAGE_BYTES` | fix the client |
| `1011` | internal error | an unexpected error in the door, or the database was unavailable at `auth` | yes, after a pause |
| `1013` | try again later | the client read too slowly: `REALTIME_SEND_QUEUE` messages were waiting | yes, and keep up |
| `4400` | bad message | a binary frame, a first message that is not `auth`, a second `auth`, or an `auth` the door cannot use | fix the client |
| `4401` | unauthenticated | the credential in `auth` is refused, an expired one included (the error frame's code is then `session_expired`) | sign in again |
| `4403` | forbidden | the caller may not act in the organization `auth` named | no |
| `4408` | timeout | no `auth` within `REALTIME_AUTH_TIMEOUT`, or nothing sent for `REALTIME_IDLE_TIMEOUT` | yes |
| `4429` | too many connections | the caller holds `REALTIME_MAX_CONNECTIONS_PER_USER` already | close one first |
| HTTP `429` | too many waiting | the handshake is refused: the client address holds `REALTIME_MAX_PENDING_PER_ADDRESS` connections that have not sent `auth` yet, or the process holds `REALTIME_MAX_PENDING` | yes, with backoff |
| `4440` | expired | the access token expired, or a re-check was refused with `CredentialExpired` (an app's own session past its expiry) | refresh the token, then reconnect |
| `4441` | revoked | the credential no longer authenticates: a key revoked or rotated, signed out everywhere, an account deactivated or deleted | sign in again |
| `4442` | removed | the caller may no longer act in the organization (a member removed or suspended; see below) | no |

**Treat `1001` and `1006` alike: reconnect with backoff.** Under Granian (`panther run`), stopping the server
drops open WebSocket connections without a close frame, before the app's lifespan can close them, so clients
see `1006`, not `1001`. `1001` is what the app sends when its own lifespan shuts the connections down. Do not
depend on receiving it.

The names are the members of `bast.realtime.CloseCode`. When the server refuses a connection it also sends an
`error` message first, so the reason is in the body as well as the code. (GraphQL subscriptions at `/graphql`
use these codes too, with `4406` and `4409` of their own, and send nothing before closing: see [their close
codes](graphql-subscriptions.md#close-codes).)

### How a connection learns it must end

- **Expiry is exact.** A connection authenticated with an access token closes `4440` at the token's `exp`,
  not at the next check. A credential of an app's own step has no `exp` Bast can read: it closes `4440` when
  a re-check is refused with `CredentialExpired`.
- **Known revocations are immediate.** Revoking or rotating an API key and signing out everywhere (and a
  password reset) trigger a re-check of the affected connections **in every process** as soon as the change
  commits.
- **Removing a member is immediate.** Bast's `remove_member` action emits `member.removed`, and the member's
  connections in that organization close `4442` in every process as soon as it commits. Nothing that commit
  changed reaches them first ([What delivery promises](#what-delivery-promises)). Code of yours that
  deletes a `Membership` another way should emit the same event in the same action
  (`ctx.emit("member.removed", {"organization_id": org_id, "user_id": user_id, "role": role})`); without it,
  the periodic re-check closes them.
- **Suspending a member is immediate too.** Bast's `suspend_member` action emits `member.suspended`, handled
  the same way. Code of yours that sets a `Membership`'s status itself, or whose
  [membership check](organizations.md#your-own-membership-check) starts refusing someone, emits
  `member.suspended` with the same payload for the same effect.
- **Everything else is caught by the periodic re-check**, every `REALTIME_RECHECK_INTERVAL` (30 seconds, each
  connection's first at a random point in the second half of the first interval, so connections opened together do not
  re-check together): an account your code deactivates, a membership row deleted by hand, **a role change**.
  The longest such a change can go unnoticed is about that interval. A refused re-check is audited as action
  `realtime.recheck`.
- **Calls re-check too.** Each `call` resolves the caller again, so a revoked caller cannot act in the
  meantime. A call refused because of the caller also schedules a re-check at once.
- **When roles change**, the connection's subscriptions are checked again. A subscription the caller may no
  longer hold is dropped, and the connection stays:

    ```json
    {"type": "unsubscribed", "id": null, "channel": "alerts"}
    ```

  A subscription whose check cannot run (the database is down, it times out, any other error) is dropped the
  same way and logged: it **fails closed**, since the connection already runs as the new caller and no later
  re-check would see the role change to check it again. The client may subscribe again, and is checked then.
  (GraphQL subscriptions end the same way, answered with an `error` of `internal_error` or `busy`.)

A re-check of the caller itself that fails for a reason that is not a refusal (the database is down) is logged
and the connection kept, still as the caller it had: the next re-check tries again and sees any role change
then. Every `call` resolves the caller again anyway. Credential re-checks take turns of their own, at most four
at once per process, so subscription re-checks waiting on a stalled database never delay noticing a revoked
credential. One that has no turn and answer within 5 seconds is tried again, waiting half a second and doubling
up to 5 seconds between tries, until it runs or the connection closes: a busy process delays a revocation,
never drops it. The re-check a refused call asks for is skipped while every turn is taken, so calls refused in
a loop cannot take turns from revocations.

When roles change, each channel is held from that moment until its check passes: a publication on it meanwhile
is not sent (it is dropped, not queued), so a demoted member never receives what only the old roles allowed.
Each check has 5 seconds, its wait for one of the eight process-wide turns included. The channels are checked
one after another, so a connection holding many of them on a stalled database takes up to 5 seconds per channel
to finish.

## Limits

| Limit | Setting (default) | What happens past it |
|---|---|---|
| Message size | `REALTIME_MAX_MESSAGE_BYTES` (65536) | closed `1009` |
| JSON nesting (arrays and objects from the message's root) | `REQUEST_MAX_JSON_DEPTH` (64) | answered `error`, `bad_request`, as a message that is not JSON (before `auth`, closed `4400`) |
| Connections per caller | `REALTIME_MAX_CONNECTIONS_PER_USER` (10) | the new connection is closed `4429` |
| Subscriptions per connection | `REALTIME_MAX_SUBSCRIPTIONS` (100) | the `subscribe` is answered `bad_request` |
| Silence | `REALTIME_IDLE_TIMEOUT` (60 s) | closed `4408`. Any message counts, a `ping` included |
| Time to `auth` | `REALTIME_AUTH_TIMEOUT` (5 s) | closed `4408` |
| Waiting for `auth`, per client address | `REALTIME_MAX_PENDING_PER_ADDRESS` (10) | the handshake is refused `429` |
| Waiting for `auth`, per process | `REALTIME_MAX_PENDING` (1000) | the handshake is refused `429` |
| Subscribes | a burst of 20, then 5 a second | the `subscribe` is answered `rate_limited` |
| Subscribe checks across the process | eight at once, each within 5 s, waiting for a turn included | the `subscribe` is answered `busy`; send it again after a backoff |
| Unsent messages | `REALTIME_SEND_QUEUE` (256) | a slow client is closed `1013`; Bast never buffers without limit |

- **Connections are counted per caller, per process.** Run four processes and one caller may hold up to four
  times the limit. **Anonymous** connections are counted per client address, which behind a proxy is the real
  client only if the proxy is listed in `TRUSTED_PROXIES` ([Rate limiting](rate-limiting.md#client-addresses-and-trusted-proxies));
  otherwise every anonymous client shares the proxy's address. An IPv6 client counts by its `/64`, as the rate
  limiter counts it.
- **The waiting-for-`auth` caps stop one address, not one network.** A client holding many addresses (an
  IPv6 `/56` is 256 `/64`s) can fill `REALTIME_MAX_PENDING` with sockets that never authenticate, and new
  connections to that process are refused `429` until they time out (`REALTIME_AUTH_TIMEOUT`). Connections
  already open are not affected. Limit the rate of new WebSocket connections per network at the proxy.
- **There is no cap on all connections together.** Each holds a socket, so the process's open-file limit
  (`ulimit -n`) is the real ceiling: raise it on a server meant for many connections, and cap connections
  at the proxy.
- **Cap the frame size at the server or the proxy.** `REALTIME_MAX_MESSAGE_BYTES` is checked once a message
  has arrived; Granian accepts a single frame of up to 16 MiB before that. Connections waiting for `auth` are
  capped (above), so this bounds what a client can make the server hold, but a proxy limit (`client_max_body_size`
  does not apply to WebSocket frames in nginx; use the proxy's WebSocket message limit where it has one) keeps
  it smaller.
- Send a `ping` now and then (every 20 to 30 seconds) to keep an idle connection open through proxies and
  past the idle timeout.
- On **shutdown** driven by the app's lifespan, every connection is closed `1001` and a new one is accepted
  and closed `1001` at once. Under Granian the server drops connections first, and clients see `1006`: treat
  the two the same.
- **Closing while a call runs:** the call is allowed to finish for up to one second. Past that it is
  cancelled, and its answer does not reach the client. A client closed mid-call should read the state
  again before it retries.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `REALTIME_BROKER` | `redis` | `redis` (needs `REDIS_URL`; every process) or `memory` (this process only) |
| `REALTIME_REDIS_CHANNEL` | `bast:realtime` | the Redis pub/sub channel; apps sharing a Redis need different ones |
| `REALTIME_AUTH_TIMEOUT` | `5` | seconds the first message has to authenticate; then closed `4408` |
| `REALTIME_IDLE_TIMEOUT` | `60` | seconds without any message from the client; then closed `4408` |
| `REALTIME_MAX_MESSAGE_BYTES` | `65536` | the largest message a client may send; larger closes `1009` |
| `REALTIME_MAX_CONNECTIONS_PER_USER` | `10` | open connections one caller may hold **in one process**; more closes `4429` |
| `REALTIME_MAX_PENDING_PER_ADDRESS` | `10` | connections one client address (an IPv6 one by its `/64`) may hold before sending `auth`; more are refused `429` |
| `REALTIME_MAX_PENDING` | `1000` | connections one process holds before they send `auth`, from every address; more are refused `429` |
| `REALTIME_MAX_SUBSCRIPTIONS` | `100` | channels one connection may hold |
| `REALTIME_SEND_QUEUE` | `256` | messages waiting to be written to one connection; full closes `1013` |
| `REALTIME_RECHECK_INTERVAL` | `30` | seconds between two checks of a connection's credential and membership |

The path is fixed at `/realtime`. The door also reads `APP_URL` and `CORS_ALLOWED_ORIGINS` (the origin
check), `TRUSTED_PROXIES` (anonymous connection counting), `REDIS_URL`, and, with `organizations` on,
`ORGANIZATION_HEADER`.

GraphQL subscriptions read these settings too, and two of their own, `GRAPHQL_MAX_SUBSCRIPTIONS` (20, the
subscriptions one `/graphql` connection may hold) and `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` (8192, the largest
document one `subscribe` may carry). `REALTIME_MAX_SUBSCRIPTIONS` counts `/realtime` channels only.

## Testing

`TestClient` drives the door in process: no server, no network, through the whole app and its middleware.
The pytest plugin builds the test app with `REALTIME_BROKER=memory` (`bast_settings`), so no Redis is needed.

```python
from bast.testing import TestClient


async def test_a_push_reaches_a_subscriber(app) -> None:
    async with TestClient(app) as client:
        user = await client.users.create(org="Acme", role="admin")
        owner = client.as_user(user)
        async with owner.websocket() as socket:
            await socket.subscribe("alerts")
            await owner.call("announce", {"text": "hello"})
            message = await socket.next_message()
            assert message["data"] == {"text": "hello"}
```

`client.websocket()` is an async context manager that yields a `RealtimeSocket`. With the default
`authenticate=True` it sends the view's credential and organization in `auth` and waits for `ready`
(`AssertionError` if it is refused). With `authenticate=False` the test sends `auth` itself, to check what
happens with a bad credential or a wrong organization. `headers=` are the handshake's (an `Origin`, say) and
`client_address=` is the peer address.

| `RealtimeSocket` | Does |
|---|---|
| `await auth(token=, api_key=, organization=)` | send `auth`; the `ready` or `error` answer. `ready` is kept as `.ready` |
| `await call(action, input)` | the `result` or `error` message answering it |
| `await subscribe(channel)` / `await unsubscribe(channel)` | the `subscribed` / `unsubscribed` answer, or an `error` |
| `await ping(id=None)` | the `pong` |
| `await next_message(timeout=)` | the next push (`TimeoutError` when none comes). Pushes that arrived while waiting for another answer are kept, in order, and returned first |
| `await no_message(wait=0.1)` | assert that no push arrives within `wait` seconds |
| `await closed(timeout=)` | wait for the server to close; its close code |
| `send_json(...)`, `receive_json(...)` | the raw frames, for protocol tests |

`await client.websocket_token()` is the access token an `as_user` view would send, for a test that builds its
own `auth` message.

To check that an action behaves the same through every door, call it with `via="websocket"`:

```python
result = await owner.call("place_order", {"item": "tea"}, via="websocket")
assert result.data == (await owner.call("place_order", {"item": "tea"})).data
```

`call(via="websocket")` **opens a connection for each call** and closes it. It counts against
`REALTIME_MAX_CONNECTIONS_PER_USER` only while it runs, so hold a `websocket()` to make many calls on one
connection. When the credential is refused at `auth`, it does not raise: it returns a failed `Result` with
the error REST would have answered.

The test client raises `LookupError` when the app does not have the `realtime` feature. See
[Testing](../testing/index.md).

## Running it

`panther run` serves the door on Granian, which speaks WebSockets, so there is nothing more to set up. Stopping or restarting it drops open connections without a close frame
(clients see `1006`, not `1001`), so clients must reconnect with backoff. Each
process holds its own connections, so with the Redis broker you can run as many as you need. Put a proxy in
front that upgrades WebSocket connections (`Upgrade` and `Connection` headers) and has a read timeout longer
than your `ping` interval ([Reverse proxy and HTTPS](../deployment/reverse-proxy.md)). A server other than
Granian must run the ASGI lifespan, because the broker starts and stops with it.

## What it does not do

- **No replay and no delivery guarantee.** See [What delivery promises](#what-delivery-promises).
- **No presence** (who is online).
- **No uploads** over the socket.
- **No automatic publishing on `/realtime`.** Saving a record does not push to its channel; you call
  `publish_record`. ([GraphQL subscriptions](graphql-subscriptions.md) are published by `save()` and `delete()`
  for the models that opt in.)
- **No personal MCP tokens or OAuth tokens.** The door resolves callers as REST does (access tokens and API keys).

## Common errors

| What you see | Why | Fix |
|---|---|---|
| `'realtime' needs REDIS_URL (or REALTIME_BROKER=memory, one process only)` | the default broker is Redis | set `REDIS_URL`, or `REALTIME_BROKER=memory` for one process |
| `'realtime' needs: pip install 'Bast[realtime]' (REALTIME_BROKER=redis uses redis)` | the Redis client is not installed | install the extra |
| the handshake is refused `429` | the client address has `REALTIME_MAX_PENDING_PER_ADDRESS` connections that have not sent `auth` | send `auth` straight after connecting; behind a proxy, list it in `TRUSTED_PROXIES` |
| the handshake is refused `403` | the `Origin` is not `APP_URL` or in `CORS_ALLOWED_ORIGINS` (a wildcard does not count) | list the origin |
| closed `4408` right away | no `auth` message within `REALTIME_AUTH_TIMEOUT` | send `auth` first |
| closed `4400` | the first message was not `auth`, or `auth` was sent twice | send `auth` once, first |
| a push never arrives with several processes | `REALTIME_BROKER=memory` | use Redis |
| a push never arrives | the transaction rolled back, or the receiver may not read the record, or they hold no subscription | check the `subscribed` answer and the record's `get` policy |
| `error` `unsupported_media_type` on a call | the action takes file uploads | call it over REST |
| `ConfigurationError: Channel 'x' is not declared` | `publish` to a topic nobody declared | `realtime.channel("x", policy=...)` |

## Related

- Features: [GraphQL subscriptions](graphql-subscriptions.md), [Auth](auth.md), [Organizations](organizations.md),
  [Audit](audit.md), [Rate limiting](rate-limiting.md), [Middleware](middleware.md), [MCP (AI tools)](mcp.md).
- Concepts: [REST, GraphQL, MCP and WebSocket doors](../architecture/doors.md), [the action
  pipeline](../architecture/action-pipeline.md), [Known limitations](../limitations.md#realtime).
- Reference: [Settings](../reference/settings.md), [Errors](../reference/errors.md).
