# Rate limiting

The `rate_limits` feature gives you **limits on how often an action may be called**. You declare
a limit on an action, such as "10 a minute per caller", and Bast refuses the calls over it with a
`429` before the action runs, or, for a limit you mark `refuse="pass"`, lets the action answer them in its own
payload ([below](#handling-a-limit-in-the-action)). It works the same on REST, GraphQL, the MCP tool door and the WebSocket door. Login, registration and
password reset are limited out of the box once the feature is on.

Use it to slow password guessing, stop one client from using up a costly action, or cap what an
MCP tool or API key can do. It is a limit per action, not a firewall: see
[What is not limited](#what-is-not-limited).

## Turning it on

```python
# config/app.py
features = ["database", "auth", "rate_limits"]
```

Needs: nothing in `features`. With `RATE_LIMIT_STORE=redis` (the default) it needs `REDIS_URL` and
`pip install "Bast[rate-limits]"`. With `RATE_LIMIT_STORE=memory` it needs neither, but each process counts
on its own ([Stores](#stores)).

```sh
export RATE_LIMIT_STORE=redis
export REDIS_URL=redis://localhost:6379/0
```

Without `REDIS_URL`, start-up stops with `'rate_limits' needs REDIS_URL (or RATE_LIMIT_STORE=memory): set it
in the environment or .env`.

## A basic example

Declare the limit on the action:

```python
from bast import Action, Context, RateLimit


class Ping(Action):
    """Answer, at most twice a minute per caller."""

    policy = "public"
    mutates = False
    path = "/ping"
    rate_limits = (RateLimit("2/minute"),)

    async def handle(self, ctx: Context) -> dict[str, bool]:
        return {"ok": True}
```

The third call within a minute is refused (this is what the app answered with `RATE_LIMIT_STORE=memory`):

=== "REST"

    ```sh
    curl -si localhost:8000/api/ping -X POST    # third call
    # HTTP/1.1 429 Too Many Requests
    # retry-after: 30
    #
    # {"error":{"code":"rate_limited","message":"Too many requests","details":{"retry_after":30}}}
    ```

=== "GraphQL"

    ```graphql
    { ping }
    ```

    ```json
    {"data": {"ping": null}, "errors": [{"message": "Too many requests", "path": ["ping"],
      "extensions": {"code": "rate_limited", "retryAfter": 30}}]}
    ```

    The response is HTTP 200, as for every GraphQL error, with a `Retry-After: 30` header on it.

The action did not run. Wait `retry_after` seconds and the same call goes through.

## Declaring limits

A limit is a `RateLimit`. An action takes a tuple of them in `rate_limits`; a call must be within
**all** of them.

```python
RateLimit("10/minute")                         # 10 a minute per caller
RateLimit("5/15minutes", by="ip")              # 5 every 15 minutes per client address
RateLimit("100/hour", by=("organization", "actor"), burst=10)
RateLimit("20/day", by="credential", doors=("rest", "tool", "websocket"), fail="closed")
```

| Argument | Default | Meaning |
|---|---|---|
| `rate` | none, required | `"<count>/<n?><unit>"`: the unit is `second`, `minute`, `hour` or `day` (a trailing `s` is fine), so `"10/minute"` and `"5/15minutes"` |
| `by` | `"caller"` | what is counted separately: one kind, or a tuple of kinds, which counts each combination ([below](#what-a-limit-counts-by)) |
| `burst` | the whole `count` | how many calls may arrive back to back before the steady rate applies |
| `doors` | all five | which doors enforce it: `"rest"`, `"graphql"`, `"tool"` (MCP), `"websocket"` ([Realtime](realtime.md)), `"page"` (the [`views` feature](views.md)'s pages). A list written before pages existed (`("rest", "graphql", "tool")`) leaves pages and WebSocket connections out: with `views` on, start-up logs a warning naming each such action, and with `realtime` on, another for the `"websocket"` door. In an app that [turns a door off](../architecture/doors.md#turning-a-door-off), a limit whose doors meet none of the doors it serves (`("rest",)` with `doors = ["graphql"]`) could never count, so start-up refuses it; an app serving no rate-limit door at all (`doors = []` without `mcp`, `realtime` or `views`) keeps every limit as it is |
| `fail` | the app's `RATE_LIMIT_FAIL` | `"open"` or `"closed"`: what this limit does when the store is down ([below](#when-the-store-is-down)) |
| `refuse` | `"raise"` | `"raise"` refuses a call over the limit before the action runs; `"pass"` runs the action with `ctx.rate_limited` set, for it to answer in its own payload ([below](#handling-a-limit-in-the-action)) |
| `scope` | none | a name several actions share one counter under: limits with the same `scope` count together, whichever action they are on ([below](#one-budget-for-several-actions)). Without it each action counts on its own |

Everything is checked when the `RateLimit` is built, so a typo such as `"10/minut"` or `by="user"` stops
the app at import time with a message naming the fix, not at the first request.

The count is a steady rate with a burst allowance, not a fixed window that resets on the clock. `"10/minute"`
allows one call every 6 seconds on average, and with the default `burst` it also lets 10 arrive together
after a quiet spell. Set `burst` lower to smooth that out: `RateLimit("10/hour", by="input:email", burst=5)`
allows 5 at once, then one every 6 minutes.

### What a limit counts by

| `by` | Counted per |
|---|---|
| `"caller"` (the default) | the signed-in **actor**, not the credential: all of a user's access tokens, refreshed ones included, share one counter. An API key is its own actor, so each key counts apart. An anonymous caller is counted by client address. |
| `"actor"` | the actor, as `caller`; an anonymous caller is counted by address |
| `"credential"` | the exact credential presented: each access token, MCP token or API key counts separately, so a refreshed access token starts a new count. An anonymous caller falls back to the client address. |
| `"ip"` | the client address ([below](#client-addresses-and-trusted-proxies)) |
| `"organization"` | the organization of the call (see [Organizations](organizations.md)) |
| `"input:<name>"` | the value of one of the action's inputs, such as `"input:email"`. Text is trimmed and compared without regard to case. A field that takes a `Decimal` is counted by its value: `12.5`, `12.50` and `1.25E+1`, sent as numbers or as strings, count as one, and so do `0`, `-0` and `0E+5`. |

Choose `caller` unless you have a reason. It follows the person, not the token: signing in again or
refreshing mints a new access token, and a limit counted per token would start from zero each time.

Use `credential` where each token or key is a separate client you want to cap, such as personal MCP tokens
([Personal MCP tokens](mcp-tokens.md)) and API keys. For a short-lived access token it resets on every
refresh, so do not rely on it there.

An `"input:<name>"` must name one of the action's input fields as a client sends it (its alias, if it has
one): `by="input:emial"` stops the app at start-up
(`config/rate_limits.py: login has no input field named 'emial'`), because a limit on a field that never
has a value would never count. If a call has no value for a part, that limit is skipped for it:
`"input:email"` when the input was not sent, `"organization"` outside an organization. Combine parts with
a tuple when you want both to hold at once: `by=("ip", "input:email")` counts each address and email pair.

What is counted is kept only as a digest, never the value, so Redis does not hold email addresses or tokens.
The digest is keyed by a key derived from `APP_KEY` for this purpose alone. Without `APP_KEY` (or with one
shorter than 32 bytes) it is unkeyed, and the app logs a warning at start-up: anyone who can read the store
could then check a guessed email against it. Set `APP_KEY`.

A counter belongs to the limit as declared: its rate, burst and `by`. Change any of them, or add a limit,
and that limit starts counting from zero. Reordering an action's limits changes nothing.

### One budget for several actions

Each action counts on its own: the same `RateLimit("60/10minutes", by="ip")` on two actions allows 60 calls to
each, 120 in all. To make several actions draw on one budget, give their limits the same `scope`:

```python
from bast import Action, Context, RateLimit

EXPORTS = (RateLimit("60/10minutes", by="ip", scope="exports"),)


class ExportOrders(Action):
    """Export the orders as a CSV file."""

    policy = "authenticated"
    rate_limits = EXPORTS

    async def handle(self, ctx: Context) -> None: ...


class ExportCustomers(Action):
    """Export the customers as a CSV file."""

    policy = "authenticated"
    rate_limits = EXPORTS

    async def handle(self, ctx: Context) -> None: ...
```

Together, the two actions allow 60 calls per client address every 10 minutes, on every door and with either
store. A scope works wherever a limit is set: an action's own `rate_limits` or its entry in `limits` in
`config/rate_limits.py`, Bast's built-in actions included (`"login"` and `"request_password_reset"` can share a
scope that way).

- **One scope, one budget.** Every limit in a scope must have the same rate, burst and `by` (with the parts of a
  tuple in the same order), or start-up stops and names both actions:
  `Rate limits in scope 'exports' differ: export_orders counts 60/10minutes by ip, export_customers counts
  30/10minutes by ip; give every limit in one scope the same rate, burst and by`. Written differently is
  fine when the counter is the same: `"60/10minutes"` and `"60/600seconds"`, or `burst` left out and `burst=60`.
- **Each action keeps the rest.** `doors`, `fail` and `refuse` may differ between the actions in a scope. A call is
  judged by its own action's limit: a call over the budget through a `refuse="pass"` limit runs with
  `ctx.rate_limited` set, while one through a `"raise"` limit is refused.
- **`sign_in` and `login` stay together.** The cookie sign-in shares Bast's `login` counters, so a limit they share
  must be in the same scope on both, or start-up stops (`Rate limits on sign_in and login would count apart: ...`).
  Leaving `sign_in` without an entry of its own does that: it follows `login`'s limits, scope included.
- **Audited per action.** A refusal is [audited](#logging-and-audit) once per counter per period; on a scope's
  shared counter that is once per action per period, so the first refusal of each action in the scope is recorded.
- **Not in `default`.** `default` gives each action its own counters, so a scope there is refused at start-up
  (`config/rate_limits.py: a scoped limit cannot be the default; ...`).
- **The name** is 1 to 64 ASCII letters, digits, `_`, `-` or `.`, checked when the `RateLimit` is built. A limit
  without a scope counts exactly as it did before scopes existed, under its action's name.

## Where the limits are set

Bast picks the limits for an action in this order and stops at the first that applies:

1. the action's entry in `limits` in `config/rate_limits.py`;
2. the action's own `rate_limits`;
3. the [built-in auth limits](#the-built-in-auth-limits), for those ten actions;
4. `default` in `config/rate_limits.py`.

`()` means no limit at all, and it wins like any other entry, so it is how you turn a built-in limit off.

An entry **replaces** what the action would otherwise have; it does not add to it or inherit from it. In
particular, an override of a built-in auth limit that leaves out `fail="closed"` fails open (or as
`RATE_LIMIT_FAIL` says) when the store is down. Keep `fail="closed"` on any limit that guards sign-in or
password reset.

`default` gives **each** action it reaches its own counters: `RateLimit("600/minute")` as the default is 600 a
minute per caller for every action, not one budget of 600 shared across them (for a shared budget, give the actions'
own limits a [`scope`](#one-budget-for-several-actions)).
Set `input:` limits per action rather than in `default`: every action the default reaches must have that
input field, or start-up stops.

```python title="config/rate_limits.py"
from bast import RateLimit

# Applies to every served action with no limits of its own.
default = (RateLimit("600/minute"),)

# Per action name: replaces whatever that action would otherwise have.
limits = {
    "login": (RateLimit("10/minute", by="ip", fail="closed"), RateLimit("5/hour", by="input:email", fail="closed")),
    "create_order": (RateLimit("30/minute", by="organization"),),
    "list_orders": (),
}
```

The file is optional and read like `config/mail.py`. `default` and `limits` are both optional. A name in
`limits` that no action has is refused at start-up (`config/rate_limits.py: no action named 'logn'`), and
so is a value that is not a tuple of `RateLimit`. A name may be an action that this app does not serve
(`register` in an app that serves `register_without_organizations`), so one file works across apps.

Features given in code (`Bast(features=[...])`) without a `config` package read no file; declare limits on the
actions instead.

### The built-in auth limits

With the feature on, these actions are limited unless you override them. All of them fail closed: when the
store is down, an attacker does not get unlimited guesses.

| Action | Limits |
|---|---|
| `login` | 20 a minute per address; 10 an hour per email, burst 5 |
| `refresh` | 30 a minute per address |
| `register`, `register_without_organizations` | 10 an hour per address |
| `request_password_reset` | 5 an hour per address; 3 an hour per email |
| `reset_password` | 10 an hour per address |
| `accept_invitation` | 20 a minute per address; 10 an hour per invitation token |
| `lookup_invitation` | 20 a minute per address, counted apart from `accept_invitation` |
| `sign_in` (the [cookie sign-in](sign-in.md)) | `login`'s limits, **and `login`'s counters** while Bast's `login` is served: a guess through the sign-in form and one through `POST /api/auth/login` count against the same budget. It follows `login` when you change it too: an override of `login` in `config/rate_limits.py` applies to `sign_in` (unless you give `sign_in` one of its own) |
| `change_password` | 10 an hour per caller |

An action of your own that takes a built-in's name (your `login`, after [turning Bast's off](auth.md#turning-built-in-actions-off))
gets that name's built-in limits too, unless it declares `rate_limits` or `config/rate_limits.py` has an entry for the
name. If a built-in limit counts by an input your action does not take, start-up stops with `Login takes the name of
Bast's built-in 'login', whose built-in limits count by input:email, which it does not take: declare rate_limits on
it, or set one for 'login' in config/rate_limits.py` (with your class's name and your action's name). `sign_in` shares
counters with Bast's `login` only, and only while Bast's `login` is served: if you replaced `login`, `sign_in` keeps
Bast's built-in limits and counts them on its own, so guesses through your `login` do not use up the sign-in form's
budget, nor the other way round. If you turned Bast's `login` off without serving your own, `sign_in` still follows an
override of `login` in `config/rate_limits.py` (as it does while Bast's is served), but counts it on its own. Which
applies is decided at start-up.

The per-token limit on `accept_invitation` counts every attempt, so after ten wrong passwords for one
invitation, the next attempt is refused for about 6 minutes (one slot refills every 6 minutes), and sustained
guessing is held to 10 an hour.

!!! warning "The per-email limits can lock an account out"
    The per-email limits on `login` and `request_password_reset` count **every** attempt, right or wrong,
    from any address. Someone who knows a user's email can keep sending bad passwords (or reset requests)
    for it, and that user is then refused sign-in and reset too, until the limit lets calls through again.
    This trades availability for protection against password guessing. Counting only failed attempts is
    the planned follow-up ([Not in Bast yet](../project/not-yet.md)).

    If availability matters more to you, count the email per address, so a stranger's attempts use up only
    their own allowance (this also lets a distributed attacker guess more per email):

    ```python title="config/rate_limits.py"
    from bast import RateLimit

    limits = {
        "login": (
            RateLimit("20/minute", by="ip", fail="closed"),
            RateLimit("10/hour", by=("input:email", "ip"), burst=5, fail="closed"),
        ),
    }
    ```

    Keep `fail="closed"`: the entry replaces the built-in one whole.

## Stores

| `RATE_LIMIT_STORE` | Counts | Use |
|---|---|---|
| `redis` (the default) | in Redis or Valkey, shared by every process and host | production |
| `memory` | in the process | tests, development, one worker |

The memory store counts **per process**, and is meant for development and tests. Run four workers and each has
its own allowance, so a limit of 10 a minute lets through up to 40. Its memory grows with the number of
counters in use, roughly one per client and limit seen within that limit's period, so it is bounded by the
traffic it allows. Use Redis in production.

The Redis store needs a single Redis 7 or Valkey 7 or 8 server, **not a cluster**: one script touches
several keys at once. It reads the time from the server, so workers with different clocks still agree. It
uses `REDIS_URL`, shared with the [`jobs` feature](jobs.md), under its own keys.

The key prefix is fixed (`bast:rl:`), not per app. Two apps that share one Redis database share their
counters for any action and limit they have in common. Give each app its own Redis database (`/1`, `/2` at
the end of `REDIS_URL`) or its own server.

### When the store is down

If the store cannot be reached, a limit **fails open** by default: the call goes through and Bast logs a
warning (at most once a minute) on the `bast.rate_limits` logger. Set `RATE_LIMIT_FAIL=closed` to refuse
instead, or set `fail` on one `RateLimit` to decide per limit. A call that fails closed is answered
`503` with `Retry-After: 1` and the message `Rate limiting is unavailable; try again in a moment`, the same
`busy` error the database uses. If a call has several limits and any of them fails closed, it is refused.

## What a refusal looks like

| Door | Answer |
|---|---|
| REST | `429`, error code `rate_limited`, a `Retry-After` header, and `{"retry_after": N}` in `details` |
| GraphQL | the field is `null` with an error of code `rate_limited` and `extensions.retryAfter`; the HTTP response is 200 with a `Retry-After` header |
| MCP | a tool error with code `rate_limited` and `{"retry_after": N}` in `details` |

`N` is whole seconds, at least 1: when to try again. When a call is over several limits, the answer carries
the longest wait. A refused call does not use up any of the other limits.

A GraphQL document with several root fields counts each field as its own call, so batching fields in one
document does not get round a limit.

## Handling a limit in the action

An API that returns expected problems inside its payload, next to the field they are about, can keep doing so for
a limit. Mark the limit `refuse="pass"`: a call over it still runs, and the action reads `ctx.rate_limited`, a
`bast.RateLimitResult` with `retry_after` (whole seconds, at least 1) and `limit` (the `RateLimit` that is over).
Within its limits, `ctx.rate_limited` is `None`.

```python
from pydantic import BaseModel

from bast import Action, Context, ErrorCodes, Problem, RateLimit, UserError, user_errors


class RequestCodePayload(BaseModel):
    sent: bool
    errors: list[UserError]


class RequestCode(Action):
    """Email a sign-in code, three an hour per email; past that, say so in the payload."""

    policy = "public"
    path = "/request-code"
    rate_limits = (RateLimit("3/hour", by="input:email", refuse="pass"),)

    async def handle(self, ctx: Context, email: str) -> RequestCodePayload:
        if ctx.rate_limited is not None:
            problem = Problem(
                ErrorCodes.RATE_LIMITED,
                "Too many codes requested; try again later",
                field="email",
                retry_after_seconds=ctx.rate_limited.retry_after,
            )
            return RequestCodePayload(sent=False, errors=user_errors([problem]))
        # ... send the code ...
        return RequestCodePayload(sent=True, errors=[])
```

The fourth call within the hour is answered by the action (`RATE_LIMIT_STORE=memory`):

=== "REST"

    ```sh
    curl -s localhost:8000/api/request-code -X POST -d '{"email": "ada@example.com"}'    # fourth call
    # {"sent":false,"errors":[{"code":"RATE_LIMITED","field":"email","message":"Too many codes requested; try again later","retry_after_seconds":1200}]}
    ```

=== "GraphQL"

    ```graphql
    mutation { requestCode(email: "ada@example.com") { sent errors { code field retryAfterSeconds } } }
    ```

    ```json
    {"data": {"requestCode": {"sent": false, "errors": [{"code": "RATE_LIMITED", "field": "email", "retryAfterSeconds": 1200}]}}}
    ```

REST, GraphQL, MCP and the WebSocket answer it as the action's own result: REST `200` with no `Retry-After` header,
a GraphQL field value with no error, an MCP tool result that is not an error, and a WebSocket `result`. What it
sends is whatever the action returns; `bast.UserError` ([Errors](../reference/errors.md)) is the shape Bast's own
payloads use.

- **Nothing is charged.** A call passed to the action does not use up its limits, as a refused call does not.
- **A `"raise"` limit still refuses.** When an action has both kinds and a `"raise"` limit is over, the call is
  refused as before, with the longest wait. The action runs only when every limit that is over is a `"pass"` one.
- **A store outage is not a limit.** With the store down, a `fail="closed"` limit is still refused with `503`,
  `"pass"` or not; a `fail="open"` one runs the action with `ctx.rate_limited` `None`.
- **Logged and audited as a refusal.** The same warning line, and the same audit entry once per key per period
  ([below](#logging-and-audit)).
- **Only for the call the door ran.** An action that `handle` runs with `bast.run_action`, jobs and other internal
  calls see `None`; the action keeps its own value after such a call returns.
- **Only on your own actions.** Bast's built-in actions (`login`, `request_password_reset`, ...) do not read
  `ctx.rate_limited`, so a `"pass"` limit on one would let every call through: start-up refuses it, whether it comes
  from a `limits` entry or an `override=True` of the action, with `config/rate_limits.py: 'login' is Bast's built-in,
  which cannot handle a limit itself; use refuse='raise' (the default) on its limits`. So does a `"pass"` limit in
  `default`, which would reach every action, most of which never read it
  (`config/rate_limits.py: a 'pass' limit cannot be the default; put refuse='pass' on the action's own rate_limits,
  or in its entry in limits`).
- **Not on a cached action.** Its answer to a call over the limit would be cached for other callers, and a cache hit
  never runs `handle`, so start-up refuses a `"pass"` limit on an action with `cached`
  (`'request_code' is cached, so it cannot handle a limit itself ...`); keep `"raise"` there.
- **One counter, the stricter answer.** Two limits that count the same thing at the same rate share one counter; if
  either is `"raise"`, being over it refuses the call.

## Logging and audit

Each refusal is logged at WARNING on `bast.rate_limits`:

```text
Rate limited ping via rest: 2/minute by caller from 203.0.113.9; retry after 30s
```

It names the action, the door, the limit, what the limit counts by and the client address, never the
counted value (no email, no token).

An action that changes data (`mutates`) or sets `audit_reads` also gets an [audit](audit.md) entry for a
refusal, with outcome `denied` and error `RateLimited`. It is written **once per key per period** (once per action
per period on a [scope's](#one-budget-for-several-actions) shared counter), so a client hammering a limit leaves one
entry, not thousands. A read-only action without `audit_reads` is only logged. A call over a `refuse="pass"` limit gets the same entry, with inputs `{"rate_limit": "passed"}` to say the
action ran and answered it; a refused call's inputs are empty.

## Client addresses and trusted proxies

`by="ip"`, and `caller` for an anonymous caller, count the client address. Behind a reverse proxy the socket
peer is the proxy, so tell Bast which proxies to believe:

```sh
export TRUSTED_PROXIES=10.0.0.0/8,203.0.113.7
```

From a peer listed there Bast reads `X-Forwarded-For` (or `Forwarded`, with `TRUSTED_PROXY_HEADER=forwarded`)
and takes the nearest address that is not itself a trusted proxy. From any other peer it ignores the header, so a
client cannot choose its own address by sending one. Entries with a port (`1.2.3.4:5678`, `[2001:db8::1]:443`) are
understood; `TRUSTED_PROXIES` itself takes bare addresses or CIDR ranges, and a port there is refused. This is the
same address actions read as `ctx.client_address` and the audit log records: the limiter counts that one value. With
`TRUSTED_PROXIES` empty, every request is counted against the proxy's address, and one client can use up
the limit for all. See [Reverse proxy and HTTPS](../deployment/reverse-proxy.md).

An IPv6 client is counted per `/64`, the block one subscriber usually holds, so it cannot get a fresh
allowance by changing the low bits of its address. A holder of a larger block gets one allowance per `/64` in
it: a `/48` holds 65,536 of them. Per-address limits are not a defence against large IPv6 allocations or
botnets; keep a limit at the proxy or the network edge as well.

The address comes from the connection. When there is none, as with a server listening on a unix socket
behind nginx, every client is counted as one, and `TRUSTED_PROXIES` cannot help, because there is no peer
to trust. A per-address limit then applies to the whole site at once. Connect the proxy to the app over
TCP (`uvicorn --host 127.0.0.1`) and list it in `TRUSTED_PROXIES`.

## What is not limited

- **Failed credentials.** A bad bearer token or API key is refused with `401` before the limiter runs, and it
  is not counted. The limiter protects the actions, not the credential check. A per-address flood guard on
  the middleware API is planned ([Not in Bast yet](../project/not-yet.md)); until then, limit at the proxy.
- **Jobs and internal calls.** [Jobs](jobs.md), `bast.run_action` and other calls from code are never
  limited: no door sits in front of them, and the limiter only runs for calls from REST, GraphQL, MCP and WebSocket.
- **Storage links and `/health`.** They are not actions, so they have no limits.
- **Anything with no limit declared.** An action with no `rate_limits`, no `limits` entry, no built-in limit
  and no `default` is not limited.

Keep a limit at the proxy as well. It stops floods before Bast reads the request.

## How it fits with middleware

The limiter is [feature action middleware](middleware.md). It runs outside all of the app's own
`action_middleware`, so your middleware never sees a call the limiter refused: do not count or log refused
calls there, because the limiter already logs and audits them. It refuses before the action runs, so a
refused call never changes data. A call over a `refuse="pass"` limit does reach your middleware, as any call does.

Among features, the order is the install order (`database`, `auth`, `organizations`, `audit`, `jobs`, `mail`,
`storage`, `notifications`, `mcp`, `oauth`, `realtime`, `views`, `rate_limits`, `cache`, `reports`), and the first installed is the outermost.
`cache`, `reports` and `search` add no middleware, so `rate_limits` is the innermost feature middleware. A feature installed after it would run inside the limiter, not around it.

## Related

- [Auth](auth.md): the actions the built-in limits protect
- [Middleware](middleware.md)
- [Reverse proxy and HTTPS](../deployment/reverse-proxy.md)
- [Settings reference](../reference/settings.md)
