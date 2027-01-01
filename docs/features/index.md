# Features

Bast is a small kernel plus eighteen features. The **kernel** is always there: settings, actions,
policies, the pipeline, the REST and GraphQL doors, validation, errors, in-process
[events](events.md), [middleware](middleware.md) and the `panther` command. Everything else is **off until you list it** in your
project's `config/app.py`:

```python
--8<-- "examples/shop/config/app.py:features-list"
```

A project with no `config/app.py` (or an empty list) is a kernel-only app: plain actions that take
and return typed values, no database, no accounts. A feature that is off is not imported, adds no
middleware or routes, runs no queries and creates no tables.

`Bast(...)` checks the list when the app is built, before anything is imported, and refuses to
start with a message naming the fix. It never waits for the first request:

| Mistake | What Bast says (abridged) |
|---|---|
| A misspelled feature | `Unknown feature 'databse': the features are observability, database, auth, organizations, audit, jobs, mail, storage, notifications, mcp, oauth, realtime, views, rate_limits, cache, reports, ai, search` |
| A missing dependency | `'auth' needs 'database': add it to features in config/app.py` |
| A missing setting | `DATABASE_URL is not set: the 'database' feature needs it` |
| A weak or missing key | `APP_KEY is not set: it signs access tokens`, `APP_KEY must be at least 32 bytes long` |
| A missing install extra | `'auth' needs: pip install 'Bast[auth]'` |
| A missing queue setting | `'jobs' needs REDIS_URL (or QUEUE_DRIVER=memory)` |
| A missing database driver | `'database' needs: pip install 'Bast[sqlite]' (DATABASE_URL uses aiosqlite)` |
| A `Model` with `database` off | `... needs the 'database' feature: add it to features in config/app.py` |

One case only warns: `DATABASE_URL` set while `database` is not in `features` (usually a copied
`.env`). The app starts and logs that nothing uses the URL.

Settings are plain environment variable names, read from the environment and from a `.env` file
in the working directory; real environment variables win. `panther new` writes `.env.example`
and a `.env` with a fresh `APP_KEY`. Every setting, with its default, is in the
[settings reference](../reference/settings.md).

## At a glance

