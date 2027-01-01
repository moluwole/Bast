# Configuration

!!! note "Where we are in the notes app"
    **Start:** the project from [Your project](project-structure.md#your-first-endpoint): `panther
    new notes` plus a public `Ping` action. **End of this page:** the `database` and `auth` features
    are on, the database is migrated, and you have registered a user and hold an access token.

A Bast app is configured in two places:

- **Features**, in `config/app.py`: *what the app is made of*. Each feature is a list entry, such as
  `"database"` or `"auth"`. This file is code, and it is committed.
- **Settings**, in environment variables or `.env`: *how this copy of the app connects and
  behaves*. Examples are the database URL, the signing key and token lifetimes. Settings change
  from one machine or environment to the next, and secrets live here.

When the app starts, Bast reads both and checks them against each other. If something is missing,
such as a feature that needs another feature, a setting or a package, the app stops with a message
that names the fix. Problems never wait until the first request.

## Features

`config/app.py` defines one list:

```python
# config/app.py
features: list[str] = ["database", "auth"]
```

Every feature is **off by default**, and a feature that is off costs nothing: its code is not even
imported. With no features, Bast is a plain action server, with no database and nobody signed in.

| Feature | Gives you | Needs |
|---|---|---|
| `database` | models, queries, migrations, one transaction per action | `DATABASE_URL` and the driver's extra (see [Databases](#databases)) |
| `auth` | users, register/login, refresh tokens, API keys, roles | `database`, `APP_KEY` (32+ bytes), `Bast[auth]` |
| `organizations` | tenancy: every record and role belongs to an organization | `auth` |
| `audit` | one audit entry per mutating action | `database` |
| `jobs` | background jobs, progress, schedules | `REDIS_URL` and `Bast[jobs]`, or `QUEUE_DRIVER=memory` |
| `mail` | outgoing mail through named mailers | nothing for the console mailer; a from address and credentials to deliver. With `jobs` on too (mail is then sent from the queue): `APP_KEY` (32+ bytes) and `Bast[jobs]`, because queued mail is signed and encrypted with the key |
| `storage` | files on named disks with expiring links, and files as action input | `APP_KEY` for the local disk; `Bast[storage]` for multipart uploads; `Bast[s3]` (which includes it) for S3-compatible disks |
| `notifications` | notifications by mail and in an in-app list | `database` and `auth`; a mail notification needs `mail` |
| `rate_limits` | limits on how often an action may be called, with built-in limits on login, registration and password reset ([details](features/rate-limiting.md)) | `REDIS_URL` and `Bast[rate-limits]`, or `RATE_LIMIT_STORE=memory` |
| `realtime` | a WebSocket door at `/realtime`: calls through the same pipeline, and pushes to channels ([details](features/realtime.md)) | `REDIS_URL` and `Bast[realtime]`, or `REALTIME_BROKER=memory` (one process only) |
| `cache` | a cache scoped to the organization, tag invalidation, cached read actions and `ETag`/`304` on REST reads ([details](features/cache.md)) | `REDIS_URL` and `Bast[cache]`, or `CACHE_STORE=memory` |
| `ai` | named models from `config/ai.py`, each behind a provider's driver ([details](features/ai.md)) | `config/ai.py` and a driver (none is built in yet; drivers come from packages) |
| `reports` | report classes: policy-checked, organization-scoped dashboard data as rows or series, with an optional short cache ([details](features/reports.md)) | `database` |
| `search` | full-text search of the models that declare what to search, on the app's own database | `database` |
| `mcp` | actions marked `tool = True` served to AI agents as tools at `/mcp` ([details](features/mcp.md)); with `auth`, people can create personal tokens for their AI clients ([details](features/mcp-tokens.md)) | `Bast[mcp]`, and an ASGI server that runs the app's lifespan |

Order in the list does not matter. Bast always loads features in dependency order. Each feature's
full story is in [Features](features/index.md).

### Doors

Both doors, REST under `/api` and GraphQL at `/graphql`, are on by default. An app whose clients use only
one turns the other off with a second list in `config/app.py`:

```python
doors: list[str] = ["graphql"]  # no REST door: every /api path is a 404
```

`/health` is always served, and the MCP and WebSocket doors follow their features. What a door turned off
changes, and what needs which door: [Turning a door off](architecture/doors.md#turning-a-door-off).

An app with the `auth` feature that serves its own `login`, `register` or other auth actions turns Bast's built-in
ones off with a third name in `config/app.py` (or `Bast(auth_actions=...)`):

```python
auth_actions = {"login": False, "register": False}  # True (the default) serves them all, False none
```

The names, and what start-up refuses: [Turning built-in actions off](features/auth.md#turning-built-in-actions-off).

An app with the `organizations` feature that has its own invitation or member actions does the same with a fourth
name, `organization_actions` (`Bast(organization_actions=...)`). It is separate from `auth_actions`:

```python
organization_actions = {"invite_member": False, "accept_invitation": False}  # True (the default) serves them all, False none
```

The names, and what start-up refuses: [Turning built-in actions off](features/organizations.md#turning-built-in-actions-off).

### Turning on the database and sign-in

The notes app needs somewhere to keep notes and a way to know who wrote them, so it needs
`database` and `auth`. Suppose you add only `auth` first:

```python
features: list[str] = ["auth"]
```

`panther run` stops at start-up and names the fix:

```text
Error: Importing app module 'app' failed: ConfigurationError: 'auth' needs 'database': add it to features in config/app.py
```

Add `database` too:

```python
features: list[str] = ["database", "auth"]
```

```text
Error: Importing app module 'app' failed: ConfigurationError: DATABASE_URL is not set: the 'database' feature needs it (set it in the environment or .env)
```

Set the database URL in `.env`. A SQLite file needs no server, which suits development:

```sh
echo 'DATABASE_URL=sqlite+aiosqlite:///notes.db' >> .env
```

The `auth` feature brings its own tables: users, refresh tokens, API keys and roles (and, with `mcp` on too, personal MCP tokens). Create them
with a migration ([Migrations and databases](orm/migrations.md) explains migrations), and start the server:

```sh
panther migration:create -m initial
panther migration:run
panther run
```

```text
Created migrations/versions/20261204_af9b2362f58d_initial.py
Migrated to head
[INFO] Starting granian (main PID: 19663)
[INFO] Listening at: http://127.0.0.1:8000
```

(Output on these pages is trimmed to the lines that matter. Here, Alembic's own `Generating ...`
line and the worker start-up lines are left out.)

Register a user. Without the `organizations` feature, registering takes an email, a password and a
name, and answers with tokens:

```sh
curl -s localhost:8000/api/auth/register -H 'content-type: application/json' \
  -d '{"email":"ada@example.com","password":"correct horse battery","name":"Ada"}'
```

```json
{"access_token":"eyJhbGciOi...","refresh_token":"QdhdI5wy...","token_type":"bearer"}
```

Keep the access token in a shell variable, because the guides that follow send it with every call:

```sh
TOKEN=$(curl -s localhost:8000/api/auth/login -H 'content-type: application/json' \
  -d '{"email":"ada@example.com","password":"correct horse battery"}' | jq -r .access_token)
AUTH=(-H "Authorization: Bearer $TOKEN" -H 'content-type: application/json')
```

An access token lasts 15 minutes (`ACCESS_TOKEN_TTL`), which is shorter than reading the next
pages. When a call answers `401`, run the two lines above again to get a fresh token, or exchange
the refresh token at `POST /api/auth/refresh`. A token that is wrong or expired is refused before
any of your code runs. A wrong one is `unauthenticated`:

```text
{"error":{"code":"unauthenticated","message":"Invalid or expired access token","details":null}} [401]
```

A token that was valid and has expired is `session_expired`, so a client can tell "sign in again" from
"never signed in":

```text
{"error":{"code":"session_expired","message":"Your session has expired; sign in again","details":null}} [401]
```

## Settings

Every setting is an environment variable. Bast reads it from the process environment and from a
`.env` file in the directory the app starts in:

- **A real environment variable wins** over the same name in `.env`. In production, set real
  variables (or your platform's secrets) and leave `.env` out entirely.
- Names are plain, with no prefix: `DATABASE_URL`, not `BAST_DATABASE_URL`. Case does not matter.
- `.env` accepts comments, quotes and `export NAME=value` lines.
- Every setting is optional at this level. Each feature checks the settings it needs when the app
  starts.

`.env.example` in your project lists nearly every setting with its default (`DATABASE_POOL_TIMEOUT`
and `SPACES_PATH_STYLE` are not in it). The tables below explain them all.

### General

| Setting | Default | Meaning |
|---|---|---|
| `APP_NAME` | `Bast` | The app's name, and the `service` of each error event ([error reporting](deployment/error-reporting.md)) |
| `APP_KEY` | none | Signs access tokens, signed links and job envelopes. At least 32 bytes. See [`APP_KEY`](#app_key) |
| `DEBUG` | `false` | Local development: turns on the GraphiQL playground (see `GRAPHQL_IDE`) and GraphQL's "Did you mean" suggestions for unknown names. `panther new` sets it to `true` in the project's `.env`, not in `.env.example`; keep it off in production. Error details are never sent to clients either way |

### Database

| Setting | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | none | Which database to use; see [Databases](#databases) |
| `DATABASE_POOL_SIZE` | `5` | Connections each process keeps open (not SQLite) |
| `DATABASE_MAX_OVERFLOW` | `10` | Extra connections opened under load, beyond the pool |
| `DATABASE_POOL_RECYCLE` | `1800` | Seconds before a pooled connection is replaced; `-1` for never |
| `DATABASE_POOL_TIMEOUT` | `30` | Seconds a request waits for a free connection before it fails |
| `DATABASE_POOL_PRE_PING` | `true` | Test a pooled connection before use, and replace it if the server dropped it |
| `DATABASE_LOCK_TIMEOUT` | none | Seconds a statement may wait for a lock before it fails with `503 busy`; unset means the database's own default |

### Sign-in, organizations and lists

| Setting | Default | Meaning |
|---|---|---|
| `ACCESS_TOKEN_TTL` | `900` | Seconds an access token is valid (15 minutes) |
| `REFRESH_TOKEN_TTL` | `2592000` | Seconds a refresh token is valid (30 days) |
| `SESSION_MAX_AGE` | unset | Seconds a token sign-in may last however often it is refreshed; unset, no cap |
| `REMEMBER_SESSION_MAX_AGE` | unset | Seconds a sign-in with `remember` may last (tokens, and the cookie sign-in's persistent cookie); unset, `SESSION_MAX_AGE` for tokens and `SESSION_ABSOLUTE_TIMEOUT` for the cookie |
| `LOGIN_LOCKOUT_ATTEMPTS` | `0` | Password attempts per email (and address) before a lockout; 0 for none (needs `rate_limits`) |
| `LOGIN_LOCKOUT_WINDOW` | `900` | Seconds the attempts are counted over |
| `LOGIN_LOCKOUT_DURATION` | `900` | Seconds a lockout lasts |
| `LOGIN_LOCKOUT_BY` | `email_and_address` | `email_and_address` (with an email-only ceiling of four times the attempts) or `email` |
| `MCP_TOKEN_DEFAULT_TTL_DAYS` | `90` | Days a personal MCP token lasts when created without `expires_in_days` (`mcp` with `auth`). Must be 1 to 3650; every token expires |
| `MCP_TOKEN_MAX_PER_USER` | `25` | Live personal MCP tokens one user may hold, per organization with `organizations` (`mcp` with `auth`). Must be 1 to 1000 |
| `OAUTH_CONSENT_URL` | unset | The page of your front end where a person approves an MCP client (`oauth` feature, which requires it): https, or http to localhost, with no fragment |
| `OAUTH_CONNECTIONS_MAX_PER_USER` | `25` | Live [OAuth connections](features/mcp-oauth.md#the-cap-on-connections) one person may hold, per organization with `organizations` (`oauth` feature). Must be 1 to 1000 |
| `INVITATION_LIFETIME` | `604800` | Seconds an invitation lasts (seven days), from `3600` to `2592000`; a resend restarts it (`organizations` feature) |
| `INVITATION_EXPIRY_STARTS` | `queued` | When an invitation's lifetime starts: `queued`, when its mail is handed over; `sent`, when the provider accepts it |
| `INVITATION_MAILS_PER_ADDRESS_PER_DAY` | `5` | Invitation mails one organization may send one address in 24 hours (needs `rate_limits`) |
| `INVITATION_MAILS_PER_ORGANIZATION_PER_DAY` | `0` | Invitation mails one organization may send in 24 hours; 0 for none (needs `rate_limits`) |
| `INVITATION_RESEND_COOLDOWN` | `60` | Seconds after a delivery before an invitation can be resent |
| `INVITATION_RECEIPT_TIMEOUT` | unset | Seconds after a delivery before a missing mail receipt lists the invitation as `failed` (`stale`); unset, `MAIL_JOB_MAX_AGE` plus 600 with `jobs`, 3600 without |
| `ORGANIZATION_HEADER` | `X-Organization` | The request header that names the organization (`organizations` feature) |
| `ORGANIZATION_OWNERS` | `many` | How many owners an organization may have: `many` (the default), any number; `one`, at most one, kept by a unique index on memberships. It shapes the schema: make a migration after changing it. See [One owner per organization](features/organizations.md#one-owner-per-organization) |
| `ORGANIZATION_REFUSAL` | `forbidden` | How the header refuses an organization that is not the caller's: `forbidden` (the default) keeps 403 "You are not a member of this organization"; `not_found` answers 404 `organization_not_found`, "Organization not found". An organization argument always answers 404 |
| `ERROR_CODES` | `{}` | The code clients see for each of Bast's own error codes, as a JSON object: `{"validation_error":"BAD_USER_INPUT"}`. See [Errors](reference/errors.md#renaming-basts-codes-error_codes) |
| `DEFAULT_PAGE_SIZE` | `25` | Items per page when a list call does not say |
| `MAX_PAGE_SIZE` | `100` | The most items one page may hold |

### CORS

Closed by default. The list settings take a comma-separated value or a JSON list. See
[Call Bast from a browser](how-to/cors.md).

| Setting | Default | Meaning |
|---|---|---|
| `CORS_ALLOWED_ORIGINS` | empty | The origins whose pages may read responses. Empty means CORS is off. A pattern under a shared-hosting domain (`https://*.github.io`) is refused |
| `CORS_ALLOWED_METHODS` | `GET, POST, PUT, PATCH, DELETE` | The methods a preflight may ask for. `*` is refused |
| `CORS_ALLOWED_HEADERS` | `Authorization, Content-Type` | The request headers a preflight may ask for. `ORGANIZATION_HEADER` is always added. Add `X-API-Key` for a page that sends an API key. `*` is refused |
| `CORS_EXPOSED_HEADERS` | `Retry-After` | The response headers a page may read. `*` alone exposes every one |
| `CORS_MAX_AGE` | `600` | Seconds a browser may cache a preflight answer |

### CSRF

On by default. See [Refuse cross-site requests (CSRF)](how-to/csrf.md).

| Setting | Default | Meaning |
|---|---|---|
| `CSRF_PROTECTION` | `true` | Refuse state-changing requests a browser marks as sent from another origin, a sibling subdomain included. `false` installs no guard |
| `CSRF_TRUSTED_ORIGINS` | empty | Extra origins whose pages may send state-changing requests without credentials, in the forms `CORS_ALLOWED_ORIGINS` takes. A lone `*` is refused |

### Jobs, rate limits, cache, mail, storage and GraphQL

| Setting | Default | Meaning |
|---|---|---|
| `QUEUE_DRIVER` | `redis` | `redis` (shared with `panther worker`) or `memory` (this process only) |
| `REDIS_URL` | none | The Redis server for `QUEUE_DRIVER=redis`, `RATE_LIMIT_STORE=redis`, `REALTIME_BROKER=redis` and `CACHE_STORE=redis` |
| `RATE_LIMIT_STORE` | `redis` | With `rate_limits`: `redis` (uses `REDIS_URL`, shared by every process) or `memory` (counts per process) |
| `REALTIME_BROKER` | `redis` | With `realtime`: `redis` (uses `REDIS_URL`, reaches every process) or `memory` (one process only). The other `REALTIME_*` settings are in the [settings reference](reference/settings.md#realtime) |
| `SEARCH_BACKEND` | `database` | With `search`: `database` (the app's database's own full-text search) or `memory` (this process only); wins over `backend` in `config/search.py` |
| `CACHE_STORE` | `redis` | With `cache`: `redis` (uses `REDIS_URL`) or `memory` (this process only), or a store named in `config/cache.py` |
| `CACHE_PREFIX` | `bast:cache:` | With `cache`: the start of every key the Redis store writes |
| `CACHE_MAX_VALUE_BYTES` | `1048576` | With `cache`: the largest value stored |
| `CACHE_TIMEOUT` | `0.25` | With `cache`: seconds a Redis call may take before it is a miss |
| `CACHE_LOCK_TIMEOUT` | `10` | With `cache`: seconds other processes wait for a `remember` value |
| `CACHE_MEMORY_MAX_ENTRIES` | `10000` | With `cache`: entries a memory store keeps |
| `RATE_LIMIT_FAIL` | `open` | With `rate_limits`: let calls through (`open`) or refuse them (`closed`) when the store is down |
| `TRUSTED_PROXIES` | empty | Reverse proxies whose forwarded header is believed when working out the client address (`ctx.client_address`, the audit log, rate limits) |
| `TRUSTED_PROXY_HEADER` | `x-forwarded-for` | The one header those proxies write the client's address in: `x-forwarded-for` or `forwarded`. The other is ignored |
| `AUDIT_CLIENT_ADDRESS` | `truncate` | With `audit`: what the audit log and the change log keep of the caller's address: its network (`truncate`: IPv4 `/24`, IPv6 `/48`), all of it (`keep`) or none (`drop`). See [personal data](features/audit.md#personal-data) |
| `AUDIT_USER_AGENT` | `keep` | With `audit`: whether the change log keeps the caller's `User-Agent` (`keep` or `drop`) |
| `AUDIT_RETENTION_DAYS` | `365` | With `audit`: days an audit log entry is kept, `0` for ever. Entries are deleted only when `panther audit:prune` runs ([retention](features/audit.md#retention-and-pruning)) |
| `CHANGE_LOG_RETENTION_DAYS` | `365` | With `audit`: days a change log entry is kept, `0` for ever; deleted only when `panther audit:prune --change-log` runs |
| `JOB_STATUS_RETENTION` | `604800` | Seconds a finished job's status can be read (7 days) |
| `JOB_VISIBILITY_MARGIN` | `30` | Seconds after a job's time limit before it is handed out again (at least 20) |
| `JOB_PAYLOAD_MAX_BYTES` | `1048576` | Largest a job's inputs may be as JSON (1 MiB, at least 1024); larger is refused at `dispatch` |
| `MAIL_MAILER` | `console` | The default mailer; see [Mail](features/mail.md) for the `MAIL_*`, `MAILGUN_*`, `RESEND_KEY` and `SES_*` settings |
| `MAIL_FROM_ADDRESS` | none | The default from address |
| `MAIL_JOB_MAX_AGE` | `86400` | With `mail` and `jobs`: seconds after it was queued that a mail may still be sent; an older one is parked as `MailExpired` (at least 3600) |
| `AI_MODEL` | none | With `ai`: the default named model, a name defined in `config/ai.py`; unset, the model named `default`. See [AI](features/ai.md#configuring-configaipy) |
| `AI_USAGE_LIMIT` | none | With `ai`: the most an organization may spend on AI in a calendar month, in your own currency; `0` or unset means no limit. Every model then needs a `price`, and a store shared across processes (`database`, or `jobs` on Redis) |
| `SENTRY_DSN` | none | Send the app's errors to this Sentry project; see [Error reporting](deployment/error-reporting.md), also for `SENTRY_ENVIRONMENT` and `SENTRY_RELEASE` |
| `ERROR_REPORTERS` | `sentry` | Where errors are sent: `sentry` (off until `SENTRY_DSN` is set), `otel` (OpenTelemetry), `memory` (for tests) or your own reporter. `[]`: nowhere |
| `ERROR_REPORTS_INCLUDE` | none | What error events hold besides the private defaults: `exception_messages`, `log_arguments`, `source_lines`, `actor_ids`, `server_name` |
| `ERROR_REPORTS_WINDOW` | `60` | Seconds in which errors from one line of code are sent once (`0`: every one) |
| `ERROR_REPORTS_LOGGERS` | none | Your own loggers whose message templates may be sent |
| `APP_URL` | `http://127.0.0.1:8000` | Where the app is reached; local storage links point here. Its origin is the only one `/mcp` accepts, and one the cross-site guard trusts. With `oauth` it is the issuer: a public https origin with no path |
| `STORAGE_DISK` | `local` | The default disk; see [Storage](features/storage.md) for `STORAGE_ROOT` and the `SPACES_*` settings |
| `STORAGE_ALLOW_HTTP_ENDPOINT` | `false` | Development only: allow a plain-http S3 endpoint to a host other than this machine, such as `http://s3:8333` in Docker Compose. Needs `DEBUG=true`; with `DEBUG` off the app refuses to start. See [a server in a Compose network](features/storage.md#a-server-in-a-compose-network) |
| `SPACES_PUBLIC_ENDPOINT` | none | The address S3 links are signed for when a browser reaches the server differently from the app (`http://localhost:8333`). Unset, links use `SPACES_ENDPOINT` |
| `UPLOAD_MAX_BYTES` | `10485760` | The largest file an upload link may allow (10 MB): the ceiling of `upload_link(max_bytes=...)` |
| `REQUEST_MAX_BYTES` | `1048576` | The largest request body on any route but an upload route (1 MiB): REST, GraphQL, `/mcp` and any route a module adds. Over it is `413 too_large`, refused on its `Content-Length` before a byte is read, or the moment a streamed body passes it. Must be above zero (checked at startup) |
| `REQUEST_MAX_JSON_DEPTH` | `64` | The deepest JSON any door accepts, in arrays and objects counted from the body's or message's root: a REST JSON body or multipart field, a GraphQL HTTP body (its `variables` included), a `/realtime` or `/graphql` WebSocket message, an `/mcp` body. Deeper is refused as malformed input before it is decoded: `422 validation_error` over REST, `400 bad_request` over GraphQL, `bad_request` or close `4400` on a WebSocket, JSON-RPC `-32700` on `/mcp`. 1 to 200 (checked at startup) |
| `REQUEST_UPLOAD_MAX_BYTES` | `10485760` | The largest multipart request body on a REST route whose action takes an `Upload`, and the largest multipart GraphQL request (10 MB). A JSON body keeps `REQUEST_MAX_BYTES`, even on those routes. Over it is `413 too_large`; see [Uploads in actions](features/storage.md#uploads-in-actions). Must be at least `REQUEST_MAX_BYTES` (checked at startup) |
| `UPLOAD_REFERENCE_LIFETIME` | `86400` | Seconds an upload reference stays valid (24 hours), from `60` to `604800` (7 days); never shorter than its link's own lifetime |
| `GRAPHQL_MAX_DEPTH` | `10` | Deepest selection nesting a GraphQL query may have |
| `GRAPHQL_MAX_ROOT_FIELDS` | `20` | Most root fields (aliases and root fragments included) in one GraphQL operation |
| `GRAPHQL_MAX_DOCUMENT_BYTES` | `65536` | Largest GraphQL document (UTF-8 bytes of the `query` string) one HTTP request may carry; over it is refused before parsing (`bad_request`) |
| `GRAPHQL_MAX_DOCUMENT_LINES` | `5000` | Most lines in one GraphQL document, on HTTP and the WebSocket; over it is refused before parsing (`bad_request`) |
| `GRAPHQL_MAX_TOKENS` | `1000` | Most tokens in one GraphQL document, on HTTP and the WebSocket; parsing stops at the first one over (`bad_request`) |
| `GRAPHQL_MAX_SELECTIONS` | `600` | Most selections (fields, fragment spreads, inline fragments) in one GraphQL document once its fragments are expanded, each operation and fragment definition counting four more; over it is refused before validation (`bad_request`) |
| `GRAPHQL_MAX_OVERLAPS` | `1000` | Most pairs of overlapping selections (two fields with one response name, two fragment spreads, or a field and a fragment spread, at one place) in one GraphQL document; over it is refused before validation (`bad_request`) |
| `GRAPHQL_MAX_RELATION_LOADS` | `2000` | Most relation fields one GraphQL request may resolve (batching does not change the count) |
| `GRAPHQL_MAX_CONNECTIONS` | `1` | Most database connections one GraphQL request holds at once; root fields and relation loads past it wait their turn. At most `DATABASE_POOL_SIZE` + `DATABASE_MAX_OVERFLOW`; keep it below, or one request can hold every connection |
| `GRAPHQL_MAX_SUBSCRIPTIONS` | `20` | Most GraphQL subscriptions one WebSocket connection to `/graphql` may have running at once (with `realtime`; see [GraphQL subscriptions](features/graphql-subscriptions.md)). Past the first 20, subscribes are paced at 5 a second. Subscription delivery shares the database pool with requests: see [What it costs](features/graphql-subscriptions.md#what-it-costs) |
| `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` | `8192` | The largest document (the `query` string, in UTF-8 bytes) a GraphQL `subscribe` on `/graphql` may carry (with `realtime`); larger is answered `error` with `bad_request` before it is parsed or validated |
| `GRAPHQL_IDE` | follows `DEBUG` | Serve the GraphiQL page at `GET /graphql`. Unset or empty, it follows `DEBUG`; `true` or `false` overrides it. Queries are never served over `GET` either way |

### Reading settings in your code

Use `get_settings()`. It returns the same settings the app uses, from the environment and `.env`
together:

```python
from bast.settings import get_settings

settings = get_settings()
settings.access_token_ttl          # 900
settings.app_key.get_secret_value() if settings.app_key else None
```

Do not read settings with `os.environ`: it does not see values that come from `.env`. Secret
settings (`APP_KEY`, `REDIS_URL`, `MAIL_PASSWORD`, `MAILGUN_SECRET`, `RESEND_KEY`, `SES_SECRET` and
`SPACES_SECRET`) are `SecretStr` values, so they never show up in logs or tracebacks by accident.
Call `.get_secret_value()` only where the real value is needed.

`DATABASE_URL` is the exception: it usually holds a password but is a plain string, so nothing
masks it. Never log or print it (or `get_settings()` as a whole). Keep it in the environment or
your platform's secret store, and give the app a database user with only the rights it needs.

Bast reads only its own settings: the ones above, plus the mail and storage ones in the pages
they link to. It ignores other names in `.env`, so your app's own settings (an API key for a
payment provider, say) can live there too. Read those with your own
pydantic-settings class or `python-dotenv`.

### `APP_KEY`

`panther new` writes a random `APP_KEY` into `.env`. It must be at least 32 bytes, and it must stay
the same across restarts and across every process of one app (servers, workers, the scheduler).
It signs:

- access tokens
- local-disk download and upload links (`storage`)
- queued jobs (`jobs`)

To write a new one:

```sh
panther generate:key          # only if APP_KEY is empty
panther generate:key --force  # replace an existing key
```

Replacing the key like this keeps no copy of the old one, so everything it signed is refused: access
tokens at their next use, old links, and queued jobs. It does **not** sign anyone out. Refresh tokens
are not signed with `APP_KEY`, so each client refreshes and carries on. Bast has no switch that ends
every user's sessions at once; a password reset signs one user out everywhere (see
[`auth`](features/auth.md)).

To change the key without that, use `panther key:rotate`: see [Rotating
`APP_KEY`](deployment/configuration.md#rotating-app_key).

## Databases

The scheme at the front of `DATABASE_URL` picks the database and its async driver. The driver is
an extra you install alongside Bast:

| Database | `DATABASE_URL` | Install |
|---|---|---|
| SQLite | `sqlite+aiosqlite:///app.db` | `pip install 'Bast[sqlite]'` |
| PostgreSQL | `postgresql+asyncpg://user:password@host/dbname` | `pip install 'Bast[postgres]'` |
| MySQL | `mysql+asyncmy://user:password@host/dbname?charset=utf8mb4` | `pip install 'Bast[mysql]'` |
| MariaDB | `mariadb+asyncmy://user:password@host/dbname?charset=utf8mb4` | `pip install 'Bast[mysql]'` |
| SQL Server | `mssql+aioodbc://user:password@host:1433/dbname?driver=ODBC+Driver+18+for+SQL+Server` | `pip install 'Bast[mssql]'` and Microsoft's ODBC Driver 18 |
| Oracle (best-effort) | `oracle+oracledb://user:password@host:1521/?service_name=NAME` | `pip install 'Bast[oracle]'` |

While Bast 2 is a pre-release, add the version you use: `pip install 'Bast[postgres]==2.0.0a1'`. In a
checkout of Bast, the extra goes on the editable install instead: `pip install -e ".[postgres]"`.

SQLite is fine for development and small single-server apps. PostgreSQL, MySQL 8.0.24+, MariaDB
10.6+ and SQL Server 2017+ are supported for production. A user name or password that contains `@`,
`/`, `?`, `#` or other URL-special characters must be percent-encoded (`urllib.parse.quote_plus` does
all of them), and so must an `@` in a query value: write it as `%40`. Per-database notes, such as SQL
Server's snapshot-isolation requirement and MySQL's `utf8mb4`, are in
[Database notes](features/database.md#database-notes).

On PostgreSQL and SQL Server, set `DATABASE_LOCK_TIMEOUT`. Those two databases let a statement
wait for a lock for ever, so one stuck transaction can hang every request behind it. Until you set
it, the app logs this at start-up (the walkthrough uses SQLite, so you will not see it there):

```text
WARNING bast.database: DATABASE_LOCK_TIMEOUT is not set: on PostgreSQL a statement waits for a lock with no limit, so a stuck transaction can hang requests. Set it (in seconds) to bound lock waits
```

The app still starts. A few seconds suits most apps: `DATABASE_LOCK_TIMEOUT=5`. A statement that
waits longer than that fails, and the caller gets `503 busy` with `Retry-After: 1`. MySQL, MariaDB
and SQLite have their own defaults, so they print no warning. See [Connection
settings](features/database.md#connection-settings) for what the setting does on each database.

## Other configuration files

Some features read a second file from `config/`, next to `app.py`. Each is plain Python that
defines one name. Read settings in them with `get_settings()`, never `os.environ`.

| File | Defines | Feature | Full reference |
|---|---|---|---|
| `config/mail.py` | `mailers`: named mailers (SMTP, Mailgun, Resend, SES, failover, your own) | `mail` | [Mailers](features/mail.md#mailers) |
| `config/storage.py` | `disks`: named disks (local, S3-compatible) | `storage` | [Disks](features/storage.md#disks-and-configstoragepy) |
| `config/ai.py` | `providers` and `models`: the named models, their drivers and prices; optional `timeout`, `deadline` and `retries`. Read keys with `bast.settings.env("NAME")` | `ai` | [Configuring](features/ai.md#configuring-configaipy) |
| `config/schedule.py` | `schedule`: jobs that run on a timetable | `jobs` | [Recurring jobs](features/scheduling.md#recurring-jobs) |

For example, two disks:

```python
# config/storage.py
from bast.settings import get_settings

settings = get_settings()

disks = {
    "local": {"driver": "local", "root": "storage"},
    "media": {"driver": "s3", "bucket": "my-app-media", "region": "nyc3",
              "endpoint": "https://nyc3.digitaloceanspaces.com",
              "key": settings.spaces_key, "secret": settings.spaces_secret},
}
```

Without these files, each feature uses its defaults: the console mailer, the local disk, and no
schedule.

## Configuring in code

`Bast(...)` takes optional arguments that override the files. They are mostly useful in
tests and in apps laid out as a package:

<!-- skip: next "needs a project's models, policies and actions packages" -->
```python
from bast import Bast, Settings

# features from code instead of config/app.py
app = Bast(modules=["models", "policies", "actions"], features=["database"])

# settings from code (tests); fields you do not pass are still read from the environment and .env
app = Bast(modules=[...], settings=Settings(database_url="sqlite+aiosqlite:///:memory:"))

# the doors from code instead of config/app.py: GraphQL only
app = Bast(modules=[...], features=["database"], doors=["graphql"])

# a config package somewhere other than ./config (an app inside a package)
app = Bast(modules=["myshop.models", ...], config_package="myshop.config")
```

An app given `features=[...]` reads no `config/` package at all, unless you also pass
`config_package`.

An in-memory SQLite database (`:memory:`) lives in one connection. A statement cancelled while it runs, by a
deadline for example, closes its connection, and the whole database goes with it: the next query finds no
tables. For a test that cancels work, use a file, such as `sqlite+aiosqlite:///./test.db`.

## Start-up errors

When a check fails, `panther run` exits with an error. The real output starts with a `Usage:` line
and a `Try '... --help'` line; the pages leave those out. These are the errors you are most likely to
see, and the fix for each:

| Message (abridged) | Fix |
|---|---|
| `'auth' needs 'database': add it to features in config/app.py` | Add the named feature. `organizations` needs `auth`; `audit` needs `database` |
| `Unknown feature 'x': the features are database, auth, ...` | Fix the spelling in `features` |
| `features must be a list of feature names` | Use a list of strings: `["database"]`, not `"database"` |
| `DATABASE_URL is not set: the 'database' feature needs it` | Set `DATABASE_URL` in `.env` or the environment |
| `'database' needs: pip install 'Bast[sqlite]' (DATABASE_URL uses aiosqlite)` | Install the driver the URL names |
| `DATABASE_URL: '...' is synchronous, and Bast needs an async driver` | Use the async scheme from [Databases](#databases), e.g. `sqlite+aiosqlite://` |
| `DATABASE_URL names a charset other than utf8mb4` | On MySQL/MariaDB use `charset=utf8mb4`, or leave it out |
| `APP_KEY is not set: it signs access tokens` | `panther generate:key` |
| `APP_KEY must be at least 32 bytes long` | If the line is empty (`APP_KEY=`), `panther generate:key`. If it holds a short key, `panther generate:key --force` |
| `'auth' needs: pip install 'Bast[auth]'` | Install the extra it names (each feature names its own) |
| `'jobs' needs REDIS_URL (or QUEUE_DRIVER=memory)` | Set `REDIS_URL`, or use the memory queue for development |
| `'rate_limits' needs REDIS_URL (or RATE_LIMIT_STORE=memory)` | Set `REDIS_URL`, or use the memory store for development |
| `'cache' needs REDIS_URL (or CACHE_STORE=memory)` | Set `REDIS_URL`, or use the memory store for development |
| `'mail' with 'jobs' needs APP_KEY: queued mail is signed and encrypted with it` | `panther generate:key` |
| `'mail' with 'jobs' needs an APP_KEY of at least 32 bytes` | `panther generate:key --force` |
| `'mail' with 'jobs' needs: pip install 'Bast[jobs]'` | Install the extra: queued mail is encrypted with `cryptography` |
| `<Model> needs the 'database' feature` | A model exists but `database` is off: add it |
| `config/app.py: unknown door 'x' (the doors are rest, graphql)` | `doors` names only `rest` and `graphql`; `mcp`, `storage` and `realtime` are features, and `/health` is always served |
| `Unregistered policies: ...` | Register each named policy; see [Policies](policies.md) |

Three warnings do not stop the app:

- `No config/app.py found (searched ... and sys.path): every feature is off` means the app was
  started from the wrong directory, so it found no feature list and runs with every feature off.
  Start it from the project directory.

- `DATABASE_URL is set but the 'database' feature is off: nothing will use it` means the URL is
  ignored. Either add `database` or remove the URL.
- `DATABASE_LOCK_TIMEOUT is not set: on PostgreSQL ...` (or SQL Server) means lock waits have no
  limit. Set `DATABASE_LOCK_TIMEOUT`; see [Databases](#databases).

## The notes app so far

```text
notes/
├── app.py
├── config/app.py      features: list[str] = ["database", "auth"]
├── .env               DATABASE_URL=sqlite+aiosqlite:///notes.db (plus the generated APP_KEY)
├── actions/ping.py    policy = "public"
├── migrations/        the initial migration: auth's tables
└── notes.db
```

Ada is registered, and `$TOKEN` and `$AUTH` hold her access token.

**Next:** [Models](models.md) gives the notes app its tables.
