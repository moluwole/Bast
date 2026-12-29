# Building the app

`Bast(...)` does almost all of Bast's work before the first request. Constructing it needs no
running server and no database connection, which is why the CLI can import your app to write
migrations. This page lists what it does, in order, and why Bast prefers to fail here.

The code is [`app.py`](https://github.com/moluwole/Bast/blob/main/src/bast/app.py). Its module
docstring is the short version of this page.

<!-- skip: next "needs a project's models, actions and policies packages" -->
```python
# app.py
from bast import Bast

app = Bast(modules=["models", "actions", "policies"])
```

## The steps

```mermaid
sequenceDiagram
    autonumber
    participant You as app.py
    participant App as Bast.__init__
    participant Mod as bast.modules
    participant Reg as registries<br/>(actions, policies, models)
    participant Door as doors
    participant Hk as hooks

    You->>App: Bast(modules=[...])
    App->>App: settings (given, else environment + .env)
    App->>App: features (given, else config/app.py)
    App->>Mod: resolve(features, settings)
    Mod-->>App: enabled features, or ConfigurationError
    App->>Reg: import enabled features' packages
    App->>Reg: import every module in `modules`
    alt database is on
        App->>Reg: registry.configure(features), generate CRUD actions
    else database is off
        App->>Reg: refuse any declared model
    end
    App->>Reg: collect specs, check every policy is registered
    App->>Door: build GraphQL schema, plan REST routes
    Door-->>App: schema and routes, or a clash error
    App->>Mod: install_modules(features, app)
    Mod->>Hk: each feature installs its hooks
    App->>App: Starlette(routes, exception handlers, lifespan)
```

### 1. Settings

The `settings` argument if you pass one, else `get_settings()`: environment variables, with a `.env`
file in the working directory as the fallback, real environment variables winning
([settings reference](../reference/settings.md)). Once the features are resolved, these become the
process-wide settings (`configure_settings`).

### 2. Features

The `features` argument if you pass one, else `features` in `config/app.py`
([`config.py`](https://github.com/moluwole/Bast/blob/main/src/bast/config.py)). With no `config/app.py`
every feature is off: a kernel-only app. If you pass `modules` but Bast finds no `config/app.py`, it
logs a warning that every feature is off, because that is usually a server started from the wrong
directory.

`config_package` names another package to read (`"myshop.config"`). It is also where the `jobs`,
`mail` and `storage` features read `config/schedule.py`, `config/mail.py` and `config/storage.py`.
Features given in code without a `config_package` read none of those files: Bast imports nothing
from the working directory in that case.

### Feature resolution

`bast.modules.resolve`
([`modules/__init__.py`](https://github.com/moluwole/Bast/blob/main/src/bast/modules/__init__.py))
validates the list before anything is imported, in this order:

1. Every name is a known feature (`database`, `auth`, `organizations`, `audit`, `jobs`, `mail`,
   `storage`).
2. Every feature's dependencies are on: `auth` and `audit` need `database`, `organizations` needs
   `auth`.
3. The Python packages each feature needs are installed, including the driver your `DATABASE_URL`
   names (or the Redis client, with `QUEUE_DRIVER=redis`). The message names the extra:
   `pip install 'Bast[auth]'`.
4. Each feature's settings are present: `DATABASE_URL`, `APP_KEY` of at least 32 bytes for `auth`,
   `REDIS_URL` for `jobs` unless `QUEUE_DRIVER=memory`.

Each failure is a `ConfigurationError` naming what to add. If `DATABASE_URL` is set but `database`
is off, Bast logs a warning instead: nothing will use it.

### 3. Importing packages

`import_packages` imports each enabled feature's own packages, in feature order. That registers the
built-in models, actions and policies of `auth` and `organizations`, the audit model, and so on.
Then Bast imports every name in `modules`; for a package, all its submodules too, recursively
(`_import_tree`). Importing is what registers things: an `Action` subclass registers its
`ActionSpec` when the class statement runs, `@policy` registers a policy, `@on` an event handler.

Importing also runs the action checks. A class that has no docstring, no `policy`, no return
annotation, an unannotated parameter or a name longer than 200 characters raises at import
([`actions.py`](https://github.com/moluwole/Bast/blob/main/src/bast/actions.py)), so it is a build
failure, not a request failure.

### 4. Models and generated CRUD

With `database` on, the model registry is configured for the enabled features
([`models/registry.py`](https://github.com/moluwole/Bast/blob/main/src/bast/models/registry.py)):
each model's table is built (with an `organization_id` column only when `organizations` is on),
relations are resolved and mapped. A relation to an unknown model, or to one that needs a feature
that is off, is a `ConfigurationError` that leaves nothing half-built.

Then, for every model with `Meta.expose`, Bast declares the CRUD actions
([`crud.py`](https://github.com/moluwole/Bast/blob/main/src/bast/crud.py)). They are ordinary
`Action` subclasses named `list_<plural>`, `get_<singular>`, `create_<singular>`, `update_<singular>`
and `delete_<singular>`, each with the policy `<plural>.<operation>` (`notes.list`, `notes.get`, ...).
There is no default policy: you register each one, or the build fails in step 6.

Without `database`, no model may be declared. Any model that is not one of Bast's own raises a
`ConfigurationError` naming the feature, instead of failing at its first query.

### 5. Collecting specs

`specs` is what the app serves: every registered action that is not `internal` and whose `requires`
features are all on and whose `excluded_by` features are all off. Two actions can share a REST path
and GraphQL name when `requires` and `excluded_by` keep them apart (`register` is one action with
organizations on and another without).

### 6. Policy check

`policies.ensure_registered` raises one `ConfigurationError` listing every policy name an action
uses that nobody registered. It checks every action that can run in this app, internal ones (jobs)
included.

### 7. Building the doors

Both doors are generated from `specs`
([doors](doors.md)). The GraphQL schema is built first, then the REST routes are planned. Two actions
that would take the same REST method and path, or the same GraphQL field or type name, are a
`ConfigurationError` that names both. This happens before any module installs itself, so a clash has
no side effects.

### 8. Installing the features

`install_modules` runs each enabled feature's `install`, in the fixed order `database`, `auth`,
`organizations`, `audit`, `jobs`, `mail`, `storage`, and then makes the collected hooks the
process-wide hooks:

| Feature | What it installs |
|---|---|
| `database` | Configures the engine (it connects on first use), the session provider and the record loader. Warns at start-up if `DATABASE_LOCK_TIMEOUT` is unset on PostgreSQL or SQL Server, where lock waits otherwise have no limit |
| `auth` | The `auth` caller step and the actor resolver |
| `organizations` | The organization caller step, after `auth`'s, and an actor resolver that wraps `auth`'s |
| `audit` | The audit sink |
| `jobs` | Checks `config/schedule.py`, builds the queue driver (a Redis client that connects on first use, or the in-process queue), registers the after-commit queue handler and a shutdown callback |
| `mail` | Builds and checks every mailer; with `jobs`, requires `APP_KEY` and the `cryptography` package; shutdown callback |
| `storage` | Builds and checks every disk; mounts the signed-link routes for local disks; shutdown callback |

### 9. The Starlette app

Bast wraps one Starlette application. Its routes are:

- `GET /health`, answering `{"status": "ok"}`. It checks nothing: no database, no queue. See
  [limitations](../limitations.md#operations).
- The REST routes under `/api`.
- `POST /graphql` (and `GET /graphql` for GraphiQL when `Settings.graphql_ide_enabled` is true: `GRAPHQL_IDE`, or `DEBUG` when it is unset).
- Routes features add outside the pipeline: `storage` mounts its signed upload and download links.

Starlette's own 404, 405 and unexpected errors are turned into Bast's standard error body
([errors](../reference/errors.md#the-rest-error-body)). Trailing-slash redirects are off.

## Lifespan

Granian runs the ASGI lifespan, and Bast uses it for two things
([`_lifespan`](https://github.com/moluwole/Bast/blob/main/src/bast/app.py)):

- **At startup**, with the `database` feature on, the app connects once to run
  `Database.check_server`. On SQL Server this checks that `READ_COMMITTED_SNAPSHOT` is on and that the
  TLS certificate is acceptable. A refusal stops the app, and the engine is disposed. On every other
  database the check does nothing. An unreachable database does not stop the app: it logs a warning
  and carries on, and the check runs on the first connection. `panther run` makes the same check
  before it starts Granian, so a refusal is one error line, not a lifespan traceback.
- **At shutdown**, the app first waits up to 10 seconds for the audit entries and event handlers that cancelled calls left
  to finish on their own. Then the features' shutdown callbacks run, last registered first: with the features
  in fixed order that is `storage`, then `mail`, then `jobs`. A callback that raises is logged and
  does not stop the others. Then the database engine's connections are closed.

## Start-up failure philosophy

Bast's rule is that a mistake in how you set the app up must stop the app when it starts, with a
message that names the fix, and must never wait for the first request that happens to hit it. The
build catches:

- unknown features, missing dependencies, missing packages and extras, missing or too-short settings;
- an action defined wrongly, or a policy nobody registered;
- a model declared without `database`, or a relation that cannot be resolved;
- a REST route or GraphQL name clash, or two GraphQL input classes that would take the same type name;
- a bad schedule entry, mailer or disk in `config/schedule.py`, `config/mail.py`, `config/storage.py`;
- a `DATABASE_URL` that no async dialect can use, or a SQL Server database without RCSI.

The reason is operational. A framework that serves a half-working app lets the first customer
find the missing setting. Failing at start makes the deploy fail instead, where a health check or an
orchestrator catches it before traffic arrives.

What the build does **not** catch: whether the database or Redis is reachable, whether migrations
have been applied, and whether the credentials of a mail provider or storage bucket are valid. Those
are first used on a request or a job.

## Consequences

- **One app per process.** Settings, hooks, the action and policy registries and the database
  configuration are process-wide. Building a second `Bast(...)` replaces the hooks and the database
  of the first. The test suites in this repository wrap registries in snapshots to cope with this.
  If you run several apps in one process, they will share state.
- **Import order is part of the contract.** Everything registers at import time, so your `modules`
  list has to name every package that declares actions, models, policies or handlers.
- **Cost moves to start-up.** Schema generation, route planning and the checks above run once, so
  start-up time grows with the number of actions. Requests do not repeat that work.

## Related

- [Request lifecycle](request-lifecycle.md): what the built app does for each request.
- [Extension points](extension-points.md): app factories and configuration packages.
- [Settings](../reference/settings.md) and [limitations](../limitations.md).