| Feature | Needs | Install extra | Settings |
|---|---|---|---|
| `observability` | nothing | `Bast[otel]` | `READY_TIMEOUT` |
| `database` | `DATABASE_URL` | `Bast[database]`, plus a driver: `Bast[postgres]`, `Bast[mysql]` (MariaDB too), `Bast[mssql]`, `Bast[sqlite]` or `Bast[oracle]` | `DATABASE_URL`, `DATABASE_POOL_*`, `DATABASE_LOCK_TIMEOUT` |
| `auth` | `database` | `Bast[auth]` | `APP_KEY` (at least 32 bytes), `ACCESS_TOKEN_TTL`, `REFRESH_TOKEN_TTL` |
| `organizations` | `auth` | none beyond `auth` | `ORGANIZATION_HEADER` |
| `audit` | `database` | none beyond `database` | none |
| `jobs` | nothing (`database` for jobs with record parameters) | `Bast[jobs]` with `QUEUE_DRIVER=redis` (the default); none with `memory` | `QUEUE_DRIVER`, `REDIS_URL`, `JOB_STATUS_RETENTION`, `JOB_VISIBILITY_MARGIN` |
| `mail` | nothing (a delivering mailer needs a from address) | none for console and SMTP; `Bast[mailgun]`, `Bast[resend]` or `Bast[ses]` for those | `MAIL_MAILER`, `MAIL_FROM_ADDRESS`, `APP_KEY` and `MAIL_JOB_MAX_AGE` (with `jobs`), `MAIL_HOST`, `MAIL_PORT`, `MAIL_USERNAME`, `MAIL_PASSWORD`, `MAILGUN_*`, `RESEND_KEY`, `SES_*` |
| `storage` | nothing (a local disk needs `APP_KEY`, at least 32 bytes) | none for local disks; `Bast[storage]` for actions that take a file in a multipart request; `Bast[s3]` (which includes it) for S3, Spaces, R2 and MinIO | `STORAGE_DISK`, `STORAGE_ROOT`, `APP_URL`, `APP_KEY`, `SPACES_*`, `UPLOAD_MAX_BYTES`, `REQUEST_UPLOAD_MAX_BYTES`, `UPLOAD_REFERENCE_LIFETIME` |
| `notifications` | `database` and `auth` | none beyond `auth` | none |
| `mcp` | nothing (`database` and `auth` if tools need records and callers) | `Bast[mcp]` | `MCP_TOKEN_DEFAULT_TTL_DAYS`, `MCP_TOKEN_MAX_PER_USER` (personal MCP tokens, with `auth`) |
| `oauth` | `auth` and `mcp` | `Bast[oauth]` | `APP_URL` (the public https URL, no path), `OAUTH_CONSENT_URL` |
| `realtime` | nothing (`auth` for signed-in callers, `database` for record channels) | `Bast[realtime]` | `REALTIME_BROKER`, `REALTIME_REDIS_CHANNEL`, `REALTIME_AUTH_TIMEOUT`, `REALTIME_IDLE_TIMEOUT`, `REALTIME_MAX_MESSAGE_BYTES`, `REALTIME_MAX_CONNECTIONS_PER_USER`, `REALTIME_MAX_PENDING_PER_ADDRESS`, `REALTIME_MAX_PENDING`, `REALTIME_MAX_SUBSCRIPTIONS`, `REALTIME_SEND_QUEUE`, `REALTIME_RECHECK_INTERVAL`, `GRAPHQL_MAX_SUBSCRIPTIONS`, `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` ([GraphQL subscriptions](graphql-subscriptions.md)), `REDIS_URL` (with the default Redis broker) |
| `views` | nothing (`database` and `auth` for the cookie sign-in) | `Bast[views]` | `VIEWS_TEMPLATES_DIR`, `VIEWS_STATIC_DIR`, `STATIC_URL`, `VIEWS_CSP`, `VIEWS_FORM_MAX_BYTES`, `SESSION_STORE`, `SESSION_IDLE_TIMEOUT`, `SESSION_ABSOLUTE_TIMEOUT`, `SIGN_IN_PATH`, `REDIS_URL` (with `SESSION_STORE=redis`) |
| `rate_limits` | nothing (`REDIS_URL` with the default Redis store: a single Redis or Valkey server, not Cluster) | `Bast[rate-limits]` with `RATE_LIMIT_STORE=redis` (the default); none with `memory` | `RATE_LIMIT_STORE`, `RATE_LIMIT_FAIL`, `REDIS_URL`, `TRUSTED_PROXIES` |
| `cache` | nothing (`REDIS_URL` with the default Redis store) | `Bast[cache]` with `CACHE_STORE=redis` (the default); none with `memory` | `CACHE_STORE`, `CACHE_PREFIX`, `CACHE_MAX_VALUE_BYTES`, `CACHE_TIMEOUT`, `CACHE_LOCK_TIMEOUT`, `CACHE_MEMORY_MAX_ENTRIES`, `REDIS_URL` |
| `reports` | `database` | none beyond `database` | none |
| `ai` | `config/ai.py` | none in this delivery: no provider driver is built in yet, drivers come from packages | `AI_MODEL`, `AI_USAGE_LIMIT` |
| `search` | `database` | none beyond `database` | `SEARCH_BACKEND` |

The kernel's own settings (`APP_NAME`, `DEBUG`, `DEFAULT_PAGE_SIZE`, `MAX_PAGE_SIZE`,
`GRAPHQL_MAX_DEPTH`, `GRAPHQL_MAX_ROOT_FIELDS`, `GRAPHQL_MAX_TOKENS`, `GRAPHQL_MAX_SELECTIONS`,
`GRAPHQL_MAX_OVERLAPS`, `GRAPHQL_MAX_DOCUMENT_BYTES`, `GRAPHQL_MAX_DOCUMENT_LINES`, `GRAPHQL_MAX_RELATION_LOADS`, `GRAPHQL_MAX_CONNECTIONS`, `GRAPHQL_IDE`) apply
whatever is on; `.env.example` lists them with their defaults. `GRAPHQL_IDE` has no fixed default: unset,
it follows `DEBUG`.

