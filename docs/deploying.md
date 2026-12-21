# Deploying

This page is what changes between running Bast on your laptop and running it for real users. The
app, worker and scheduler commands and the migrations below were run, in order, against PostgreSQL
16 and Redis 7, with the reference shop and every feature on, and a job queued through the API ran
to completion; the output shown is what they printed.

In this section: this page, then [Configuration and secrets](deployment/configuration.md),
[Reverse proxy and HTTPS](deployment/reverse-proxy.md), [Observability](deployment/observability.md)
and the [Production checklist](deployment/checklist.md).

A deployed Bast app is up to three kinds of process, all started from the same code and the same
settings:

| Process | Command | When you need it |
|---|---|---|
| The app | `panther run` | always |
| A worker | `panther worker` | with the `jobs` feature (mail with `jobs` too) |
| The scheduler | `panther scheduler` | when `config/schedule.py` has recurring jobs |

## What a production deployment looks like

```mermaid
flowchart LR
    client["Clients"] -->|HTTPS| proxy["Reverse proxy<br/>TLS, rate limits"]
    proxy -->|HTTP| app["panther run<br/>one or more processes"]
    app --> db[("Database<br/>PostgreSQL, MySQL,<br/>MariaDB or SQL Server")]
    app -->|queues jobs| redis[("Redis or Valkey 7+")]
    app -->|signs links| s3[("S3-compatible storage<br/>or a local directory")]
    worker["panther worker<br/>one or more"] --> db
    worker -->|takes jobs| redis
    worker --> s3
    worker -->|sends mail| mail["Mail provider"]
    scheduler["panther scheduler"] -->|queues recurring jobs| redis
    scheduler --> db
```

Every box in the middle is the same code started with a different command and the same settings.
The proxy is the only part that faces the internet. The database, Redis and the storage bucket
should be reachable only from the processes that use them. Workers, the scheduler and the mail
provider apply only with the `jobs` and `mail` features; the bucket only with `storage`.

Where each part is covered:

| Part | Page |
|---|---|
| Settings and secrets | [Configuration and secrets](deployment/configuration.md) |
| TLS, rate limits | [Reverse proxy and HTTPS](deployment/reverse-proxy.md) |
| Logs, `/health`, what to monitor | [Observability](deployment/observability.md) |
| Everything, as a list | [Production checklist](deployment/checklist.md) |
| A container image, and a local stack | [Deploy with Docker](how-to/docker.md): `panther docker` writes the Dockerfile and a development Compose file. There is no official image yet ([why](how-to/docker.md#official-image-not-yet)) |

## Settings

Settings are environment variables. [Configuration and secrets](deployment/configuration.md) goes deeper on keys and rotation. Bast also reads a `.env` file in the working directory, but
real environment variables win, so in production set them in your process manager, container or
platform and keep secrets out of files you deploy. Every process needs the same values.

| Setting | In production |
|---|---|
| `APP_KEY` | At least 32 random bytes (`panther generate:key` writes one). It signs access tokens, jobs and local storage links. Keep it secret. To change it, rotate with `APP_KEY_NEXT` and `APP_KEY_PREVIOUS` (see [Rotating `APP_KEY`](deployment/configuration.md#rotating-app_key)): then nothing breaks. Replacing it in place, or after a leak, refuses what the old key signed. |
| `DATABASE_URL` | A server database, such as `postgresql+asyncpg://user:password@host/dbname`, with `pip install "Bast[postgres]"`. SQLite allows a single writer: it is for development and tests. |
| `DATABASE_LOCK_TIMEOUT` | Recommended on PostgreSQL and SQL Server: the seconds a statement may wait for a lock before the request fails with a 503, such as `5`. Unset, those databases wait with no limit, so one stuck transaction can hang requests, and `panther run` warns at start-up. MySQL and MariaDB already give up after their own `innodb_lock_wait_timeout`. See [Database](features/database.md). |
| `APP_MODULE` | Where your app is, such as `app:app` (the default) or `shop.app:app`. This one is read by the `panther` command itself, not from `.env`: set it as a real environment variable, or pass `--app shop.app:app`. |
| `QUEUE_DRIVER`, `REDIS_URL` | With the `jobs` feature: `redis` (the default) and a URL with a password, such as `redis://:PASSWORD@host:6379/0`. `memory` is for tests; `panther worker` refuses it. |
| `APP_URL` | With the `storage` feature's local disk: where users reach the app (`https://api.example.com`). Local download and upload links point there. Bast warns at start-up while it is still the default. |
| `DEBUG` | Off (unset or `false`). It is for local development: it turns on the GraphiQL playground at `GET /graphql`. `panther new` writes `DEBUG=true` into the project's local `.env` only, not into `.env.example`, so do not deploy that `.env`. `GRAPHQL_IDE=false` forces the playground off whatever `DEBUG` says. |
| `APP_ENV` | Unset or `production`, never `local` or `test`. With `auth`, start-up then refuses an app whose `EMAIL_VERIFICATION`, `LOGIN_LOCKOUT_ATTEMPTS` or `SESSION_MAX_AGE` is off unless `AUTH_PROTECTIONS_OFF` names it: see [the sign-in protections](features/auth.md#in-production-the-sign-in-protections). |
| `MAIL_MAILER`, `MAIL_FROM_ADDRESS` | With the `mail` feature: a real mailer and its credentials. The default, `console`, only logs messages. See [Mail](features/mail.md). |

Each feature's full list of settings is in [Features](features/index.md). A feature that is missing
something it needs stops the process at start-up with a message naming the fix, so a bad setting
shows up when you deploy, not at the first request.

## Migrations

Write migrations in development, where you change your models, and commit them with the code:

```sh
panther migration:create -m "add invoices"
```

On each deploy, apply them once, before the new version of the app starts serving:

```sh
panther migration:run
```

```text
Migrated to head
```

Run it from one place (a release step or a one-off job), not from every app process at start-up.
To revert a release whose migration must be undone, run `panther migration:rollback` while the new
version's code is still deployed (it needs that version's migration file), then deploy the previous
version.

## The app

```sh
panther run --host 0.0.0.0 --port 8000
```

```text
DATABASE_LOCK_TIMEOUT is not set: on PostgreSQL a statement waits for a lock with no limit, so a stuck transaction can hang requests. Set it (in seconds) to bound lock waits
[INFO] Starting granian (main PID: 9317)
[INFO] Listening at: http://0.0.0.0:8000
[INFO] Spawning worker-1 with PID: 9319
DATABASE_LOCK_TIMEOUT is not set: on PostgreSQL a statement waits for a lock with no limit, so a stuck transaction can hang requests. Set it (in seconds) to bound lock waits
[INFO] Started worker-1
```

The `DATABASE_LOCK_TIMEOUT` warning appears on PostgreSQL and SQL Server when `DATABASE_LOCK_TIMEOUT` is unset
(once from the main process and once from each worker); set it and the output starts at `Starting granian`.

`panther run` serves the app with Granian, in one process. Without `--host` it listens only on
`127.0.0.1`, which a proxy or load balancer on another machine cannot reach. Never pass `--reload`
in production. To serve more traffic, run more app processes behind your load balancer. They share the
database and Redis, but not files: the `storage` feature's local disk is a directory on one host,
so app processes on several hosts need an S3-compatible disk (see [Storage](features/storage.md)).

### What to put in front

Run the app behind a reverse proxy or load balancer (nginx, Caddy, your platform's) that does what
Bast does not. [Reverse proxy and HTTPS](deployment/reverse-proxy.md) has example configuration:

- **TLS.** `panther run` speaks plain HTTP.
- **Rate limiting at the edge.** Bast's own [rate limits](features/rate-limiting.md) are opt-in (the `rate_limits` feature); keep a limit at the proxy as well.

CORS is not the proxy's job: Bast answers preflights and adds the headers when `CORS_ALLOWED_ORIGINS` is
set. See [Call Bast from a browser](how-to/cors.md). Do not add CORS headers at the proxy as well.

The proxy can check that the process is alive with `GET /health`. It answers `200` whenever the app is
serving and does not test the database or Redis. With the `observability` feature on, `GET /ready` does, so use it as the readiness probe; see [Observability](deployment/observability.md#the-health-and-ready-endpoints).

## Workers

With the `jobs` feature, queued jobs (and, with `mail`, queued mail) run only when a worker is
running. Start one or more, with the same settings as the app:

```sh
panther worker
```

```text
Worker serving default, mail (concurrency 4)
```

- `--concurrency N` runs up to `N` jobs at once in one worker (default 4). For more, start more
  workers, on one host or several.
- `--queue NAME` (repeatable) serves only the queues named, so a queue can have workers of its own.
  By default a worker serves `default` and `mail`.
- On SIGTERM a worker stops taking jobs and waits for the running ones to finish
  (`Stopping: waiting for the running jobs to finish`); a second signal quits at once. Give your
  process manager a stop timeout longer than your longest job's `timeout`.
- Delivery is at least once: a job whose worker dies is run again. Write jobs that can safely run
  twice.
- The queue needs one Redis or Valkey 7+ server, not a cluster. Keep it private and give it a
  password: jobs are signed with `APP_KEY` but not encrypted (queued mail and [secret inputs](features/jobs.md#secret-inputs) excepted), so their
  inputs sit in it as plain JSON. Without an `APP_KEY` nothing is signed, and anyone who can write
  to Redis can run any job as a system actor with every role. The clocks of worker hosts must
  agree to well within `JOB_VISIBILITY_MARGIN` (30 seconds by default).
- In a container, give the worker `--heartbeat PATH` and a health check that runs
  `python -m bast.health --heartbeat PATH` (the light form of `panther health --heartbeat PATH`): see [Deploy with Docker](how-to/docker.md#health-checks-for-workers-and-schedulers).

`panther jobs:failed` lists jobs that failed for good, and `panther jobs:retry JOB_ID` queues one
again; check it regularly, as nothing alerts you to a parked job (see
[what to monitor](deployment/observability.md#what-to-monitor)). More in [Jobs](features/jobs.md).

## The scheduler

If `config/schedule.py` lists recurring jobs, run the scheduler. It queues each job when it is due;
workers run it.

```sh
panther scheduler
```

```text
pending-orders 0 * * * * UTC 2026-12-04T17:00:00Z
Scheduler serving 1 entry
```

It prints each entry with its next run. You may run more than one scheduler for availability: each
run is still queued at most once. Their hosts' clocks must agree within two hours. It stops on
SIGTERM. It takes `--heartbeat PATH` too, for a container health check. More in [Recurring jobs](features/scheduling.md#recurring-jobs).

## Before you go live

- [ ] `APP_KEY` is random, at least 32 bytes, the same in every process, and kept secret.
- [ ] `DATABASE_URL` points at a server database, not SQLite.
- [ ] Migrations ran (`panther migration:run`) before the new version started.
- [ ] On MySQL and MariaDB, the database was backed up before `migration:run`: it warns that DDL is not
      transactional there, so a migration that fails part-way leaves the tables half-migrated.
- [ ] On PostgreSQL and SQL Server, `DATABASE_LOCK_TIMEOUT` is set, so a stuck transaction cannot hang requests.
- [ ] On SQL Server, the database has `READ_COMMITTED_SNAPSHOT ON` (Bast refuses to start without it; see
      [Database](features/database.md)).
- [ ] `panther run` listens where your proxy can reach it, without `--reload`.
- [ ] TLS, the `rate_limits` feature (with Redis) or proxy rate limiting are handled in front. If browsers
      call the API from another origin, `CORS_ALLOWED_ORIGINS` names them and the proxy adds no CORS headers.
- [ ] With `jobs`: Redis is private and has a password; at least one `panther worker` is running.
- [ ] With recurring jobs: `panther scheduler` is running.
- [ ] With `storage`: `APP_URL` is the public address; with `mail`: a real mailer is set.
- [ ] Your process manager restarts crashed processes and gives workers time to finish on stop.

The same list with links to the explanation of each item is the [production checklist](deployment/checklist.md).

For everything Bast does not do yet, see [Known limitations](limitations.md) and [Not in Bast yet](project/not-yet.md).

## Related

- [Configuration and secrets](deployment/configuration.md)
- [Reverse proxy and HTTPS](deployment/reverse-proxy.md)
- [Observability](deployment/observability.md)
- [Production checklist](deployment/checklist.md)
- [Deploy with Docker](how-to/docker.md)
- [The Panther CLI](cli/index.md)
