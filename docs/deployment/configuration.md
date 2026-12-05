# Configuration and secrets

This page covers the settings you must get right before real users reach your app, and how to keep
the secrets among them safe. It is a guide for production. For every setting and its default, see the
[settings reference](../reference/settings.md).

## Where settings come from

Settings are plain environment variables. Bast also reads a `.env` file in the working directory.
When a setting is in both, the real environment variable wins.

| Where | Use it for |
|---|---|
| `.env` | Development. `panther new` creates one, already holding a fresh `APP_KEY`. |
| Real environment variables | Production: set in your process manager, container or platform. |

Three rules for production:

1. **Do not deploy a `.env` that holds secrets.** Put secrets in your platform's secret store and
   pass them to the process as environment variables. `panther new` adds `.env` to the project's
   `.gitignore`; keep it there, and never commit it.
2. **Give every process the same values.** The app, each worker and the scheduler all build the
   same app from the same settings. A worker with a different `APP_KEY` refuses every job the app
   queued.
3. **Expect a bad setting to stop the process at start-up.** A feature that is missing something
   it needs (a key, a URL) refuses to start, with a message that names the fix. That is the point:
   you find out when you deploy, not at the first request. See
   [troubleshooting](../cli/troubleshooting.md#features-and-settings).

`APP_MODULE` is the exception to the `.env` rule. The `panther` command reads it from the real
environment only, because it needs it before the app (and its settings) is loaded. Set it as an
environment variable or pass `--app`. See [The Panther CLI](../cli/index.md#how-panther-finds-your-app).

## The settings that matter in production

| Setting | In production |
|---|---|
| `APP_KEY` | At least 32 random bytes. Secret and stable. See [below](#app_key). |
| `DATABASE_URL` | A server database (PostgreSQL, MySQL, MariaDB or SQL Server). SQLite allows a single writer and is for development and tests. |
| `DATABASE_LOCK_TIMEOUT` | Set it on PostgreSQL and SQL Server, for example `5`: a statement that waits longer for a lock fails and the request gets a 503, instead of hanging. |
| `QUEUE_DRIVER`, `REDIS_URL` | With `jobs`: `redis`, with a password in the URL. `memory` is for tests and scripts. |
| `RATE_LIMIT_STORE`, `RATE_LIMIT_FAIL`, `TRUSTED_PROXIES` | With `rate_limits`: `redis` (the default; `memory` counts per process, so each worker has its own allowance), the same `REDIS_URL` as `jobs` (a single Redis or Valkey server, not Cluster, when rate limiting uses it; a Redis database of its own per app, since the limiter's key prefix is fixed), and the proxy addresses in `TRUSTED_PROXIES` so limits count clients, not the proxy. See [Rate limiting](../features/rate-limiting.md). |
| `APP_URL` | With the `storage` feature on a local disk: the public address, such as `https://api.example.com`. Bast warns at start-up while it is still the default. |
| `CORS_ALLOWED_ORIGINS` | If a browser app on another origin calls the API: its exact origins. Empty means closed. Avoid `*` unless the API is public: `*` makes it public over the internet even when only a private network can reach it. See [Call Bast from a browser](../how-to/cors.md). |
| `MAIL_MAILER`, `MAIL_FROM_ADDRESS` | With `mail`: a real mailer. The default, `console`, only logs messages. |
| `READY_TIMEOUT` | With `observability`: seconds `GET /ready` waits for each check, `2` by default. Raise it if a healthy database sometimes answers slower than that; see [`READY_TIMEOUT`](#ready_timeout). |
| `DEBUG`, `GRAPHQL_IDE` | Leave `DEBUG` unset and `GRAPHQL_IDE` unset or `false`. See [`DEBUG`](#debug) and [`GRAPHQL_IDE`](#graphql_ide). |

Everything else (pool sizes, token lifetimes, page sizes, GraphQL limits, upload size) has a default
you can change when you have a reason. They are in the [settings reference](../reference/settings.md).

## `APP_KEY`

`APP_KEY` is the one secret every Bast app shares. It is used to:

- sign access tokens (the `auth` feature);
- sign queued jobs, and derive the key that encrypts queued mail (the `jobs` and `mail` features);
- sign the links of a local storage disk (the `storage` feature).

It must be at least 32 bytes. A shorter key is treated as no key, and a feature that needs one
stops at start-up with `APP_KEY must be at least 32 bytes long`.

### Generate one

For development, Panther writes one into `.env`:

```sh
panther generate:key
```

```text
Application key set in .env
```

For production, generate one where you can store it as a secret and put it in your secret store.
Any source of 32 or more random bytes works. This prints a 64-character URL-safe string:

```sh
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Never put a real key in code, in the image, in a log or in the docs of your own project.

### Rotating `APP_KEY`

Bast takes one key at a time: it cannot accept the old key and the new key together. Changing it
has these consequences:

| What | What happens after the key changes |
|---|---|
| Access tokens | Every one already issued is refused. A client gets a 401 and has to ask for a new one with its refresh token (refresh tokens are not signed with the key). Users who still hold a valid refresh token do not have to log in again. |
| Queued jobs | Every job still waiting is refused by the worker and parked as `EnvelopeRejected`. `panther jobs:retry` does not help: the stored signature is for the old key. |
| Queued mail | Unreadable as well as unsigned: the same fate as queued jobs. |
| Local storage links | Every download or upload link already handed out stops working. |

So rotate in this order:

1. Stop whatever queues new jobs, or accept that jobs queued during the change are lost, and let
   the workers drain the queue (the `default` and `mail` queues, and any of your own).
2. Set the new `APP_KEY` for every process.
3. Restart the app, the workers and the scheduler together.
4. Expect a burst of 401 responses from clients with old tokens, and re-issue any storage links
   people were holding.

Plan a rotation for a quiet period. If a key leaks, rotate at once and accept the disruption: a
leaked key lets someone forge access tokens.

!!! warning "Without an `APP_KEY`, jobs are not signed"
    If the `jobs` feature runs without an `APP_KEY` (an app without `auth`), nothing in the queue
    is signed. Anyone who can write to your Redis can queue any job by hand and have it run as a
    system actor, which holds every role. Keep Redis private and password-protected, and set an
    `APP_KEY`. See [Deploying](../deploying.md#workers).

## `READY_TIMEOUT`

`READY_TIMEOUT` applies to the `observability` feature (install the `otel` extra: `pip install "Bast[otel]"`). `GET /ready` runs the database check and, with `jobs` on Redis, the Redis check, and gives each this many seconds. A check that has not answered by then counts as failed and `/ready` answers `503`. The setting is checked for every app, with or without the feature: `READY_TIMEOUT=0` stops an app from starting even when `observability` is off. It is a number of seconds above 0 and the default is `2`; `0`, a negative number, `nan` and `inf` stop the app from starting. Keep it below your readiness probe's own timeout, so `/ready` answers before the probe gives up. See [Observability](observability.md#the-health-and-ready-endpoints).

## `DEBUG`

`DEBUG` is for local development (default `false`). It turns on the GraphiQL playground at
`GET /graphql` (see [below](#graphql_ide)); it changes nothing else. `panther new` writes `DEBUG=true`
into the project's `.env`, which is the developer's own file and is not meant to be deployed. In
production leave `DEBUG` unset, so that a copied `.env` cannot turn the playground on.

What does change what a client can see is built in, not a setting: a server error (5xx) is always
answered with `Internal server error` and no detail, and the full error goes to the log. See
[security](../project/security.md).

## `GRAPHQL_IDE`

With GraphiQL on, `GET /graphql` serves the GraphiQL page, an interactive query editor, and `POST
/graphql` still serves queries. With it off, only `POST /graphql` exists (a `GET` gets a 405).
`GRAPHQL_IDE` has no fixed default: unset or empty, it follows `DEBUG`; `true` or `false` overrides
`DEBUG`. In production, leave both unset, or set `GRAPHQL_IDE=false` to make it certain.

Turning it off does not hide your schema. GraphQL introspection is always on, because Bast does not
let you switch it off. Treat the schema as public.

## Keeping secrets out of places

- **Logs.** `APP_KEY`, `REDIS_URL` and the passwords and secrets of mail and storage providers are
  secret strings in Bast, so they do not appear when settings are printed, and Panther's errors name a setting but never its value. A
  traceback can still hold details of your environment, so treat logs as sensitive. Your own code
  and your proxy are another matter: do not log request headers (`Authorization`) or bodies.
- **Database and Redis URLs.** Both carry passwords. Panther and the app withhold them from errors,
  but an operator pasting a URL into a ticket does not. Keep them in the secret store.
- **Storage links.** A signed storage link is a secret until it expires, and access logs record
  URLs. See [Storage](../features/storage.md).
- **Backups.** A database backup holds hashed passwords, refresh tokens' hashes and your audit log.
  Protect it as you protect the database.
- **The reference app and examples.** Copy the placeholder style used in these docs
  (`change-me-to-at-least-32-random-bytes`) and never reuse an example value.

## A production environment, as an example

This is an illustration of the variables a small app with every feature on might set. Every value
is a placeholder.

```sh
# Example only: set these in your process manager or platform, not in a deployed .env.
APP_MODULE=app:app
APP_KEY=change-me-to-at-least-32-random-bytes
DATABASE_URL=postgresql+asyncpg://bast:change-me@db.internal:5432/bast
DATABASE_LOCK_TIMEOUT=5
QUEUE_DRIVER=redis
REDIS_URL=redis://:change-me@redis.internal:6379/0
RATE_LIMIT_STORE=redis
TRUSTED_PROXIES=10.0.0.0/8
APP_URL=https://api.example.com
MAIL_MAILER=smtp
MAIL_HOST=smtp.example.com
MAIL_FROM_ADDRESS=app@example.com
```

## Related

- [Deploying](../deploying.md)
- [Production checklist](checklist.md)
- [Reverse proxy and HTTPS](reverse-proxy.md)
- [Settings reference](../reference/settings.md)
- [Security](../project/security.md)