## How the features depend on each other

An arrow means "needs": `Bast(...)` refuses to start if the feature at the arrow's start is on and
the one at its end is not. A dashed arrow means "works with, but does not require".

```mermaid
flowchart LR
    organizations --> auth
    auth --> database
    audit --> database
    jobs -.-> database
    jobs -.-> auth
    mail -.->|queues through| jobs
    storage -.->|scopes files by| organizations
    notifications --> auth
    notifications -.->|mail channel| mail
    mcp -.-> database
    mcp -.-> auth
    oauth --> auth
    oauth --> mcp
    realtime -.-> auth
    realtime -.->|record channels| database
    views -.->|cookie sign-in with| auth
    mail -.->|renders templates with| views
    reports --> database
    search --> database
```

- `organizations` needs `auth`, and `auth` needs `database`. So `organizations` also needs `database`.
- `audit` needs `database`: the log is a table.
- `jobs` needs no other feature to start. A job that takes a record needs `database`; jobs queued
  by signed-in users need `auth`, so a worker can look the user up again.
- `observability` starts alone and needs no other feature. Its `/ready` checks the database when
  `database` is on, and Redis when `jobs` runs on Redis; its job spans and metrics need `jobs`.
- `mail` and `storage` start alone. With `jobs`, mail is queued and retried; with
  `organizations`, files are kept apart per organization.
- `notifications` needs `auth` (and so `database`): its list is a table of users' rows. A notification that
  sends mail needs `mail`; with `jobs`, that mail is queued and retried.
- `mcp` starts alone. Its tools need `database` when they touch records, and `auth` for callers
  other than anonymous ones, exactly as on REST.
- `oauth` needs `auth` and `mcp`: it signs MCP clients in as people, at the MCP door.
- `realtime` starts alone: anonymous callers and declared topics. With `auth` connections sign in and are
  closed when their credentials end; record channels need `database`. Its default broker needs Redis;
  `REALTIME_BROKER=memory` reaches one process only.
- `views` starts alone: pages for anonymous visitors. With `auth` it adds the cookie sign-in; with `mail`,
  mail can be rendered from its templates.
- `rate_limits` starts alone. It limits the actions every door serves; the built-in limits on login and
  registration apply when `auth` is on.
- `cache` starts alone. Its automatic invalidation of a model's tags needs `database`, and its keys are scoped
  to the organization when `organizations` is on.
- `ai` starts alone: it needs `config/ai.py` and nothing else.
- `reports` needs `database`: a report reads records. Its reports are actions, so with `auth` and
  `organizations` on they are policy-checked and scoped to the organization like any other.
- `search` needs `database`: it finds records of models that declare what to search. `config/search.py` may set
  its `backend` and `language`.
- The invitation action (`InviteMember`) needs `mail` too, because it mails the token.

[Events](events.md) are part of the kernel, not a feature: they need nothing and cost nothing when
nobody listens.

## `observability`

A request id on every HTTP response and in every JSON log line (with the context filter on the
handler); a duration metric for every HTTP request, a span for every request except `/health` and
`/ready`, and a span and duration metric for every action a door runs; `GET /ready`, which checks the
database and Redis; spans and metrics for jobs (with `jobs` on) and the database pool gauge (with `database` on). It
is off by default and needs `Bast[otel]`. The JSON log formatter and context filter (action, actor, job
and trace on each line) are always available and need neither the feature nor the extra. [Read the full
page](../deployment/observability.md).

## `database`

Models, the query API, one session and transaction per action, record parameters and the
`panther migration:*` commands, on PostgreSQL, MySQL, MariaDB, SQL Server and SQLite (Oracle and
CockroachDB best-effort). It needs `DATABASE_URL` and the driver extra for your database.
[Read the full page](database.md).

## `auth`

