# Settings

Bast reads its settings from environment variables and a `.env` file. This page lists every one. The class
is [`bast.settings.Settings`](https://github.com/moluwole/Bast/blob/main/src/bast/settings.py). To use the
settings in your own code, call `bast.settings.get_settings()`.

## How settings are loaded

- Each field of `Settings` is one environment variable: the field name in capitals (`database_url` is
  `DATABASE_URL`). Names are not case-sensitive.
- A `.env` file in the **working directory** of the process is read as the fallback. It is looked for
  relative to where you start the command, not where `app.py` is.
- **Real environment variables win over `.env`.**
- Variables Bast does not know are ignored, in the environment and in `.env`. `Settings` takes no custom
  fields. Read your own variables yourself.
- Every setting is optional in `Settings`. Each feature checks the ones it needs when the app is built, and
  refuses to start with a message naming what is missing ([build](../architecture/build.md#feature-resolution)).
- **A blank value means the default.** A variable that is empty or only whitespace, in the environment or in
  `.env`, gives the setting's default. So a platform that passes a declared but unset variable as an empty string
  (Coolify, docker-compose) gets the default. A blank real variable still hides `.env`'s value, as any real
  variable does. For a list, write `[]` to mean an empty one. Values given in code (`Settings(...)`) are kept as
  given.
- A value that cannot be parsed or breaks a limit below is a `ConfigurationError` when `Settings` is created. It
  names each refused variable and the rule it broke, never the value, and has no exception chained to it, so no
  traceback, log line or error tracker shows a value from the environment or `.env` (a `.env` that is not UTF-8
  is refused the same way): `Invalid settings (values withheld): DEBUG: Input should
  be a valid boolean, unable to interpret input`.
- `REDIS_URL` is read as redis-py reads it when the settings are created (when redis is installed), so a URL it
  cannot read is refused then, by name. A URL with an `@` after the host is refused even without redis: write an
  `@` in the password, a path or an option value as `%40`.
- A refusal shows Bast's own rule for each setting, or pydantic's type or range message (`Input should be a valid
  integer`). Any other message (a validator in your own `Settings` subclass, a library's error, a pydantic message
  that repeats part of the input) may quote the value, so it reads `is not a valid value`.
- `SecretStr` settings hold secrets. Their value is hidden in logs and `repr`.
- Booleans accept the usual forms (`true`, `false`, `1`, `0`, `yes`, `no`, `on`, `off`).
- Files in `config/` (`mail.py`, `storage.py`, `schedule.py`) see the settings through `get_settings()`. A
  config file that reads `os.environ` sees only real environment variables, not `.env`.
- Pass your own `Settings(...)` to `Bast(settings=...)` to set values in code, such as in tests.

## `APP_MODULE`

`APP_MODULE` is not a `Settings` field. The `panther` command reads it to find the app: `module:attr`, where
`attr` is a `Bast` instance or a zero-argument factory that returns one. The default is `app:app`. The
`--app` option overrides it. See the [CLI](../cli/index.md).

## `BAST_HEARTBEAT_FILE`

`BAST_HEARTBEAT_FILE` is not a `Settings` field either. `panther worker` and `panther scheduler` read it as
the default of `--heartbeat`: a file they touch every 10 seconds, for `panther health --heartbeat`. Unset,
nothing is written. See [`worker`](../cli/commands.md#worker) and
[`health`](../cli/commands.md#health).

## Core and security

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `APP_NAME` | text | `Bast` | [error reporting](../deployment/error-reporting.md) | The app's name: the `service` of each error event |
| `APP_KEY` | secret text | none | `auth`, `jobs`, `mail`, `storage` | The root secret. At least 32 bytes. Signs access tokens, signs queued jobs, encrypts queued mail, signs local storage links. `panther generate:key` writes a new one into `./.env`. To change it, see [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key) |
| `APP_KEY_NEXT` | secret text | none | `auth`, `jobs`, `mail`, `storage` | One staged key, at least 32 bytes, not the same as any other key. Only verifies and decrypts; it signs nothing until promoted to `APP_KEY`. Needs `APP_KEY`. `panther key:rotate --stage` writes it |
| `APP_KEY_PREVIOUS` | secret text | none | `auth`, `jobs`, `mail`, `storage` | Retired keys, comma-separated, most recent first, each at least 32 bytes and listed once. Only verify and decrypt. Needs `APP_KEY`. `panther key:rotate` fills it. Remove a key yourself once nothing it signed is still needed |
| `DEBUG` | true or false | `false` | GraphQL | Local development. Turns on the GraphiQL playground at `GET /graphql` unless `GRAPHQL_IDE` says otherwise, and GraphQL's "Did you mean" suggestions in errors for unknown names (off, they are not computed: each compares the name with every name of its type, and they name the schema's fields). `panther new` sets it to `true` in the project's `.env` (not in `.env.example`). Keep it off in production |
| `APP_ENV` | text | `production` | `auth` | Where the app runs: `local` (a developer's machine), `test` (a test suite), or anything else (`production`, `staging`, ...). Read trimmed and in lower case; unset or empty, it is `production`. Only `local` and `test` skip the [sign-in protections check](../features/auth.md#in-production-the-sign-in-protections). `panther new` sets it to `local` in the project's `.env` (not in `.env.example`); the testing plugin sets `test`. Never deploy either |
| `TRUSTED_PROXIES` | comma-separated addresses or CIDR ranges | empty | every app | Reverse proxies whose forwarded header (`TRUSTED_PROXY_HEADER`) Bast believes when it works out the client address: `ctx.client_address`, the `audit` log's `client_address` and what `rate_limits` counts. Empty: the socket peer is the client |
| `TRUSTED_PROXY_HEADER` | `x-forwarded-for` or `forwarded` | `x-forwarded-for` | every app | The one header the trusted proxies write the client's address in. `forwarded` is the standard [RFC 7239](https://www.rfc-editor.org/rfc/rfc7239) header. Only this header is read; the other is ignored, because a client can send it too |
| `APP_URL` | text | `http://127.0.0.1:8000` | every app | Where the app is reached. Local disks' download and upload links point here (`storage`). Its origin is the only `Origin` the AI tool door accepts (`mcp`), and one the [cross-site guard](../how-to/csrf.md) trusts (every app, unless `CSRF_PROTECTION=false`). With `oauth` it is the OAuth issuer and must be the public https URL with no path. The test client sends requests to its scheme and host. An absolute `http` or `https` URL with a host and no query or fragment |

## Database

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `DATABASE_URL` | text | none | `database` | The database. Required with `database` on. See [Database](../features/database.md) for the schemes. Set but with `database` off: Bast warns that nothing uses it |
| `DATABASE_POOL_SIZE` | integer, at least 1 | `5` | `database` | Connections each server database's pool keeps open. SQLite keeps its own pool |
| `DATABASE_MAX_OVERFLOW` | integer, at least 0 | `10` | `database` | Extra connections the pool may open under load |
| `DATABASE_POOL_RECYCLE` | integer, at least -1 | `1800` | `database` | Seconds after which a pooled connection is replaced. `-1` for never |
| `DATABASE_POOL_TIMEOUT` | number above 0 | `30` | `database` | Seconds a request waits for a pooled connection before it fails |
| `DATABASE_POOL_PRE_PING` | true or false | `true` | `database` | Test a pooled connection before use, and replace it if the server dropped it |
| `DATABASE_LOCK_TIMEOUT` | number above 0, at most 2147483 | none | `database` | Seconds a statement may wait on a lock before it fails with `Busy` (`503`). Unset: the database's own default, and SQL Server then waits forever. MySQL and MariaDB round up to whole seconds. Bast warns at start-up when unset on PostgreSQL or SQL Server |

## Auth and organizations

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `ACCESS_TOKEN_TTL` | integer (seconds) | `900` | `auth` | Lifetime of an access token |
| `REFRESH_TOKEN_TTL` | integer (seconds) | `2592000` | `auth` | Lifetime of a refresh token (30 days) |
| `SESSION_MAX_AGE` | integer (seconds), at least 60 | unset | `auth` | How long a token sign-in (`login` without `remember`, `register`) may last however often its refresh token is rotated. Unset: no cap, refused at start-up outside `APP_ENV=local` and `test` unless `AUTH_PROTECTIONS_OFF` names it. The cookie sign-in keeps `SESSION_ABSOLUTE_TIMEOUT` |
| `REMEMBER_SESSION_MAX_AGE` | integer (seconds), at least 60 | unset | `auth` | How long a sign-in with `remember` may last: `login(remember=true)`'s tokens, and the cookie sign-in's persistent cookie and session. Unset: `SESSION_MAX_AGE` for tokens (so `remember` never lifts a cap), `SESSION_ABSOLUTE_TIMEOUT` for the cookie |
| `LOGIN_LOCKOUT_ATTEMPTS` | integer, at least 0 | `0` | `auth` with `rate_limits` | Password attempts per subject in `LOGIN_LOCKOUT_WINDOW` before a [lockout](../features/auth.md#lockout); 0 for none, refused at start-up outside `APP_ENV=local` and `test` unless `AUTH_PROTECTIONS_OFF` names it. Without `rate_limits`, anything but 0 is refused at start-up |
| `LOGIN_LOCKOUT_WINDOW` | integer (seconds), at least 1 | `900` | `auth` with `rate_limits` | The window the attempts are counted in, from a subject's first attempt |
| `LOGIN_LOCKOUT_DURATION` | integer (seconds), at least 1 | `900` | `auth` with `rate_limits` | How long a locked-out subject is refused |
| `LOGIN_LOCKOUT_BY` | `email_and_address` or `email` | `email_and_address` | `auth` with `rate_limits` | What is counted: the email and the client address, with an email-only ceiling of four times the attempts; or the email alone |
| `EMAIL_VERIFICATION` | `off`, `optional` or `required` | `off` | `auth` with `mail` | Whether registering verifies the address. `optional` mails a link and blocks nothing; `required` also returns no tokens and refuses login and refresh until verified. Anything but `off` without `mail` is refused at start-up, and `off` is refused outside `APP_ENV=local` and `test` unless `AUTH_PROTECTIONS_OFF` names it |
| `REGISTER_ORGANIZATION` | `required` or `off` | `required` | `auth` with `organizations` | What `register` does: `required` serves `Register`, which takes `organization_name` and creates the organization and its owner membership; `off` serves the user-only `RegisterWithoutOrganizations` under the same name, path and GraphQL field ([sign-up without an organization](../features/auth.md#sign-up-without-an-organization)). No effect without `organizations` |
| `AUTH_PROTECTIONS_OFF` | comma-separated names | empty | `auth` | The [sign-in protections](../features/auth.md#in-production-the-sign-in-protections) the app leaves off on purpose outside `APP_ENV=local` and `test`: any of `EMAIL_VERIFICATION`, `LOGIN_LOCKOUT_ATTEMPTS`, `SESSION_MAX_AGE`, spelled exactly so (anything else is refused). Each is required only while the app serves an action it guards (`register`; a password check; `refresh` with `login` or `register`), and each one left off that guards one is logged at start-up |
| `EMAIL_VERIFICATION_URL` | text | unset | `auth` with `mail` | The link mailed to verify an address. Must contain `{token}` exactly once and be an absolute `https` URL (plain `http` only to `localhost`, `127.0.0.1` or `[::1]`); an empty value reads as unset. Unset: the mail carries the bare token |
| `EMAIL_VERIFICATION_TTL` | integer (seconds), at least 60 | `86400` | `auth` with `mail` | Lifetime of a verification link |
| `MCP_TOKEN_DEFAULT_TTL_DAYS` | integer (days), 1 to 3650 | `90` | `mcp` with `auth` | Lifetime of a [personal MCP token](../features/mcp-tokens.md) created without `expires_in_days`. Every token expires |
| `MCP_TOKEN_MAX_PER_USER` | integer, 1 to 1000 | `25` | `mcp` with `auth` | Live (unexpired) [personal MCP tokens](../features/mcp-tokens.md#the-cap-on-live-tokens) one user may hold, per organization when there are any. At the cap, creating another is a `422` until one is revoked |
| `OAUTH_CONNECTIONS_MAX_PER_USER` | integer, 1 to 1000 | `25` | `oauth` | Live [OAuth connections](../features/mcp-oauth.md#the-cap-on-connections) one user may hold, per organization when there are any. At the cap, approving another client is a `422` until one is disconnected |
| `OAUTH_CONSENT_URL` | URL | none | `oauth` | The consent page of your front end, where a person approves an MCP client. Required with `oauth`; https, or http to this machine. See [OAuth sign-in](../features/mcp-oauth.md) |
| `INVITATION_LIFETIME` | integer (seconds), 3600 to 2592000 | `604800` | `organizations` | How long an [invitation](../features/organizations.md#delivery-resend-and-cancel) lasts (seven days), from when its lifetime starts. A resend restarts it |
| `INVITATION_EXPIRY_STARTS` | `queued` or `sent` | `queued` | `organizations` | When an invitation's lifetime starts: `queued`, when its mail is handed over; `sent`, when the provider accepts it (until then it cannot be accepted) |
| `INVITATION_MAILS_PER_ADDRESS_PER_DAY` | integer, at least 0 | `5` | `organizations` | Invitation mails one organization may send one address in a rolling 24 hours; 0 for none. Needs `rate_limits` (skipped with a warning without it) |
| `INVITATION_MAILS_PER_ORGANIZATION_PER_DAY` | integer, at least 0 | `0` | `organizations` | Invitation mails one organization may send in a rolling 24 hours; 0 for none. Needs `rate_limits` (start-up refused without it) |
| `INVITATION_RESEND_COOLDOWN` | integer (seconds), at least 0 | `60` | `organizations` | Seconds after a delivery before the invitation can be resent; sooner is a `503` with `Retry-After` |
| `INVITATION_RECEIPT_TIMEOUT` | integer (seconds), at least 60 | unset | `organizations` | Seconds after a delivery before an invitation whose mail receipt has not come back lists as `failed` (`stale`). Unset: `MAIL_JOB_MAX_AGE` plus 600 with `jobs`, 3600 without |
| `ORGANIZATION_OWNERS` | `one` or `many` | `many` | `organizations` | How many owners an organization may have: `many`, any number; `one`, at most one, kept by a unique index on memberships and refused as `owner_taken`. It shapes the schema: make a migration after changing it ([one owner per organization](../features/organizations.md#one-owner-per-organization)) |
| `ORGANIZATION_HEADER` | text | `X-Organization` | `organizations` (and every app) | The request header that names the organization. On an app without `organizations`, sending it is a `422` |

## API

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `DEFAULT_PAGE_SIZE` | integer | `25` | Kernel (lists) | Page size when `first` (a cursor list) or `page_size` (a numbered list) is not given; for a numbered list, never more than `MAX_PAGE_SIZE` |
| `MAX_PAGE_SIZE` | integer | `100` | Kernel (lists, GraphQL relations) | The largest page. A larger `first` is capped; a larger `page_size` (a numbered list, `Meta.pagination = "offset"`) is refused with `422 validation_error` (`above_maximum`). A GraphQL has-many relation returns at most this many records |
| `DELETE_MODE` | `soft` or `hard` | `hard` (`DEFAULT_DELETE_MODE`) | Kernel (models with `SoftDelete`) | What `delete()` does to a `SoftDelete` model, the built-in `User`, `Organization` and `Membership` included, and so what every door's generated delete and `remove_member` do: `hard` removes it, `soft` marks the row deleted. Hard by default, so existing apps keep today's behaviour; set `DELETE_MODE=soft` to make plain deletes soft on opted-in models. A model without the mixin always hard-deletes. `soft_delete()`, `restore()` and `force_delete()` work under either. Read when `delete()` runs. See [Soft delete and stamps](../how-to/soft-delete-and-stamps.md) |
| `ERROR_CODES` | JSON object of text to text | `{}` | every app | The code clients see for each of Bast's own error codes: `{"validation_error":"BAD_USER_INPUT"}`. Keys must be Bast's codes (see [Errors](errors.md#renaming-basts-codes-error_codes)); an unknown key stops the app at start-up. Values are 1 to 64 characters: a letter, then letters, digits and `_ . : -`. Codes of your own are never mapped. Statuses, messages and audit entries do not change. In the environment, give it as JSON: `ERROR_CODES='{"forbidden":"FORBIDDEN"}'` |
| `GRAPHQL_MAX_DEPTH` | integer | `10` | GraphQL | Deepest selection nesting. Deeper queries are refused before they run |
| `GRAPHQL_MAX_ROOT_FIELDS` | integer | `20` | GraphQL | Most root fields (aliases and fragments counted) in one operation; a larger operation is refused before it runs, as `bad_request` |
| `GRAPHQL_MAX_DOCUMENT_BYTES` | integer, at least 1 | `65536` | GraphQL (HTTP) | The largest document (the `query` string, counted in UTF-8 bytes) one HTTP request to `/graphql` may carry; variables are not counted. A larger one is answered `bad_request` before it is parsed. A subscribe has its own cap, `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` |
| `GRAPHQL_MAX_DOCUMENT_LINES` | integer, at least 1 | `5000` | GraphQL (HTTP and subscriptions) | Most lines in one document, blank ones and those inside a block string included: `\n`, `\r` and `\r\n` each end one. A document of more is answered `bad_request` before it is parsed, because line breaks in a block string take longer to parse than text does. Checked after the cap on bytes, so a value above that cap never refuses anything. Send a long text as a variable, whose lines are not counted |
| `GRAPHQL_MAX_TOKENS` | integer, at least 1 | `1000` | GraphQL (HTTP and subscriptions) | Most tokens (names, punctuation, values and comments; a string or a comment is one token however long, commas and whitespace are none) in one document. Parsing stops at the first one over, and the request or `subscribe` is answered `bad_request` |
| `GRAPHQL_MAX_SELECTIONS` | integer, at least 1 | `600` | GraphQL (HTTP and subscriptions) | Most selections (fields, fragment spreads and inline fragments) in one document once its fragments are expanded: every operation and fragment definition, a fragment counted again wherever it is spread, and each definition counting four more (at most 120 definitions at the default, each with one selection). Over it, the document is answered `bad_request` before it is validated. GraphiQL's introspection query uses about 500 of the 600 |
| `GRAPHQL_MAX_OVERLAPS` | integer, at least 0 | `1000` | GraphQL (HTTP and subscriptions) | Most pairs of overlapping selections in one document: two fields with one response name, two fragment spreads, or a field and a fragment spread, at one place in the response once fragments are expanded (one selection holds at most 25 spreads of one-field fragments at the default). Validation compares them pair by pair on the event loop, so their number, not the document's size, sets how long it takes. Over it, the document is answered `bad_request` before it is validated (see [the GraphQL door's limits](../architecture/doors.md#limits)) |
| `GRAPHQL_MAX_RELATION_LOADS` | integer | `2000` | GraphQL | Most relation fields one request may load. Past it, further ones are `null` with a `bad_request` error |
| `GRAPHQL_MAX_CONNECTIONS` | integer, at least 1 and at most `DATABASE_POOL_SIZE` + `DATABASE_MAX_OVERFLOW` | `1` | GraphQL | Most database connections one request holds at once. Root fields and relation loads past it wait their turn inside the request; none is refused. A larger value is refused when settings load; keep it below the pool, or one request can hold every connection |
| `GRAPHQL_MAX_SUBSCRIPTIONS` | integer, at least 1 | `20` | GraphQL subscriptions (`realtime`) | Most [GraphQL subscriptions](../features/graphql-subscriptions.md) one WebSocket connection to `/graphql` may have running at once; one more is answered `error` with `bad_request`. The subscribe pace (a burst of 20, then 5 a second) still applies, so a value above 20 is reached at 5 subscribes a second after the first 20. `GRAPHQL_MAX_DEPTH` applies to each subscription's document and `GRAPHQL_MAX_RELATION_LOADS` to each event |
| `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` | integer, at least 1 | `8192` | GraphQL subscriptions (`realtime`) | The largest document (the `query` string, counted in UTF-8 bytes) one WebSocket `subscribe` to `/graphql` may carry. A larger one is answered `error` with `bad_request` before it is parsed or validated, both of which run on the event loop. Whichever of it and `REALTIME_MAX_MESSAGE_BYTES` is smaller applies. It bounds size; `GRAPHQL_MAX_TOKENS`, `GRAPHQL_MAX_SELECTIONS` and `GRAPHQL_MAX_OVERLAPS` bound validation, on this door and on HTTP |
| `GRAPHQL_IDE` | true or false | none | GraphQL | Serve GraphiQL at `GET /graphql`. No fixed default: unset or empty, it follows `DEBUG`; `true` or `false` overrides it. Introspection is always on |

## Audit

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `AUDIT_CLIENT_ADDRESS` | `keep`, `truncate` or `drop` | `truncate` | `audit` | What the audit log and the change log keep of the caller's address: its network (IPv4 `/24`, IPv6 `/48`; a value that is no IP address is not kept), all of it, or none. What the app sees (`ctx.client_address`, rate limits) is unchanged |
| `AUDIT_USER_AGENT` | `keep` or `drop` | `keep` | `audit` | Whether the change log keeps the caller's `User-Agent` |
| `AUDIT_RETENTION_DAYS` | integer, at least 0 | `365` | `audit` | Days an audit log entry is kept, the cut-off of `panther audit:prune`; `0` for ever. Nothing is deleted until the command runs |
| `CHANGE_LOG_RETENTION_DAYS` | integer, at least 0 | `365` | `audit` | Days a change log entry is kept, the cut-off of `panther audit:prune --change-log`; `0` for ever |

## Jobs

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `QUEUE_DRIVER` | `redis` or `memory` | `redis` | `jobs` | Where work is queued. `memory` is one process, for tests and scripts |
| `REDIS_URL` | secret text | none | `jobs`, `rate_limits`, `realtime`, `cache`, `views` | The Redis (or Valkey) server. Required with `QUEUE_DRIVER=redis`; also used by `rate_limits`, `realtime`, `cache` and `views` (`SESSION_STORE=redis`). With `rate_limits`, a single Redis or Valkey server, not Cluster |
| `JOB_STATUS_RETENTION` | integer (seconds) | `604800` | `jobs` | How long a finished job's status is kept (seven days) |
| `JOB_VISIBILITY_MARGIN` | integer, at least 20 | `30` | `jobs` | Seconds added to a job's time limit before an unsettled job is delivered again |
| `JOB_PAYLOAD_MAX_BYTES` | integer, at least 1024 | `1048576` | `jobs` | The largest a job's inputs may be, as compact UTF-8 JSON (1 MiB). Larger is a `ConfigurationError` at `dispatch` and `queue_as`, and nothing is queued. A job's own `payload_max_bytes` replaces it ([the size cap](../features/jobs.md#the-size-cap-on-inputs)) |

## Mail

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `MAIL_MAILER` | text | `console` | `mail` | The default mailer. A mailer named in `config/mail.py`, or (without that file) one of `console`, `memory`, `smtp`, `mailgun`, `resend`, `ses` |
| `MAIL_FROM_ADDRESS` | text | none | `mail` | The sender. Required by every mailer except `console` and `memory` |
| `MAIL_HOST` | text | none | `smtp` | SMTP host. Required for `smtp` |
| `MAIL_PORT` | integer | `587` | `smtp` | SMTP port |
| `MAIL_USERNAME` | text | none | `smtp` | SMTP user |
| `MAIL_PASSWORD` | secret text | none | `smtp` | SMTP password |
| `MAILGUN_DOMAIN` | text | none | `mailgun` | Required for `mailgun` |
| `MAILGUN_SECRET` | secret text | none | `mailgun` | Required for `mailgun` |
| `MAILGUN_ENDPOINT` | text | `https://api.mailgun.net` | `mailgun` | The Mailgun API URL. Must be `https`, or `http` to this machine only |
| `RESEND_KEY` | secret text | none | `resend` | Required for `resend` |
| `SES_REGION` | text | none | `ses` | Required for `ses` |
| `SES_KEY` | text | none | `ses` | Access key. With `SES_SECRET`, both or neither. Neither means AWS's credential chain |
| `SES_SECRET` | secret text | none | `ses` | Secret key |
| `SES_PROFILE` | text | none | `ses` | The `~/.aws` profile used when no key is set |

## Rate limits

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `RATE_LIMIT_STORE` | `redis` or `memory` | `redis` | `rate_limits` | Where the counters are kept. `memory` counts per process: for tests, development and one worker |
| `RATE_LIMIT_FAIL` | `open` or `closed` | `open` | `rate_limits` | What a limit does when the store cannot be reached: let the call through, or refuse it. A limit's own `fail` wins; the built-in auth limits fail closed |
| `REDIS_URL` | secret text | none | `jobs`, `rate_limits`, `cache` | The Redis (or Valkey) server. Shared with `jobs` and `cache`. Required with `RATE_LIMIT_STORE=redis`. A single Redis or Valkey server, not Cluster |

See [Rate limiting](../features/rate-limiting.md). `TRUSTED_PROXIES`, under Core and security, sets which proxies are believed.

## Realtime

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `REALTIME_BROKER` | `redis` or `memory` | `redis` | `realtime` | How pushes are fanned out. `redis` reaches every process (needs `REDIS_URL`). `memory` reaches only the process that published: for tests, development and one process |
| `REALTIME_REDIS_CHANNEL` | text | `bast:realtime` | `realtime` | The Redis pub/sub channel. Apps sharing one Redis need different ones |
| `REALTIME_AUTH_TIMEOUT` | seconds | `5` | `realtime` | How long a new connection has to send its `auth` message; then closed `4408` |
| `REALTIME_IDLE_TIMEOUT` | seconds | `60` | `realtime` | How long a connection may send nothing (a `ping` counts); then closed `4408` |
| `REALTIME_MAX_MESSAGE_BYTES` | integer | `65536` | `realtime` | The largest message a client may send; larger closes the connection `1009` |
| `REALTIME_MAX_CONNECTIONS_PER_USER` | integer | `10` | `realtime` | Open connections one caller may hold, per process; anonymous ones count per client address. More closes `4429` |
| `REALTIME_MAX_PENDING_PER_ADDRESS` | integer | `10` | `realtime` | Connections one client address (an IPv6 one by its /64) may hold before sending `auth`; more are refused at the handshake (429) |
| `REALTIME_MAX_PENDING` | integer | `1000` | `realtime` | Connections one process holds before they send `auth`, from every address together; more are refused at the handshake (429) |
| `REALTIME_MAX_SUBSCRIPTIONS` | integer | `100` | `realtime` | Channels one `/realtime` connection may hold at once (GraphQL subscriptions count against `GRAPHQL_MAX_SUBSCRIPTIONS` instead) |
| `REALTIME_SEND_QUEUE` | integer | `256` | `realtime` | Messages waiting to be written to one connection; a client too slow to keep below it is closed `1013`. Also the events waiting to be run per GraphQL subscription (a waiting `updated` of one record is replaced by the next, not added); full closes `1013` |
| `REALTIME_RECHECK_INTERVAL` | seconds | `30` | `realtime` | How often a connection's credential and membership are checked again |
| `REDIS_URL` | secret text | none | `jobs`, `rate_limits`, `realtime` | Shared with `jobs` and `rate_limits`. Required with `REALTIME_BROKER=redis`. A single Redis or Valkey server, not Cluster |

See [Realtime](../features/realtime.md). The origin check reads `APP_URL` and `CORS_ALLOWED_ORIGINS`;
`TRUSTED_PROXIES` sets the address anonymous connections are counted by. [GraphQL
subscriptions](../features/graphql-subscriptions.md) at `/graphql` read every `REALTIME_*` setting above except
`REALTIME_MAX_SUBSCRIPTIONS`, and `GRAPHQL_MAX_SUBSCRIPTIONS` and `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES`.

Subscription delivery uses the app's database pool, beside requests: group re-reads, relation loads, subscribe
checks and subscription re-checks can each hold up to eight connections at once in each process, and credential
re-checks up to four (36 in a burst). Size `DATABASE_POOL_SIZE` plus `DATABASE_MAX_OVERFLOW` (15 by default)
for your requests plus that. One event may run for 5 seconds per subscription before it is ended with `busy`;
that bound is not a setting. See [What it costs](../features/graphql-subscriptions.md#what-it-costs).

## Cache

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `CACHE_STORE` | text | `redis` | `cache` | The default store. A store named in `config/cache.py`, or (without that file) `redis` (uses `REDIS_URL`, shared by every process) or `memory` (one process: for tests and development). With the file, the name must be one of its stores |
| `CACHE_PREFIX` | text | `bast:cache:` | `cache` | The start of every key the Redis store writes. A store in `config/cache.py` gets this plus its name and `:`, unless it sets its own `prefix` |
| `CACHE_MAX_VALUE_BYTES` | integer, at least 1 | `1048576` | `cache` | The largest value stored, as encoded (1 MiB). A larger one is not cached and a warning is logged |
| `CACHE_TIMEOUT` | number above 0 | `0.25` | `cache` | Seconds a Redis cache call may take before it counts as a miss. Not `nan` or `inf` |
| `CACHE_LOCK_TIMEOUT` | number above 0 | `10` | `cache` | Seconds other processes wait for one computing a missing `remember` value before they compute it themselves. Not `nan` or `inf` |
| `CACHE_MEMORY_MAX_ENTRIES` | integer, at least 1 | `10000` | `cache` | The most entries a memory store keeps; past it the least recently used go |
| `REDIS_URL` | secret text | none | `jobs`, `rate_limits`, `cache` | The Redis (or Valkey) server. Required with `CACHE_STORE=redis`, unless every Redis store in `config/cache.py` has its own `url` |

See [Cache](../features/cache.md).

## Storage

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `STORAGE_DISK` | text | `local` | `storage` | The default disk. A disk named in `config/storage.py`, or (without that file) `local` or `spaces` |
| `STORAGE_ROOT` | text | `storage` | `storage` | The `local` disk's directory without `config/storage.py`, relative to the working directory at start-up |
| `UPLOAD_MAX_BYTES` | integer above 0 | `10485760` | `storage` | The largest file an upload link allows (10 MB). Zero or less is refused at start-up |
| `SPACES_KEY` | text | none | `storage` | DigitalOcean Spaces access key, with `STORAGE_DISK=spaces` and no `config/storage.py` |
| `SPACES_SECRET` | secret text | none | `storage` | Spaces secret key |
| `SPACES_REGION` | text | none | `storage` | Spaces region, such as `nyc3`. The endpoint is `https://<region>.digitaloceanspaces.com` unless `SPACES_ENDPOINT` says otherwise |
| `SPACES_BUCKET` | text | none | `storage` | The bucket |
| `SPACES_ENDPOINT` | text | none | `storage` | A custom S3-compatible endpoint, such as MinIO |
| `SPACES_PATH_STYLE` | true or false | `false` | `storage` | Put the bucket in the URL path, not the host name. For a MinIO endpoint without a domain |
| `SPACES_PUBLIC_ENDPOINT` | text | none | `storage` | The address links are signed for, when a browser reaches the server differently from the app (`http://localhost:8333` for a server the app reaches as `http://s3:8333`). Unset, links use `SPACES_ENDPOINT`. Follows the same https rule |
| `STORAGE_ALLOW_HTTP_ENDPOINT` | true or false | `false` | `storage` | Development only: allow plain-http S3 endpoints to hosts other than this machine. Needs `DEBUG=true`: without it, start-up is refused. See [a server in a Compose network](../features/storage.md#a-server-in-a-compose-network) |

## CORS

Closed until `CORS_ALLOWED_ORIGINS` names an origin. The four list settings take a comma-separated value or
a JSON list. See [Call Bast from a browser (CORS)](../how-to/cors.md).

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `CORS_ALLOWED_ORIGINS` | list | empty | every app | The origins whose pages may read responses: an exact origin, a `https://*.example.com` pattern, or `*`. Empty means CORS is off. A malformed entry, a pattern under a shared-hosting domain (`https://*.github.io`), a non-ASCII host (use punycode), a trailing dot, a backslash or port 0 is refused at start-up. With CORS on, every response carries `Vary: Origin` |
| `CORS_ALLOWED_METHODS` | list | `GET, POST, PUT, PATCH, DELETE` | every app | The methods a preflight may ask for. Each must be a header token; `*` is refused |
| `CORS_ALLOWED_HEADERS` | list | `Authorization, Content-Type` | every app | The request headers a preflight may ask for. `ORGANIZATION_HEADER` is always allowed too. Add `X-API-Key` for a page that sends an API key. Each must be a header token; `*` is refused |
| `CORS_EXPOSED_HEADERS` | list | `Retry-After` | every app | The response headers a page may read. Each must be a header token; `*` alone exposes every response header |
| `CORS_MAX_AGE` | integer, 0 or more | `600` | every app | Seconds a browser may cache a preflight answer |

## CSRF

The cross-site guard is on by default. See [Refuse cross-site requests (CSRF)](../how-to/csrf.md).

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `CSRF_PROTECTION` | true or false | `true` | every app | Refuse state-changing requests to `/api`, `/api/…`, `/graphql` and (with `storage`) `/storage/…` that a browser marks as sent from another origin (a sibling subdomain included), unless they carry a bearer token (`Authorization: Bearer`) or an API key (`X-API-Key`), and the app has a caller step to check it, or come from a trusted origin. `false` installs no guard |
| `CSRF_TRUSTED_ORIGINS` | list | empty | every app | Extra origins whose pages may send state-changing requests without credentials, in the forms `CORS_ALLOWED_ORIGINS` takes (an exact origin or a `https://*.example.com` pattern). `APP_URL`'s origin and the exact and pattern entries of `CORS_ALLOWED_ORIGINS` are trusted already. The same entries are refused at start-up; a lone `*` is refused too (set `CSRF_PROTECTION=false` instead). Not checked while `CSRF_PROTECTION` is false |

## Views

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `VIEWS_TEMPLATES_DIR` | text | `templates` | `views` | The templates directory, relative to the working directory |
| `VIEWS_STATIC_DIR` | text | `static` | `views` | The static files directory, relative to the working directory |
| `STATIC_URL` | text | `/static` | `views` | Where static files are served: a path starting with `/`, not `/` itself |
| `VIEWS_CSP` | text | `default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'` | `views` | Every page's `Content-Security-Policy`. One line, with a `frame-ancestors` directive |
| `VIEWS_FORM_MAX_BYTES` | integer, at least 1 | `1000000` | `views` | The largest form body a page accepts; larger is a `413` page |
| `SESSION_STORE` | `database` or `redis` | `database` | `views` with `auth` | Where cookie sessions are kept. `redis` needs `REDIS_URL` |
| `SESSION_IDLE_TIMEOUT` | integer, at least 60 | `1800` | `views` with `auth` | Seconds of inactivity that end a cookie session; a remembered one ("Keep me signed in") is exempt |
| `SESSION_ABSOLUTE_TIMEOUT` | integer, at least 60 | `28800` | `views` with `auth` | Seconds after sign-in that end a session however active |
| `SIGN_IN_PATH` | text | `/sign-in` | `views` with `auth` | The sign-in page's path |

See [Pages and templates](../features/views.md) and [Cookie sign-in](../features/sign-in.md).

## AI

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `AI_MODEL` | text | none | `ai` | The default named model: a name defined in `config/ai.py`. Unset, the model named `default` is the default. A name `config/ai.py` does not define stops startup. An empty value reads as unset |
| `AI_USAGE_LIMIT` | number, zero or more | none | `ai` | The most an organization may spend on AI in a calendar month (UTC), in your own currency; the default for every organization. `0` or unset: no limit. Every model needs a `price` when it is set, and it needs `database` or `jobs` on Redis (a store shared by every process). An empty value reads as unset |

Keys for providers are not settings: read them in `config/ai.py` with `bast.settings.env("NAME")`. See [AI](../features/ai.md).

## Observability

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `LOG_EXCEPTION_MESSAGES` | true or false | `false` | `bast.logging` (no feature) | Whether `JsonFormatter` and `TextFormatter` write an exception's message. Off, a logged traceback has each exception's class and frames (file, line, function) and never its message, notes or source lines. A formatter's own `exception_messages=` wins. See [Exception messages](../deployment/observability.md#exception-messages) |
| `READY_TIMEOUT` | number above 0 | `2` | `observability` | Seconds `GET /ready` waits for each dependency check (database, Redis) before it answers `503`. `0`, a negative number, `nan` and `inf` are refused at start-up, for every app, with or without the feature |

## Error reporting

| Variable | Type | Default | Used by | Description |
|---|---|---|---|---|
| `ERROR_REPORTERS` | comma-separated | `sentry` | [error reporting](../deployment/error-reporting.md) (no feature) | Where errors are sent: `sentry`, `otel` (needs the `otel` extra and an OpenTelemetry SDK), `memory` (for tests) or a name given to `register_error_reporter`. `[]`: nowhere. An unknown name stops the app at start-up |
| `ERROR_REPORTS_INCLUDE` | comma-separated | none | error reporting | What error events hold besides the defaults: `exception_messages`, `log_arguments`, `source_lines`, `actor_ids`, `server_name`. Each may be personal data. Any other name stops the app at start-up. See [What an event holds](../deployment/error-reporting.md#what-an-event-holds) |
| `ERROR_REPORTS_LOGGERS` | comma-separated | none | error reporting | Your own loggers, each with those under it, whose message templates may be sent. See [Your own log messages](../deployment/error-reporting.md#your-own-log-messages) |
| `ERROR_REPORTS_WINDOW` | number, at least 0 | `60` | error reporting | Seconds in which errors from one line of code are sent once; the next event says how many were held back. `0` sends every one |
| `SENTRY_DSN` | secret text | none | the `sentry` reporter | The project to send errors to. Unset or blank, nothing is sent. Needs the `sentry` extra |
| `SENTRY_ENVIRONMENT` | text | `APP_ENV` | error reporting, every reporter | The environment named in each event |
| `SENTRY_RELEASE` | text | none | error reporting, every reporter | The release named in each event |

## Which settings each feature needs

| Feature | Needs |
|---|---|
| `observability` | Nothing (the `otel` extra must be installed) |
| `database` | `DATABASE_URL` |
| `auth` | `APP_KEY` of at least 32 bytes. Outside `APP_ENV=local` and `test`: `EMAIL_VERIFICATION` on (with `mail`), `LOGIN_LOCKOUT_ATTEMPTS` above 0 (with `rate_limits`) and `SESSION_MAX_AGE`, each while the app serves an action it guards, or each named in `AUTH_PROTECTIONS_OFF` |
| `organizations` | Nothing of its own (needs `auth`) |
| `audit` | Nothing of its own (needs `database`); `APP_KEY` when `audit_redaction` hashes a key |
| `jobs` | `REDIS_URL`, unless `QUEUE_DRIVER=memory`. `APP_KEY` for signing envelopes: without it (or if shorter than 32 bytes) envelopes are unsigned |
| `mail` | `MAIL_MAILER` and what that mailer needs. With `jobs`, also `APP_KEY` and the `cryptography` package |
| `realtime` | `REDIS_URL`, unless `REALTIME_BROKER=memory` (which fans out within one process only). `APP_URL` and `CORS_ALLOWED_ORIGINS` for browsers on other origins |
| `rate_limits` | `REDIS_URL`, unless `RATE_LIMIT_STORE=memory`. `TRUSTED_PROXIES` when behind a proxy |
| `cache` | `REDIS_URL`, unless `CACHE_STORE=memory`. `APP_KEY` (at least 32 bytes), so the keys' digests of an action's inputs are keyed |
| `storage` | For a local disk, `APP_KEY` of at least 32 bytes (its links are signed with a key derived from it) |
| `views` | Nothing. With `SESSION_STORE=redis`, `REDIS_URL` |
| `ai` | `config/ai.py`. `AI_USAGE_LIMIT`, if set, needs `database` or `jobs` on Redis |

## Related

- [Configuration](../configuration.md) for how an app is set up.
- [Configuration and secrets](../deployment/configuration.md) for production.
- [Build](../architecture/build.md#1-settings): when settings are read.
- [The kernel reference](bast.md) lists the `Settings` class.
