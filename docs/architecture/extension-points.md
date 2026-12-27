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

### Your own credential steps

With the `auth` feature, `Bast(credential_steps=[...])` takes the app's own `bast.auth.CredentialStep`s:
each turns a request's headers into a `Credential`, passes with None, or refuses with `Unauthenticated` or a
`BastError` subclass of the app's. A `Credential` is a user id, the user's session generation when it was
issued, and optionally the credential's own id, which actions read as `ctx.credential_id`. Bast still checks
the account and its session generation and, with `organizations`, the membership and its role, so a step
cannot skip a policy or tenancy. The same steps run on every door that resolves a caller
from headers: REST, GraphQL, the MCP tool door (after personal MCP tokens) and the realtime WebSocket.
Bast's own step (access tokens, API keys) runs only when the list ends with `BUILTIN_CREDENTIALS`. Checked when
the app is built. See [your own credentials](../features/auth.md#your-own-credentials); the test proving
every door is `tests/auth/test_credential_steps.py`.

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

### Middleware

Request middleware (standard ASGI classes) around every request, and action middleware (`async def`
functions) around every action a door runs, seeing the caller. Given to `Bast(middleware=...,
action_middleware=...)` or in `config/app.py`, checked when the app is built, served by `panther run`.
See [Middleware](../features/middleware.md). Built-in CORS, when `CORS_ALLOWED_ORIGINS` is set, is the
first and outermost feature middleware, outside every other ([CORS](../how-to/cors.md#where-it-runs)).
The built-in cross-site guard, unless `CSRF_PROTECTION=false`, is the last and innermost feature
middleware ([CSRF](../how-to/csrf.md#where-it-runs)).

### Database dialect helpers

`bast.database.dialect` has four helpers for your own queries, marked public in the module's
docstring: `dialect_name`, `nulls_last`, `like_contains` and `for_update`. They exist so a query you
write by hand works on every supported database. To lock a model's rows, use the model query's
[`for_update()`](../orm/bulk-and-locks.md#take-turns-with-a-lock) instead: it keeps the organization filter and the actor's
scopes, and on SQLite takes the database's write lock. They are not in the API reference, and the rest of that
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
| To change an action's input or result from outside it | Not from [action middleware](../features/middleware.md#action-middleware): its `call_next()` value is opaque. Do it in the action |
| Middleware that uses the database | Not supported: action middleware runs while the request holds its connection |
| Your own door (gRPC, GraphQL subscriptions, your own WebSocket routes) | Bast serves HTTP, and the `realtime` feature's WebSocket at `/realtime`. Other ASGI scopes are ignored |
| Your own caller step with roles or an organization of its own (`CallerStep`) | Internal. A [credential step](#your-own-credential-steps) gives the user; Bast gives the roles and the organization |
| Your own queue driver | Drivers are `redis` and `memory` only |
| Your own storage driver | Drivers are `local` and `s3` only |
| Extra routes outside the pipeline | Internal only (`Hooks.routes`). Serve them from a separate app, or wrap the app ([below](#wrapping-the-asgi-app)) |
| Pluggable serialization, a replaceable ORM or a different web framework | No |

The common cause of the gaps is a principle, not an omission: the pipeline is one fixed sequence so its
guarantees can be stated. See [design decisions](design-decisions.md#why-middleware-stays-outside-the-pipeline).

### Wrapping the ASGI app

To run code around requests, use [middleware](../features/middleware.md): `Bast(middleware=[...])` takes
standard ASGI middleware classes, and `panther run app:app` serves the app with them. Wrapping the app
yourself is only for serving it with a server or framework of your own. CORS is built in: set
`CORS_ALLOWED_ORIGINS` rather than adding a CORS middleware ([how](../how-to/cors.md)); two CORS layers
would each add `Access-Control-Allow-Origin`, and browsers refuse a response that has two.

A `Bast` object is an ASGI application, so any ASGI server can serve it and any ASGI middleware can wrap
it. A wrapped object is not a `Bast`, though, so `panther run` cannot serve it: `panther` treats any
callable that is not a `Bast` as a factory, calls it with no arguments and stops with `The app factory
'wrapped:wrapped' failed: TypeError: ...`. Serve the wrapped object with that server directly (for
example `granian --interface asgi wrapped:wrapped`), and keep `app:app` for every other `panther`
command (migrations, `worker`, `scheduler`): they need the `Bast` object. A wrapper passes the lifespan
scope through, so the app's start-up checks and shutdown callbacks still run, but it is not part of
Bast's start-up checks: a mistake in it fails when it runs.

## Internal, may change

These are real, used by Bast itself, and visible in the source. They are **internal**: they have no
stability promise, and a minor release may change or remove them.

- **`bast.hooks`** (`Hooks`, `SessionProvider`, `RecordLoader`, `CallerStep`, `AuditSink`, the actor
  resolver, `install`, `get_hooks`). This is how each feature attaches to the kernel (see the
  [architecture overview](index.md#the-shape-of-bast)), its own middleware included (`Hooks.middleware`
  and `Hooks.action_middleware`). The hooks are process-wide. A session provider of your own must
  implement every method of `SessionProvider`, including `commit(ctx)`, which commits a context's
  transaction mid-way (a job's [chunked commits](../features/jobs.md#chunked-commits) call it).
- **`CallerStep`.** The protocol of a caller step, such as the `auth` and `organizations` ones. For a
  credential scheme of your own, use the supported [credential steps](#your-own-credential-steps) instead.
  A raw caller step has to be installed into the hooks yourself, after the features, and has to match the
  order and error rules the doors assume. The [cross-site guard](../how-to/csrf.md#what-the-guard-checks) decides once, while `Bast(...)` builds the
  app, whether a bearer token or an API key exempts a request: only when caller steps are installed by
  then. `Bast(...)` installs fresh hooks, so a step of your own can only be added after it. In an app with
  no other caller steps (no `auth` feature), bearer and API-key callers from browser pages on other
  origins then stay subject to the guard's `Origin` checks: list their origins in `CSRF_TRUSTED_ORIGINS`.
- **`bast.events.register_builtin`, `bast.policies.register_builtin` and `register_default`.** How Bast's own features
  register handlers and policies that must survive test snapshots. To replace a policy registered as a default, use
  `@policy` ([which ones](../policies.md#replacing-basts-own-policies)).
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
