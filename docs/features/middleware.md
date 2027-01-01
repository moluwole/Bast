# Middleware

Middleware is your code running **around every request**, or **around every action** a door runs. Bast
has two layers of it:

- **Request middleware** is standard ASGI middleware. It sees every HTTP request before routing: REST,
  GraphQL, MCP, WebSocket connections, storage links, `/health` and the 404s. It knows nothing about the caller or the action.
  Use it for request ids, HTTP timing, compression, body-size limits, trusted hosts, security headers
  and CORS.
- **Action middleware** is an `async def` function. It runs around each action a door runs (each REST
  request, each GraphQL root field, each MCP tool call, each WebSocket `call`), after the caller is resolved and before the
  pipeline. It sees who is calling and which action. Use it for per-caller limits, per-action timing or
  spans, and logging who called what.

Middleware is part of the kernel, not a feature: there is nothing to turn on. You list it, Bast checks
the list when the app is built, and `panther run app:app` serves the app with it.

| You want | Use |
|---|---|
| A header on every response, compression, a body-size limit, an outer timing span | Request middleware |
| To answer a request before routing (a CORS preflight, a refused host) | Request middleware |
| To see the actor, the organization or the action's name | Action middleware |
| To refuse a call with Bast's own error response | Action middleware |
| To decide **who may** run an action | Neither: a [policy](../policies.md) |
| To change an action's input or its result | Neither: the [action](../actions.md) itself |

Permissions, tenancy and validation stay in the pipeline, where the [audit](audit.md) and the
[policies](../policies.md) see them. Middleware is for what happens around that.

## A basic example

```python title="middleware.py"
import logging
import time
import uuid

from bast import ActionCall

logger = logging.getLogger("shop")


class RequestId:
    """A request middleware: adds an `x-request-id` header to every HTTP response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":  # the lifespan and anything else go straight through
            await self.app(scope, receive, send)
            return
        request_id = uuid.uuid4().hex.encode()

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message["headers"], (b"x-request-id", request_id)]}
            await send(message)

        await self.app(scope, receive, send_with_id)


async def log_calls(call: ActionCall, call_next):
    """An action middleware: logs each action a door runs, who ran it and how long it took."""
    started = time.perf_counter()
    try:
        return await call_next()
    finally:
        logger.info(
            "%s via %s by %s %s took %.3fs",
            call.action, call.via, call.actor.type, call.actor.id, time.perf_counter() - started,
        )
```

```python title="app.py"
import logging

from starlette.middleware.gzip import GZipMiddleware

from bast import Bast, Middleware
from middleware import RequestId, log_calls

logging.basicConfig(level=logging.INFO)  # show INFO records; see "Logging and health checks"

app = Bast(
    modules=["actions"],
    middleware=[
        RequestId,                                      # a class: called as RequestId(app)
        Middleware(GZipMiddleware, minimum_size=1000),  # a class with options
    ],
    action_middleware=[log_calls],
)
```

Every response now carries an `x-request-id` header, large responses are compressed, and each action a
door runs is logged:

```text
INFO:shop:greet via rest by anonymous None took 0.000s
```

