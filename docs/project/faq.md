# FAQ

Short answers, each from what Bast does today. Where an answer needs more, it links to the page
that has it.

## For newcomers

### What is Bast?

An async Python framework for APIs. You write models, actions and policies once. Bast serves them as
a REST API (under `/api`) and a GraphQL API (at `/graphql`) through one pipeline, so validation,
authorization, organization scoping, the transaction, audit and events are the same whichever way a
request comes in. See [Concepts](../concepts.md).

### Can I install it with `pip install Bast`?

Not yet. That installs the old 1.x series, a different framework, which shares the `Bast` name on
PyPI. Bast 2 is a pre-release until 2.0.0, so name its version: `pip install "Bast[sqlite,auth]==2.0.0a1"`
(see [Installation](../get-started/installation.md)). From 2.0.0, `pip install Bast` installs Bast 2.

### Which Python versions does it need?

Python 3.12 or newer. CI tests 3.12, 3.13 and 3.14.

### Do I need a database?

No. With no features on, Bast is a kernel-only app: actions that take and return typed values, no
database, no accounts. A model needs the `database` feature. See [Features](../features/index.md).

### Which databases work?

PostgreSQL, MySQL and MariaDB, SQL Server and SQLite are tested on every change. SQLite is for
development and tests, because it allows a single writer. Oracle, CockroachDB and other SQLAlchemy
async databases are best-effort: nothing tests them. See [Database](../features/database.md).

### What are the features?

Eighteen, each off until you list it in `config/app.py`: `observability`, `database`, `auth`, `organizations`, `audit`,
`jobs`, `mail`, `storage`, `notifications`, `mcp`, `oauth`, `realtime`, `views`, `rate_limits`, `cache`, `reports`, `ai` and `search`. Events are part of the kernel. See [Features](../features/index.md).

### Where do I start?

