# Extension points

Bast hides SQLAlchemy, Strawberry and Starlette behind its own API, so the list of supported extension
points is short. This page lists them, says which parts of Bast are internal, and says plainly what you
cannot extend and what to do instead.

"Supported" means public API that the tests cover and that Bast intends to keep stable. Everything under
[Internal, may change](#internal-may-change) can be read, but do not build on it.

## Supported extension points

### Your own actions, policies, scopes and events

This is the main way to extend Bast. An `Action` subclass registers itself when its class statement
runs. `@policy("name")` registers a policy, `@scope(Model)` a scope and `@on("event")` an event handler.
Everything registers at import time, so the module has to be named in `modules=[...]` of `Bast(...)`.
See [building the app](build.md#3-importing-packages).

Each one plugs into the [pipeline](action-pipeline.md) and gets REST and GraphQL for free.

### Custom mail transports

A transport is an object with `async send(message, *, sender) -> Sent` and `async close()`. It raises
`RetryableMailError` when trying again may help and `PermanentMailError` when not. A transport is built
by a factory from its configuration mapping. Names resolve in this order:

1. Transports registered with `register_transport(name, factory)`.
2. The built-ins: `console`, `memory`, `smtp`, `mailgun`, `resend`, `ses`.
3. Python entry points in the group `bast.mail.transports`, so a separate package can add a transport
   with no change to your app.

Register before the app is built (at import time of a module in `modules`), because the mailers are built
and checked when the app is built. The signature and error classes are in the [mail
reference](../reference/mail.md). The how-to is [Write a mail transport](../how-to/mail-transport.md).

### Custom disks

A disk implements the `Disk` protocol in
[`storage/base.py`](https://github.com/moluwole/Bast/blob/main/src/bast/storage/base.py). The class
`bast.storage.testing.DiskContract` is the test suite that any disk can run to prove it behaves like
Bast's own.

**There is no registration hook for disks.** `config/storage.py` accepts two drivers, `local` and `s3`,
and nothing else. A disk of your own works as an object your code creates and calls. It does not
appear under `disk()` and does not get the per-organization `org-<id>/` prefix, because that prefix is
applied by Bast's own disk view. If you write one for an app with `organizations`, apply the prefix
yourself.

### Configuration packages

`Bast(config_package="myshop.config")` reads `app.py` (and the `jobs`, `mail` and `storage` features
read `schedule.py`, `mail.py` and `storage.py`) from that package instead of the default `config/`. It is
how a library or a monorepo ships its own configuration. Features passed in code with no
`config_package` read none of those files. See [build step 2](build.md#2-features).

### App factories

`panther` takes the app as `module:attr` (or the `APP_MODULE` environment variable, default `app:app`).
`attr` is a `Bast` instance or a zero-argument function that returns one. A factory runs once per
command and `panther run` tells Granian to treat it as a factory. Use one to build the app from a
chosen set of settings, such as in tests:

```python
# app.py
from bast import Bast
from bast.settings import Settings


def create_app() -> Bast:
    return Bast(modules=["models", "actions", "policies"], settings=Settings(app_name="Shop"))
```

Start it with `panther --app app:create_app run`. Remember that Bast keeps one app per process: calling the
factory twice in a process replaces the first app's hooks and database
([build](build.md#consequences)).

### Database dialect helpers

`bast.database.dialect` has four helpers for your own queries, marked public in the module's
docstring: `dialect_name`, `nulls_last`, `like_contains` and `for_update`. They exist so a query you
write by hand works on every supported database. They are not in the API reference, and the rest of that
module is internal. Databases other than SQLite, PostgreSQL, MySQL, MariaDB and SQL Server (Oracle,
CockroachDB, other SQLAlchemy async dialects) are **best-effort**: Bast builds the engine from your URL,
but its own tests do not cover them.

### Settings

Your own configuration goes in your own code or `config/` files. `Settings` takes no custom fields: it
ignores variables it does not know (`extra="ignore"`). Read your own variables from the environment
yourself.

## What you cannot extend

| You want | Status |
|---|---|
| A middleware API (logging, rate limiting, compression, request ids) | Bast has none. Wrap the ASGI app (below) |
| A hook before or after the pipeline on every request | None. Put it in a policy, or wrap the ASGI app |
| Your own door (WebSocket, gRPC, subscriptions) | Bast serves HTTP only. Other ASGI scopes are ignored |
| Your own caller step (cookie sessions, OAuth) | It exists internally (`CallerStep`) but is not supported |
| Your own queue driver | Drivers are `redis` and `memory` only |
| Your own storage driver | Drivers are `local` and `s3` only |
| Extra routes outside the pipeline | Internal only (`Hooks.routes`). Mount them by wrapping the app |
| Pluggable serialization, a replaceable ORM or a different web framework | No |

The common cause of the gaps is a principle, not an omission: the pipeline is one fixed sequence so its
guarantees can be stated. See [design decisions](design-decisions.md#why-no-middleware-api-yet).

### Wrapping the ASGI app

A `Bast` object is an ASGI application. Any ASGI middleware can wrap it. This works under Granian (checked, see below). Bast has no test of its own for it, and does not promise it
as an API, but the ASGI interface is the stable boundary. Use it to add request ids, timing headers,
compression or a body-size limit. CORS is built in: set `CORS_ALLOWED_ORIGINS` instead
([how](../how-to/cors.md)).

```python
# wrapped.py
from starlette.middleware.cors import CORSMiddleware

from app import app


class TimingHeader:
    """A pure ASGI middleware: adds a header to every HTTP response."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":  # lifespan and anything else go through untouched
            return await self.inner(scope, receive, send)

        async def send_with_header(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], (b"x-wrapped", b"yes")]
            await send(message)

        await self.inner(scope, receive, send_with_header)


wrapped = CORSMiddleware(
    TimingHeader(app),
    allow_origins=["https://app.example.com"],
    allow_methods=["*"],
    allow_headers=["*"],
)
```

The `CORSMiddleware` here only shows how wrapping works. Bast does CORS itself, so leave
`CORS_ALLOWED_ORIGINS` empty if you wrap the app like this: two layers would each add
`Access-Control-Allow-Origin`, and browsers refuse a response that has two. See [CORS](../how-to/cors.md).

Serve it with Granian directly:

```sh
granian --interface asgi wrapped:wrapped
```

Checked: a `POST /api/greet` with an `Origin` header got the `x-wrapped` header and
`access-control-allow-origin`, and a CORS preflight `OPTIONS` was answered by the middleware. The lifespan
scope passes through the wrapper, so the app's start-up checks and shutdown callbacks still run.

!!! warning "`panther run` cannot start a wrapped app"
    `panther run` accepts a `Bast` instance or a zero-argument factory. A middleware instance is neither:
    it is callable, so `panther` treats it as a factory, calls it with no arguments and stops with
    `The app factory 'wrapped:wrapped' failed: TypeError: ... missing 3 required positional arguments`.
    Serve the wrapped app with `granian` as above. Keep `app:app` for every other `panther` command
    (migrations, `worker`, `scheduler`): they need the `Bast` object, and they do not serve HTTP.

Two things a wrapper cannot do. It sits **outside** the pipeline, so it cannot see the actor, the
organization or the action, and it cannot change what a policy decides. And the wrapper is not part of
Bast's start-up checks: a mistake in it fails when it runs.

## Internal, may change

These are real, used by Bast itself, and visible in the source. They are **internal**: they have no
stability promise, and a minor release may change or remove them.

- **`bast.hooks`** (`Hooks`, `SessionProvider`, `RecordLoader`, `CallerStep`, `AuditSink`, the actor
  resolver, `install`, `get_hooks`). This is how each feature attaches to the kernel (see the
  [architecture overview](index.md#the-shape-of-bast)). The hooks are process-wide.
- **`CallerStep`.** The protocol of a caller step, such as the `auth` and `organizations` ones. Writing
  your own would give you a custom credential scheme, but you would have to install it into the hooks
  yourself, after the features, and match the order and error rules the doors assume.
- **`bast.events.register_builtin` and `bast.policies.register_builtin`.** How Bast's own features
  register handlers and policies that must survive test snapshots.
- **`FollowUp` and `after_rollback`.** Work that must run after an action rolled back (used for
  refresh-token reuse detection). See the [pipeline](action-pipeline.md#follow-ups).
- **Anything with a leading underscore,** such as `_context`, `_redaction`, `_lazy`, `_naming`,
  `_dialects`. Some of their names appear in the API reference because the public API is defined on
  them (`bast._context.Actor`, for example). Import them from `bast`, not from the underscored module.
- **`bast.pipeline.load_records` and `record_audit`.** They are marked framework-internal in their
  docstrings. `run_action` is public.
- **The Lua scripts and key layout of the Redis queue.** The keys are documented on the [jobs
  page](jobs.md#3-the-redis-driver) so you can reason about the queue, not so you can write to it.

If you depend on one of these, pin your Bast version and read the release notes before each upgrade.

## Related

- [Building the app](build.md): when each point is read.
- [Design decisions](design-decisions.md): why the list is short.
- [Mail reference](../reference/mail.md) and [storage reference](../reference/storage.md).
- [Known limitations](../limitations.md#operations).