Users, register, login with rotating refresh tokens, API keys, and an actor on every request so
policies can ask who is calling. It needs `database` and an `APP_KEY` of at least 32 bytes.
[Read the full page](auth.md).

## `organizations`

Tenancy: every model gets an `organization_id`, every query and save is confined to the caller's
organization, and another organization's record is `not_found`, never `forbidden`. Registering
creates an organization, and invitations bring others in. [Read the full page](organizations.md).

## `audit`

One audit entry for every mutating action, whether it succeeded, was denied, failed or is unknown, with the
door, the actor and the record, and with secrets redacted from the stored inputs. It needs
`database` and has no settings. [Read the full page](audit.md).

## `jobs`

Background work: a `Job` is an action that is queued instead of run, and a worker runs it later with
retries, a time limit, progress and a status you can read over REST and GraphQL. It needs Redis, or
the in-process queue for tests. [Read the full page](jobs.md); recurring jobs are on the
[scheduling page](scheduling.md).

## `mail`

Outgoing mail through named mailers (console, SMTP, Mailgun, Resend, SES, failover or your own):
invitations, password resets and `bast.mail.send` for your own messages. It starts with a console
mailer that delivers nothing. [Read the full page](mail.md).

## `storage`

Files on named disks (`local`, or S3, Spaces, R2 and MinIO): put, read, stream, delete, and expiring
links to download a file or upload one straight to the disk. Inside an organization a disk sees only
that organization's files. [Read the full page](storage.md).

## `notifications`

Tell users that something happened, by mail and in an in-app list their client polls. You write a class
per kind of notification and call `notify`; the list is served over REST and GraphQL, with an unread count
to poll. It needs `database` and `auth` and has no settings. [Read the full page](notifications.md).

## `mcp`

The actions you mark as tools, served to AI clients over MCP at `/mcp`, through the same pipeline as
REST: an agent acts as exactly the caller whose credentials it holds. It needs `Bast[mcp]`. With `auth`,
people can give their AI clients [personal MCP tokens](mcp-tokens.md). [Read the full page](mcp.md), and
[AI safety](../ai-safety.md) before you mark anything.

## `oauth`

Sign-in for MCP clients that cannot send a header, such as ChatGPT and Claude workspaces: the app is its own
OAuth authorization server for `/mcp`, and your own front end renders the consent page. The feature serves no
page and sets no cookie. It needs `auth` and `mcp`, `Bast[oauth]`, a public https `APP_URL` and an
`OAUTH_CONSENT_URL`. [Read the full page](mcp-oauth.md).
## `realtime`

A WebSocket door at `/realtime`: a client signs in with its first message, calls actions through the same
pipeline as REST, and receives pushes your code publishes to record channels (`orders.42`) and declared
topics, each receiver seeing only what they could read themselves. Redis fans pushes out across processes;
`REALTIME_BROKER=memory` reaches one process only. It needs `Bast[realtime]` with Redis. [Read the full
page](realtime.md).

## `views`

Server-rendered HTML pages next to the API: a page runs actions through the same pipeline (policies,
tenancy, audit) and renders a Jinja2 template, escaped with no way to turn escaping off for a whole template.
Static files with hashed names and long cache headers, HTML error pages, CSRF-checked forms, and with
`auth` a cookie sign-in with server-side sessions. It needs `Bast[views]`. [Read the full page](views.md),
and the [cookie sign-in](sign-in.md).

## `rate_limits`

Limits on how often an action may be called, per caller, address, credential, organization or input value.
A call over a limit is refused with a `429` before the action runs, on REST, GraphQL, the MCP tool
door and the WebSocket door. Login, registration and password reset are limited out of the box. The counters live in Redis, or
in the process for tests. [Read the full page](rate-limiting.md).

## `cache`

A cache whose keys are scoped to the organization by default: get, set, remember, increment and tag
invalidation, with entries dropped when a model they depend on is written. Read actions can be cached
behind their policy, and REST `get` and `list` answers carry an `ETag` and answer `304`. The entries live in
Redis, or in the process for tests. [Read the full page](cache.md).

## `reports`