The [quickstart](../quickstart.md) runs the reference shop and calls it over REST and GraphQL. The
[tutorial](../tutorial/index.md) then builds a notes app, one concept at a time. The reference app is
[`examples/shop`](https://github.com/moluwole/Bast/tree/main/examples/shop).

### Why is my GraphQL field `dueDate` and not `due_date`?

GraphQL names are camelCase. A model's `due_date` is `dueDate` in a query, and a query that uses
`due_date` gets an error with code `bad_request`. REST keeps the Python names. See
[troubleshooting](troubleshooting.md#graphql-says-bad_request-for-a-field-that-exists).

### What does `panther` do?

It starts projects, writes starter files, runs migrations, serves the app, runs workers and gives a
user a role. See [The Panther CLI](../cli/index.md). The `bast` command is the old name of `panther`
and is deprecated.

### How do I run it in production?

Behind a reverse proxy, with a server database, a real `APP_KEY` and, if you use jobs, a worker.
See [Deploying](../deploying.md) and the [production checklist](../deployment/checklist.md).

## For people evaluating Bast

### Is it ready for production?

Bast 2 is `2.0.0a1`, an alpha. Until 2.0.0 is released, the public API may change between versions.
From 2.0.0 it follows semantic versioning (see [API stability and versioning](stability.md)). Read
[Known limitations](../limitations.md) and [Not in Bast yet](not-yet.md) before you decide.

### What does Bast do that I would otherwise wire myself?

Tenancy (every record and role belongs to an organization, and data never crosses between them),
login with rotating refresh tokens and API keys, an audit entry for every mutating action, background
jobs with workers and recurring jobs, mail through named mailers, and file storage with expiring
links. All of it goes through the one pipeline. See [Architecture](../architecture/index.md).

### What does it not do?

Bast's API takes no cookies (the [cookie sign-in](../features/sign-in.md) is for its pages only), and
Bast has no federated login (Google, GitHub, SAML), no GraphQL live queries or subscriptions over HTTP, no frontend
build pipeline, no translation (i18n) support. Planned but unbuilt: report exports and schedules, and an
approval step for the AI tool door. Each has a line in [Not in Bast yet](not-yet.md), with what to use instead.

### Can it push live updates to a browser?

Yes, with the `realtime` feature: a WebSocket door at `/realtime`. A client signs in with its first message,
calls actions through the same pipeline as REST (policy, organization, audit, rate limits), and subscribes
to a record such as `orders.42`, or to a topic you declare. Your code publishes after its transaction
commits, and each receiver gets only what they could read themselves. Fan-out across servers uses Redis;
`REALTIME_BROKER=memory` reaches one process only. Pushes are not stored and cannot be replayed, so a client
reads the current state when it connects. See [Realtime (WebSockets)](../features/realtime.md).

### Does the GraphQL API have subscriptions?

Yes, with the `realtime` feature. Set `Meta.subscriptions` on a model (or declare an event with
`graphql.subscription(...)`) and the schema gets `orderCreated`, `orderUpdated(id)` and `orderDeleted(id)`,
served over a WebSocket at `/graphql` with the `graphql-transport-ws` protocol that Apollo Client, urql and
GraphiQL speak. `save()` and `delete()` publish the changes after the transaction commits, and every event is
read again as the subscriber, with their organization, scopes and `get` policy, so a subscription never shows
more than a query would. Like pushes, events are not stored or replayed. See [GraphQL
subscriptions](../features/graphql-subscriptions.md).

### Does Bast cache?

Yes, with the opt-in `cache` feature. You get a cache whose keys are scoped to the organization by default,
`remember` with protection against a stampede, tags that are dropped when a model is written, read actions
cached behind their policy, and an `ETag` and `304` on REST `get` and `list`. Redis holds the entries (or
memory, for one process). It caches reads only, does not see raw SQL writes, and a store that is down is a
miss, not an error. See [Cache](../features/cache.md).

### Can I add a middleware, or my own route?

Middleware, yes: standard ASGI middleware around every request, and action middleware around every
action a door runs, both listed in `Bast(...)` or `config/app.py`. See
[Middleware](../features/middleware.md). Your own routes, no: there is no documented way to mount
them. The way in is an action, which every door serves. For things that belong in front of the app
(TLS, floods at the edge), use a reverse proxy: see [Reverse proxy and
HTTPS](../deployment/reverse-proxy.md).

### Does it have an admin interface or a frontend?

No admin interface. With the [`views` feature](../features/views.md) you can write server-rendered pages
(Jinja2 templates, static files, a cookie sign-in) that run your actions, so building one is yours to do. GraphiQL, a query editor for the GraphQL door, is served at `GET /graphql` only
when `DEBUG` is on (`panther new` sets it in your local `.env`) or you set `GRAPHQL_IDE=true`.

### Can a browser app on another domain call it?

Yes. CORS is closed by default; set `CORS_ALLOWED_ORIGINS` to the front end's origin and Bast answers the
preflight and adds the headers. See [Call Bast from a browser](../how-to/cors.md).

### Does Bast protect against CSRF?

Bast's API reads no cookies, so on its own it gives a forged cross-site request nothing to spend. Pages (the
`views` feature) do use a session cookie, and every page form is CSRF-checked, with a token and the
cross-site rules, before it runs ([Pages](../features/views.md#csrf-on-forms)). An app can add
that trust (a cookie read by its own code, an auth proxy, an intranet), so a guard refuses state-changing
requests a browser marks as sent from another origin, a sibling subdomain included. It is on by default. See
[Refuse cross-site requests (CSRF)](../how-to/csrf.md).

### How is access controlled?

Every action names a policy, a rule that takes the actor (who is calling) and, for a record, the
record, and returns true or false. Both doors apply it. A scope, a rule that narrows a query, limits
which records a caller can see. See [Policies](../policies.md) and
[Authentication and policies](../architecture/auth-and-policies.md).

### How do I know what happened to my data?

With the `audit` feature, each mutating action writes an entry to `bast_audit_entries`: the actor, the
door (`rest` or `graphql`), the action, the record and whether it succeeded, was denied, failed or is unknown.
Reads are not audited. Inputs named like secrets, and hidden model fields, are stored as
`[redacted]`. See [Audit](../features/audit.md) and [Security](security.md).

### How fast is it?

The repository holds a first benchmark baseline against FastAPI, in
[`bench/RESULTS.md`](https://github.com/moluwole/Bast/blob/main/bench/RESULTS.md), run on PostgreSQL.
It is a baseline, not a promise. See [Performance](../architecture/performance.md).

### Is it tested?

Yes: the test suite runs on every pull request on SQLite, PostgreSQL, MySQL, MariaDB and SQL Server
(one Python each; every push to `main` runs SQLite on 3.12, 3.13 and 3.14, and the others on 3.12 and 3.14), with Redis for
the jobs tests. A docs-only pull request runs SQLite alone; one that only changes the benchmark's code
(`bench/`, apart from Markdown) runs SQLite and PostgreSQL. See [Contributing](contributing.md).

### How do I get notified of a release?

Releases are tagged `vX.Y.Z` and announced on
[GitHub Releases](https://github.com/moluwole/Bast/releases). There is no `CHANGELOG` file. See
[Releases](releases.md).

### Who maintains it, and how do I get help?

Bast is maintained by volunteers, with no fixed response time. Open an issue at
[github.com/moluwole/Bast](https://github.com/moluwole/Bast/issues) after reading
[Troubleshooting](troubleshooting.md). Report a security problem privately: see [Security](security.md).

## Related

- [Troubleshooting](troubleshooting.md)
- [Not in Bast yet](not-yet.md)
- [Known limitations](../limitations.md)
- [Releases](releases.md)
