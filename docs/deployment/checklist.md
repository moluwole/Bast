# Production checklist

Use this list before the first real user reaches your app, and again before each release that
changes settings or infrastructure. Each item links to the page that explains it. Items marked with
a feature apply only when that feature is on in `config/app.py`.

## Secrets and settings

- [ ] `APP_KEY` is random, at least 32 bytes, identical in every process (app, workers, scheduler)
      and kept in a secret store. [Why and how](configuration.md#app_key)
- [ ] You know how you would rotate `APP_KEY`, in a planned rotation and if it leaked, and what a leak
      invalidates (access tokens, storage links, parked jobs). [Rotation](configuration.md#rotating-app_key)
- [ ] No `.env` with secrets is deployed or committed; settings arrive as real environment
      variables. [Where settings come from](configuration.md#where-settings-come-from)
- [ ] `DEBUG` is unset (it turns on the GraphiQL playground), and `GRAPHQL_IDE` is unset or `false`.
      You treat the GraphQL schema as public. [`DEBUG`](configuration.md#debug),
      [`GRAPHQL_IDE`](configuration.md#graphql_ide)
- [ ] `APP_ENV` is unset or `production` (never `local` or `test`), and with `auth` the sign-in protections are on
      (`EMAIL_VERIFICATION`, `LOGIN_LOCKOUT_ATTEMPTS`, `SESSION_MAX_AGE`) or each one left off is named in
      `AUTH_PROTECTIONS_OFF` on purpose. [The sign-in protections](../features/auth.md#in-production-the-sign-in-protections)

## Database

- [ ] `DATABASE_URL` points at a server database, not SQLite. [Settings](../deploying.md#settings)
- [ ] Migrations were written in development and committed, and `panther migration:run` runs once
      per release, before the new version starts serving. [Migrations](../deploying.md#migrations)
- [ ] On MySQL and MariaDB, the database is backed up before `migration:run`: DDL is not
      transactional there, so a migration that fails part-way leaves tables half-migrated.
      [Migrations](../deploying.md#migrations)
- [ ] On PostgreSQL and SQL Server, `DATABASE_LOCK_TIMEOUT` is set, so a stuck transaction cannot
      hang requests. [Settings](../deploying.md#settings)
- [ ] On SQL Server, the database has `READ_COMMITTED_SNAPSHOT ON`: Bast refuses to start without it.
      [Connect SQL Server](../how-to/connect-sql-server.md)
- [ ] Backups run, and you have restored one. A backup holds password hashes and the audit log, so
      protect it as you protect the database.

## The app and what is in front

- [ ] `panther run` listens where your proxy can reach it (`--host`), without `--reload`.
      [The app](../deploying.md#the-app)
- [ ] TLS ends at the proxy: Bast speaks plain HTTP. [Reverse proxy](reverse-proxy.md)
- [ ] With `rate_limits` on: `RATE_LIMIT_STORE=redis` (the memory store counts per process) on a single
      Redis or Valkey server, and `TRUSTED_PROXIES` set to your proxy, so limits count clients, not the proxy.
      The proxy reaches the app over TCP, not a unix socket. Each app has its own Redis database: the
      limiter's key prefix (`bast:rl:`) is the same in every app. [Rate limiting](../features/rate-limiting.md)
- [ ] With `cache` on: `CACHE_STORE=redis` (the memory store is one process, so entries and invalidations are
      not shared between workers) and `APP_KEY` set. Redis trouble is a logged miss, not an error: alert on
      the `bast.cache` logger's error-level line, which means an invalidation was skipped and entries are served
      until their TTL. [Cache](../features/cache.md#when-a-store-is-in-trouble)
- [ ] A limit at the proxy as well, especially on login, registration and password reset: Bast does not
      count failed credentials or floods. [Reverse proxy](reverse-proxy.md#what-bast-does-not-do)
- [ ] If a browser app on another origin calls the API, `CORS_ALLOWED_ORIGINS` names its exact origins
      (not `*`, unless the API is public), and the proxy adds no CORS headers of its own.
      [Call Bast from a browser](../how-to/cors.md)
- [ ] The proxy's body limit is a little above `UPLOAD_MAX_BYTES` if you accept uploads to a local disk.
      [Upload size](reverse-proxy.md#upload-size)
- [ ] The app's port is closed to the outside; only the proxy reaches it.
- [ ] Your process manager restarts crashed processes and gives workers time to finish on stop.
      [Workers](../deploying.md#workers)

## Jobs (`jobs`)

- [ ] `QUEUE_DRIVER=redis` and `REDIS_URL` has a password. `memory` is for tests: `panther worker`
      refuses it. [Settings](../deploying.md#settings)
- [ ] Redis is private (not reachable from the internet) and is one Redis or Valkey 7+ server, not a
      cluster. Jobs are signed, not encrypted (queued mail and [secret inputs](../features/jobs.md#secret-inputs) excepted): their inputs sit there as plain JSON.
      [Workers](../deploying.md#workers)
- [ ] At least one `panther worker` is running, with the same settings as the app. Queued jobs, and
      queued mail, run only while one is. [Workers](../deploying.md#workers)
- [ ] The process manager's stop timeout is longer than your longest job's `timeout`.
      [Workers](../deploying.md#workers)
- [ ] Your jobs can safely run twice: delivery is at least once. [Jobs](../features/jobs.md)
- [ ] The clocks of worker hosts agree to well within `JOB_VISIBILITY_MARGIN` (30 seconds by default),
      for example with NTP. [Workers](../deploying.md#workers)
- [ ] Something checks `panther jobs:failed` and alerts on parked jobs.
      [Failed jobs](observability.md#failed-jobs)

## Recurring jobs (`config/schedule.py` has entries)

- [ ] `panther scheduler` is running, one or more of them. [The scheduler](../deploying.md#the-scheduler)
- [ ] If you run several schedulers, their clocks agree within two hours.
      [The scheduler](../deploying.md#the-scheduler)

## Mail (`mail`)

- [ ] `MAIL_MAILER` names a real mailer with its credentials, and `MAIL_FROM_ADDRESS` is set. The
      default, `console`, only logs messages. [Settings](../deploying.md#settings)
- [ ] With `jobs` too, `APP_KEY` is set: queued mail is encrypted with a key from it, and a worker is
      running to send it. [Send an email](../how-to/send-email.md)

## Storage (`storage`)

- [ ] `APP_URL` is the public address. [Settings](../deploying.md#settings)
- [ ] If more than one host runs the app, the disk is S3-compatible: a local disk is a directory on one
      host. [The app](../deploying.md#the-app)
- [ ] `STORAGE_ALLOW_HTTP_ENDPOINT` is unset, and every S3 endpoint is `https`. The setting is for a
      development Compose stack and needs `DEBUG=true`. [Storage](../features/storage.md#a-server-in-a-compose-network)
- [ ] You treat storage links as secrets until they expire, keep personal data out of file paths, and
      keep a bucket private. [Storage](../features/storage.md)

## MCP sign-in (`oauth`)

- [ ] The proxy rate limits `/oauth/*` by client address. [MCP sign-in](../features/mcp-oauth.md#deploying)

## Observability

- [ ] Logging is configured for the `bast` logger and goes somewhere you read, and tracebacks in it
      are kept private. [Configure logging](observability.md#configure-logging)
- [ ] Errors reach someone: `SENTRY_DSN` (or `ERROR_REPORTERS=otel`) is set for the app, the workers and the scheduler, one test error has arrived, and
      anything in `ERROR_REPORTS_INCLUDE` is there on purpose. [Error reporting](error-reporting.md)
- [ ] The load balancer uses `GET /health` for liveness, and you know it checks only that the process is
      alive, not the database or Redis. With `observability` on, readiness uses `GET /ready`, which does.
      [The health and ready endpoints](observability.md#the-health-and-ready-endpoints)
- [ ] You watch the 5xx and 503 rates, the worker and scheduler processes and Redis.
      [What to monitor](observability.md#what-to-monitor)

## Accounts and access

- [ ] The first owner has a role: `panther users:grant EMAIL owner` (with `--organization SLUG` when
      `organizations` is on). [`users:grant`](../cli/commands.md#usersgrant)
- [ ] Your policies were reviewed. The stub from `panther create:action` lets any signed-in caller in:
      tighten it. [`create:action`](../cli/commands.md#createaction)

## Last, read about the gaps

- [ ] You have read [Known limitations](../limitations.md) and [Not in Bast yet](../project/not-yet.md), and
      nothing there is something your application needs from Bast itself.

## Related

- [Deploying](../deploying.md)
- [Configuration and secrets](configuration.md)
- [Reverse proxy and HTTPS](reverse-proxy.md)
- [Observability](observability.md)