Dashboard data as a declaration: a `Report` has parameters, a query and columns, and answers with rows or
series. It is an action, so the policy, organization scoping and rate limits apply, and REST and GraphQL
serve it. `Query.aggregate()` gives grouped counts, sums and day, month and year buckets, and a report can
keep its answer for a short time. [Read the full page](reports.md).

## `ai`

Named models from `config/ai.py`, each behind a provider's driver, so app code names a model and never a provider.
[Read the full page](ai.md).

## `search`

Full-text search of the models that declare what to search (`Meta.search`), on the app's own database: weighted
fields, all words must match, quoted phrases, filters, facet counts and snippets, one hit per record. A search is
scoped as `list` is, organization first and then the policy scopes, and the index is written in the same
transaction as the record. `search()` searches several models at once. [Read the full page](search.md).

## The `panther` command

`panther` creates projects, writes code stubs, runs migrations, serves the app, and runs workers
and the scheduler. Every command, its flags and what it needs are in the
[command reference](../cli/commands.md).

## Not here yet

Only the eighteen features above exist. What is planned but not built is listed on
[Not in Bast yet](../project/not-yet.md).

<script>
// Old links to the single Features page (modules.md#...) land here: send sub-section
// anchors on to the page that now holds them.
(function () {
  var moved = {"a-job": "jobs/#a-job", "a-unique-or-indexed-string-needs-max_length": "database/#a-unique-or-indexed-string-needs-max_length", "connection-settings": "database/#connection-settings", "database-notes": "database/#database-notes", "digitalocean-spaces": "storage/#digitalocean-spaces", "disks-and-configstoragepy": "storage/#disks-and-configstoragepy", "downloads": "storage/#downloads", "errors-in-actions-and-jobs": "storage/#errors-in-actions-and-jobs", "keeping-a-bucket-private": "storage/#keeping-a-bucket-private", "limits-in-one-place": "storage/#limits-in-one-place", "links-and-lifetimes": "storage/#links-and-lifetimes", "local-disk": "storage/#local-disk", "mailers": "mail/#mailers", "migrations": "database/#migrations", "ordering-by-a-column-that-can-be-null": "database/#ordering-by-a-column-that-can-be-null", "organization-scoping": "storage/#organization-scoping", "password-reset-and-unmailable-addresses": "mail/#password-reset-and-unmailable-addresses", "progress-and-status": "jobs/#progress-and-status", "queueing-a-job": "jobs/#queueing-a-job", "recurring-jobs": "scheduling/#recurring-jobs", "refusals-that-leave-work-behind": "database/#refusals-that-leave-work-behind", "retries-jobs-and-the-mail-queue": "mail/#retries-jobs-and-the-mail-queue", "retries-redelivery-and-time-limits": "jobs/#retries-redelivery-and-time-limits", "running-jobs": "jobs/#running-jobs", "s3-and-compatible-services": "storage/#s3-and-compatible-services", "sending": "mail/#sending", "signed-jobs-and-rotating-app_key": "jobs/#signed-jobs-and-rotating-app_key", "strings-types-collation-and-case": "database/#strings-types-collation-and-case", "testing-against-minio": "storage/#testing-against-seaweedfs", "tests-and-scripts": "jobs/#tests-and-scripts", "turning-organizations-on-later": "organizations/#turning-organizations-on-later", "uploads": "storage/#uploads", "using-a-disk": "storage/#using-a-disk", "what-becomes-of-a-job": "jobs/#what-becomes-of-a-job", "marking-tools": "mcp/#marking-tools", "startup-refusals": "mcp/#common-errors", "what-a-tool-looks-like": "mcp/#what-a-tool-looks-like", "connecting-a-client": "mcp/#connecting-a-client", "not-built-yet": "mcp/#not-built-yet", "signing-in-an-agent": "mcp-tokens/", "what-is-never-logged": "storage/#what-is-never-logged", "writing-a-transport": "mail/#writing-a-transport"};
  var anchor = window.location.hash.slice(1);
  if (anchor && moved[anchor] && !document.getElementById(anchor)) {
    window.location.replace(moved[anchor]);
  }
})();
</script>