!!! note "With `observability` on"
    The `observability` feature puts its own `X-Request-ID` on every response and replaces any header of
    that name your middleware adds, so `RequestId` above has no visible effect. Drop it, or name your
    header something else, when you turn the feature on. See [The request
    id](../deployment/observability.md#the-request-id).

Without a logging configuration Python drops `INFO` records, so `logging.basicConfig` above is what makes
the line appear. For a real deployment, configure logging as [Logging and health
checks](../deployment/observability.md#configure-logging) shows.

Start it as any other app: `panther run`. There is no wrapper object and no second entry point.

## Registering

Give the two lists to `Bast(...)`, as above, or put them in `config/app.py` beside `features`:

```python title="config/app.py"
from middleware import RequestId, log_calls

features = ["database", "auth"]
middleware = [RequestId]
action_middleware = [log_calls]
```

They are read exactly as `features` is:

- A list given to `Bast(...)` wins, and `config/app.py` is not read for it. `[]` means "none".
- The two lists are independent: passing `middleware=` in code still reads `action_middleware` from
  `config/app.py`, and the other way round.
- With `features` given in code and no `config_package`, nothing is read from `config/app.py`. Pass
  `config_package="config"` to read it anyway (see [Configuration
  packages](../architecture/extension-points.md#configuration-packages)).
- Each name in `config/app.py` must be a list or a tuple.

Both lists are checked when the app is built, and every request middleware is built then too, so a
mistake or a failing constructor stops `Bast(...)` with a `ConfigurationError` naming the entry. It never
waits for the first request. Nothing can be added after the app is built.

An app with no middleware is served exactly as it was before the middleware API existed: no extra layer,
no per-request cost.

## Request middleware

An entry is an ASGI middleware class, anything Bast can call as `cls(app, **options)` to get an ASGI
app that wraps the rest. Starlette's own middleware classes work, and so does any pure ASGI class such as
`RequestId` above. To pass options, or to limit it to some doors, wrap the class in `Middleware`:

```python
from bast import Middleware

Middleware(GZipMiddleware, minimum_size=1000)              # GZipMiddleware(app, minimum_size=1000)
Middleware(BodyLimit, doors=("rest",), max_bytes=1_000_000)  # only for REST paths
```

`doors` is Bast's own keyword: it is never passed to the class. Every other keyword is. A `Middleware`
shows its options by name only, as in `Middleware(Session, secret_key=...)`, so an error message naming
it never prints an option's value.

### Order

The first listed is the **outermost**: a request enters the first middleware first, and its response
leaves through it last. Bast places the two sources of request middleware like this:

```mermaid
flowchart LR
    server[Server] --> cors["Built-in CORS<br/>(when CORS_ALLOWED_ORIGINS is set)"]
    cors --> feature["Features' middleware<br/>(Hooks.middleware)"]
    feature --> guard["Built-in cross-site guard<br/>(unless CSRF_PROTECTION=false)"]
    guard --> errors["Bast's JSON 500 handling"]
    errors --> app["Your middleware<br/>(middleware=...)"]
    app --> routing[Routing] --> door["REST / GraphQL / MCP / WebSocket /<br/>storage / health"]
```

- **Built-in CORS**, when `CORS_ALLOWED_ORIGINS` is set, is the first feature middleware, outside every
  other: it answers preflight requests before any other middleware sees them (see [Where it
  runs](../how-to/cors.md#where-it-runs)).
- **The built-in cross-site guard**, unless `CSRF_PROTECTION=false`, is the last, innermost, feature
  middleware: after every feature module's own and outside yours. It covers only `/api`, `/api/…`,
  `/graphql` and `/storage/…` (with `storage`), and refuses a state-changing request a browser marks as
  sent from another origin before any action runs. So the features' middleware (observability's request id, span and duration) sees a
  refusal, and yours never does (see [Refuse cross-site requests](../how-to/csrf.md#where-it-runs)).
- **Your middleware** sits inside Bast's server-error handling and outside routing. An exception
  escaping it is logged and answered as Bast's usual JSON 500
  (`{"error": {"code": "internal_error", ...}}`), like any other unexpected error.
- **Feature middleware** (added by a feature module, see [Middleware from a
  feature](#middleware-from-a-feature)) wraps the whole app, outside that error handling and outside all
  of yours. So it sees every response, the JSON 500s included. An exception raised inside feature
  middleware itself is not turned into Bast's JSON 500: the server answers it.
- The doors answer their own errors (a `404`, a `422`, a 500 from an action) inside routing, so every
  middleware sees those responses.

### Limiting a middleware to some doors

`doors=` takes a list or tuple of door names. The middleware then runs only for requests whose path
belongs to one of them; every other request goes past it.

| Door | Paths |
|---|---|
| `"rest"` | `/api` and everything under `/api/` |
| `"graphql"` | `/graphql` |
| `"mcp"` | `/mcp` (with the `mcp` feature on) |
| `"realtime"` | `/realtime`, the WebSocket door (with the `realtime` feature on) |
| `"storage"` | everything under `/storage/` (with the `storage` feature on) |
| `"health"` | `/health` |

The paths are matched as the router matches them, so an app served under a `root_path` (behind a proxy
that strips a prefix) is matched correctly.

- A middleware **with** `doors` sees only HTTP and WebSocket requests for those paths. It **never sees
  the lifespan** (start-up and shutdown).
- A middleware **without** `doors` sees every scope, the lifespan included, as ASGI middleware always
  does. Pass anything that is not `"http"` straight through, as `RequestId` does.
- An unknown door name, a door this app does not serve (`"mcp"` without the `mcp` feature, `"realtime"` without `realtime`), an empty
  `doors`, or a plain string such as `doors="rest"` is a `ConfigurationError` at build.
- The [OAuth](mcp-oauth.md) endpoints, `/oauth/*` and `/.well-known/*`, belong to no door, so no `doors=`
  middleware sees them. To cover them (to rate limit sign-ins, say), use a middleware without `doors`, or
  your proxy.
- The `"storage"` door covers the signed-link routes of **local** disks. An app whose disks are all S3
  serves no such routes, so a `doors=("storage",)` middleware is accepted there but never runs: S3 links
  go to the bucket, not to Bast.

## Action middleware

!!! warning "Action middleware cannot filter or refuse a write's result"
    It sees a call before the action runs, not the result after. It cannot filter or replace what an
    action returns, and a refusal raised **after** `call_next()` on an action that writes is only logged:
    the write has committed, so its result is answered. On a read (`mutates = False`) a late refusal is
    answered, since nothing was committed. Checks on what an action may return belong in its
    [policy](../policies.md) and the action itself.

An action middleware is an `async def` function (or an object whose `__call__` is one) taking two
positional arguments, the call and `call_next`:

```python
from bast import ActionCall


async def log_calls(call: ActionCall, call_next):
    ...
    return await call_next()
```

`call_next()` runs the rest of the chain and then the action, through the whole
[pipeline](../architecture/action-pipeline.md): validation, the policy, `handle`, the commit, the audit.
Its type, for annotations, is `bast.CallNext`; the type of a whole action middleware is
`bast.ActionMiddleware`.

**Order:** the first listed is the outermost. Feature action middleware (`Hooks.action_middleware`, in
the order the features are installed) sits outside all of yours.

**One set per process:** action middleware is installed process-wide, like Bast's other hooks. Building a
`Bast(...)` installs its list, so when one process builds several apps, the last one built wins, for all of
them. Build one app per process (as `panther run` does).

### What a call carries

`ActionCall` is a frozen dataclass, imported from `bast`:

| Field | What it is |
|---|---|
| `action` | The action's name, such as `"create_order"` |
| `via` | The door: `"rest"`, `"graphql"`, `"tool"` (MCP) or `"websocket"` |
| `actor` | The resolved caller, an `Actor` (`type`, `id`, `roles`) |
| `organization_id` | The organization the call acts in, or `None` |
| `headers` | The request's headers, read-only, with lower-case names. Left out of `repr(call)` |
| `client` | The peer, as the ASGI server reported it, or `None`. Behind a reverse proxy this is the proxy. See [Security considerations](#security-considerations) |
| `client_address` | The client's address after `TRUSTED_PROXIES`: `client`, or, when that is a trusted proxy, the address it forwarded. `None` when the server reported no peer. The same value as `ctx.client_address` and the one rate limits count |
| `input` | The raw input as the door read it, read-only. Nested values are not frozen: do not change them. Left out of `repr(call)` |

### Where it runs, and where it does not

It runs for the **REST**, **GraphQL**, **MCP** and **WebSocket** doors only:

- one call per REST request;
- one call per **root field** in a GraphQL request, so a query with three root fields passes through
  your middleware three times;
- one call per MCP tool call;
- one call per `call` message on a WebSocket connection. A connection is one HTTP request that stays open, so request
  middleware sees it once, when it connects (the WebSocket scope), and action middleware sees every call
  made on it, with `via == "websocket"`.

It runs **after** the caller is resolved (so a request with a bad token is refused before any action
middleware runs) and **before** the pipeline.

It does **not** run for [jobs](jobs.md) a worker runs, for actions your code runs with `run_action`, for
storage links or for `/health`. With [OAuth](mcp-oauth.md) on, it wraps the consent and connection actions
(they are REST and GraphQL actions) but not `/oauth/authorize` or `/oauth/token`, whose actions run
internally. Use request middleware for those requests.

### The rules

- **Await `call_next()` exactly once, and return what it returned.** Its value is the door's own
  (rendered JSON for REST and MCP, the Python result for GraphQL). Treat it as **opaque**: you cannot
  change an action's result from middleware, and you cannot change its input either.
- **Errors from the action pass through `call_next()` unchanged.** Observe them with `try`/`finally`,
  or catch them with `except` and **re-raise**.
- **To refuse a call, raise a `BastError` before calling `call_next()`**, such as `PolicyDenied`. The door
  answers it exactly as it answers the same error from the pipeline (a `403` with
  `{"error": {"code": "forbidden", ...}}` over REST). A refusal from action middleware is **not
  audited**: nothing was attempted, as with invalid input.
- **A refusal raised after `call_next()` is too late for a write.** An action that writes has already
  committed and been audited as succeeded, so the error is only logged, and the action's real result is
  answered. On a read (an action declared `mutates = False`) nothing was committed, so a `BastError`
  raised after `call_next()` is answered as the refusal. Refuse before `call_next()` either way.

```python
import os

from bast import ActionCall, PolicyDenied


async def read_only_switch(call: ActionCall, call_next):
    """Refuses every call except reads while READ_ONLY is set (during a data migration, say)."""
    if os.environ.get("READ_ONLY") and not call.action.startswith(("get_", "list_")):
        raise PolicyDenied("The shop is read-only for a few minutes")
    return await call_next()
```

A policy gets the actor and the record only, never the request, so a check on the caller's address belongs
here. `call.client_address` is the address after `TRUSTED_PROXIES` (`None` with no network caller; a peer that
is not an IP, such as a test client's, is not one either):

```python
import ipaddress

from bast import ActionCall, PolicyDenied

OFFICE = ipaddress.ip_network("203.0.113.0/24")


def from_the_office(address: str | None) -> bool:
    try:
        return address is not None and ipaddress.ip_address(address) in OFFICE
    except ValueError:  # not an IP address
        return False


async def admin_from_the_office(call: ActionCall, call_next):
    """Refuses the admin actions to a caller outside the office network."""
    if call.action.startswith("admin_") and not from_the_office(call.client_address):
        raise PolicyDenied("Admin actions are only available from the office")
    return await call_next()
```

As with every refusal from action middleware, this one is not audited.

### When the rules are broken

Bast enforces the rules so that a committed write is never answered as a failure. The error log line
names the middleware, the action and the actor's type and id.

| What the middleware did | What happens |
|---|---|
| Raised before `call_next()` | The door answers the error. A `BastError` is a refusal; any other exception is a 500 |
| Returned without calling `call_next()` | Nothing ran. A `ConfigurationError` is logged and the caller gets a 500 |
| Caught the action's error and returned anything | The action already failed, rolled back and was audited. A `ConfigurationError` is logged and the caller gets a 500 |
| Called `call_next()` a second time | The second call raises a `ConfigurationError` at once, before the action runs again. Raised after the first call succeeded, it is treated as the next row says |
| Raised a `BastError` after a successful `call_next()` (a late refusal, the second-call error) | On a write: logged as an error, and the action's real result is answered. On a read (`mutates = False`): the door answers the error (a `ConfigurationError` is a 500) |
| Raised any other exception after a successful `call_next()` (a failing log call in `finally`) | Logged as an error; the action's real result is answered |
| Returned a different value after a successful `call_next()` | Logged as an error; the action's real result is answered |

A task cancellation is never caught: it always propagates.

### The database connection

In REST and MCP the request's database session is already open when the caller is resolved, so action
middleware runs **while the request holds a database connection**. Keep it quick: an in-memory or Redis
counter, a log line, a span. It runs outside the action's context, and it **must not open
`bast.context(...)`**: that would take a second connection from the pool while the request holds one,
and under load the pool runs dry. For work that must write after a call (a "last active" stamp, say), use an
[after-action hook](../actions.md#after-action-hooks): it runs after the action, in a context of its own,
once the request's connection is free.

A slow middleware holds that connection for as long as it waits. Put a time limit on any call it makes
outside the process (a Redis counter, a remote check), so that a slow service cannot hold connections
until the pool runs dry:

```python
import asyncio

from bast import ActionCall, PolicyDenied
from limits import counter  # your own Redis-backed counter


async def limit_calls(call: ActionCall, call_next):
    try:
        async with asyncio.timeout(0.05):  # 50 ms, then stop waiting for the counter
            allowed = await counter.allow(call.actor.id)
    except TimeoutError:
        allowed = True  # fail open on a slow counter; set it False to fail closed
    if not allowed:
        raise PolicyDenied("Too many requests")
    return await call_next()
```

## Middleware from a feature

A feature module adds its own middleware in its `install`, through two fields of `bast.hooks.Hooks`:

- `Hooks.middleware`: request middleware (`Middleware` entries). It wraps the whole app, outside Bast's
  JSON 500 handling and outside the app's own middleware, in the order the features are installed.
  Built-in CORS, when on, goes before all of them, so it is the outermost. The built-in cross-site guard,
  when on, goes after all of them, so it is the innermost.
- `Hooks.action_middleware`: action middleware, outside the app's own.

Both are checked by the same rules as yours, when the app is built. `bast.hooks` is
[internal](../architecture/extension-points.md#internal-may-change): it is how Bast's own features attach,
and it may change. In your app, use `middleware=` and `action_middleware=`.

## What builds on this

The [`observability` feature](../deployment/observability.md) is built on this API. It adds a request
middleware that gives each HTTP request an id, a span and a duration, and an action middleware, the
outermost of the features', that gives each action a span and a duration. Its request middleware is the
outermost of the features' after built-in CORS, so a preflight CORS answers gets none of them. Your own
middleware runs inside both.

[Rate limiting](rate-limiting.md) is built on this API too, as feature action middleware: the innermost of
the features', so the observability span and duration cover a refused call.

CORS is built in, on this API: set `CORS_ALLOWED_ORIGINS` and Bast adds its CORS layer as the first
feature request middleware, the outermost of all, which answers preflight requests before any other
middleware sees them and adds the CORS headers to every response (see [Call Bast from a
browser](../how-to/cors.md#where-it-runs)). Do not also add a CORS middleware,
such as Starlette's `CORSMiddleware`: two CORS layers would each add `Access-Control-Allow-Origin`, and
browsers refuse a response that has two.

The cross-site guard is built in on this API too: Bast adds it as the last feature request middleware
unless `CSRF_PROTECTION=false` (see [Refuse cross-site requests (CSRF)](../how-to/csrf.md)).


## Security considerations

- Middleware runs before the pipeline, so nothing it does is audited and no policy sees it. Do not move
  permission checks into it: a refusal there leaves no audit entry.
- `call.client` is the peer: the address the ASGI server put in the request. Behind a proxy it is the
  proxy's address. Use `call.client_address` for the client: Bast works it out from `TRUSTED_PROXIES` and
  `TRUSTED_PROXY_HEADER` ([Reverse proxy and HTTPS](../deployment/reverse-proxy.md)), so a header from any
  peer you did not list changes nothing. Do not read `X-Forwarded-For` or `Forwarded` from `call.headers`
  yourself: the left-most entries are the client's own, and a client can write them. In request middleware,
  `bast.middleware.client_address(request)` gives the same value.
- `call.client_address` is personal data. Do not log it where you would not log an IP address.
- A `doors=` middleware matches the path as the request reaches it. A middleware listed **after** it
  (inside it) that rewrites `scope["path"]` can route around it: rewrite `/old/orders` to `/api/orders`
  and an outer `doors=("rest",)` check saw `/old/orders`, skipped, and the request still reaches the REST
  door. List any path-rewriting middleware first, outside every scoped check you rely on.
- `call.headers` includes `authorization`. Do not log the headers whole.
- `call.input` is the raw input, before validation and before [redaction](audit.md). Do not log it
  whole either: it may hold passwords and tokens.
- `repr(call)` (and so `logger.info("%r", call)`) leaves out `headers` and `input`, but logging
  `call.headers` or `call.input` directly still writes them out in full.
- A request middleware sees every request body and response before Bast does. Use classes you trust.

## Limitations

- Every request middleware sits inside the body cap: a body it reads is capped at `REQUEST_MAX_BYTES`
  (1 MiB), and a body over it is answered `413 too_large`. The cap is raised for an upload route only
  when the route runs, so a middleware that reads every body caps uploads at `REQUEST_MAX_BYTES` too.
- Action middleware cannot change an action's input or replace its result.
- Action middleware cannot use the database (see [The database connection](#the-database-connection)). An
  [after-action hook](../actions.md#after-action-hooks) can.
- It does not run for jobs, scheduled jobs or `run_action` calls from your own code.
- Middleware cannot be added after the app is built.
- There is no `async def (request, call_next)` form at the request layer. Write a pure ASGI class (as
  `RequestId` above), or use action middleware for the convenient case.
- Feature middleware outside the error handling means an exception inside feature middleware is answered
  by the server, not as Bast's JSON 500.

## Common errors

| Message | Cause | Fix |
|---|---|---|
| `middleware entry ... is neither an ASGI middleware class nor a bast.Middleware` | an instance or a function in `middleware=` | list the class, or `Middleware(cls, ...)` |
| `middleware entry Middleware(...): unknown door 'api' (doors are rest, graphql, mcp, storage, health, realtime)` | a misspelled door | use a name from the list |
| `middleware entry Middleware(...): door 'mcp' is not served by this app (its feature is off)` | the door's feature is not in `features` | turn the feature on, or drop the door |
| `Middleware ...: doors must be a list of door names, not the string 'rest'` | `doors="rest"` | `doors=("rest",)` |
| `action middleware ... is not an async function (or an object with an async __call__)` | a plain `def`, or a class | make it `async def` |
| `action middleware NAME must accept two positional arguments: (call, call_next)` | the wrong signature | take `(call, call_next)` |
| `config/app.py: middleware must be a list, got ...` | a single class, not a list | wrap it in a list |
| A 500 and `action middleware NAME returned without calling call_next()` in the log | a code path that returns early | raise a `BastError` to refuse, or call `call_next()` |
| A 500 and `action middleware NAME swallowed the action's error` in the log | `except` without re-raising | re-raise the error |
| `action middleware NAME raised after action ACTION succeeded (actor TYPE ID); the action's result was used` in the log | an error after `call_next()` on a write, such as a late refusal, or a failing log call on any action | refuse before `call_next()`; make the code after it unable to fail |
| `middleware must be a list of middleware classes, got ...` or `action_middleware must be a list of async functions, got ...` | a single entry given bare: `middleware=RequestId` | wrap it in a list: `middleware=[RequestId]` |
| `middleware entry Middleware(...) failed to build: ...` | the middleware's constructor raised (a wrong option name, say) | fix the options; the original error is chained |

## Related

- Reference: [the kernel](../reference/bast.md) (`Middleware`, `ActionCall`, `Bast`).
- Concepts: [the action pipeline](../architecture/action-pipeline.md), [request
  lifecycle](../architecture/request-lifecycle.md), [extension
  points](../architecture/extension-points.md), [policies](../policies.md).
- Deployment: [reverse proxy and HTTPS](../deployment/reverse-proxy.md), [logging and health
  checks](../deployment/observability.md).
