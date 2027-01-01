# Deploy with Docker

`panther docker` writes a `Dockerfile`, a `.dockerignore` and a `compose.yaml` for your app. It reads
`config/app.py`, so the files match the features you turned on: a database, Redis, a worker, a
scheduler and an S3 server appear only when the app uses them.

The `Dockerfile` builds a hardened image you can run anywhere. The `compose.yaml` is a **local
development stack**: it turns `DEBUG` on and uses throwaway passwords. It is not a production setup.
For production you build the image and run it on your own platform; see
[Build and run the image](#build-and-run-the-image) and read [Deploying](../deploying.md) and the
[production checklist](../deployment/checklist.md) first.

## Before you start

- Docker with the Compose plugin.
- [uv](https://docs.astral.sh/uv/). The image installs exactly what `uv.lock` pins, and `uv` makes
  that file.
- A Bast project made with `panther new`, which writes the `pyproject.toml` the image builds from. An
  older project needs one; see [Troubleshooting](#troubleshooting).
- With the `database` feature, a committed migration (`panther migration:create`). The stack's
  `migrate` step runs `panther migration:run` from the image.
- Network access to PyPI while the image builds, where the `pyproject.toml` that `panther new` writes
  takes Bast from (`Bast[sqlite]==2.0.0a1`). A project made by a development build of Bast takes it from
  GitHub instead, with a `[tool.uv.sources]` entry: then the build needs GitHub, and the commit `uv.lock`
  pins must be there (see [Official image: not yet](#official-image-not-yet)).
- A `uv.lock` that pins a Bast with `panther docker` in it. The files call `python -m bast.health` and
  `--heartbeat`, which an older Bast lacks. A project locked to an older Bast must move its pin (or the
  `rev` in `[tool.uv.sources]`) and run `uv lock --upgrade-package bast` before it builds.

## Steps

1. **Make a project and choose its features.** `panther new` also writes a `pyproject.toml`:

    ```sh
    panther new notes
    cd notes
    ```

    Open `config/app.py` and set `features`, for example:

    ```python
    features: list[str] = ["database", "auth", "jobs", "storage"]
    ```

2. **Write the Docker files**, in the project's root:

    ```sh
    panther docker
    ```

    ```text
    Database: postgres (the default; pass --database mysql for MySQL).
    Wrote Dockerfile, .dockerignore, compose.yaml
    pyproject.toml: its Bast lacks extras these features need. Fix it with:
      uv add 'Bast[auth,jobs,postgres,s3,sqlite]'
    Next: uv lock   (the image installs exactly what uv.lock pins)
    Then: docker compose up --build
    ```

    `panther docker` never edits `pyproject.toml`. When the features need Bast extras the project does
    not ask for, it prints the `uv add` line that adds them. It never replaces a file you may have
    edited: if any of the three exists, it writes nothing and says so (pass `--force` to replace them).
    It checks every file before it writes any, so a refusal (a directory or a read-only file in the way)
    leaves all three as they were.

3. **Add the extras it asked for, and lock the dependencies:**

    ```sh
    uv add 'Bast[auth,jobs,postgres,s3,sqlite]'
    uv lock
    ```

    `uv add` locks as well, so the second command does nothing then. Commit `pyproject.toml` and
    `uv.lock`. The image is built with `uv sync --locked`, which fails when the lock is out of date
    instead of installing something else.

4. **Set an `APP_KEY`.** Compose reads it from your shell or from the `.env` next to `compose.yaml`
   (`panther new` made one). Without it `docker compose` refuses to start.

5. **Build and start the stack:**

    ```sh
    docker compose up --build
    ```

    The first run pulls the images and builds yours, which takes minutes. Compose starts the services in
    order and shows their logs; `Ctrl-C` stops them. To run it in the background instead, add `-d --wait`
    (`docker compose up --build -d --wait`): Compose then returns once every long-running service is
    healthy.

6. **Open it:**

    ```sh
    curl -s localhost:8000/health
    ```

    ```text
    {"status":"ok"}
    ```

## What `panther docker` writes

| File | What it is |
|---|---|
| `Dockerfile` | A two-stage build. One image serves every process; the command picks the role (`panther run`, `panther worker`, `panther scheduler`, `panther migration:run`). |
| `.dockerignore` | Keeps secrets and local state out of the build: `.env` and `.env.*` (but not `.env.example`), `.venv`, local databases (`*.db`, `*.sqlite`, `*.sqlite3` and their journals, at any depth), `storage/`, `tests/`, `.git`, credential files (keys and certificates, `.netrc`, `.aws`, `.ssh`, `.pypirc`, `.npmrc`, `.docker`, `.git-credentials`, `id_rsa*` and the like, `credentials.json`, at any depth), `*.log`, `.claude/`, and the Docker and Compose files themselves, `compose.override.yaml` included. |
| `compose.yaml` | A development stack. Re-running `panther docker --force` rewrites it, so put settings of your own in a `compose.override.yaml` instead (see below). |

### The image

- **Build stage:** `python:3.13-slim` with `git` (Bast is a git dependency) and `uv`, which runs
  `uv sync --locked --no-dev` into `/opt/venv`. The dependencies are their own layer, so editing your
  code does not reinstall them.
- **Run stage:** the same `python:3.13-slim`, with the virtualenv (`/opt/venv`) and your code (`/app`)
  copied in as two layers. A change to your code alone makes a new code layer of a few hundred kilobytes;
  the virtualenv's layer (about 90 MB) is reused, so a push or a pull moves only the code. It has no `uv`,
  no `git`, no compilers and no `.env`.
- **Pinned by digest.** The base image and the `uv` image are written as `name:tag@sha256:...`, so a
  build does not change when an upstream tag moves.
- **Not root.** It runs as user `10001`. The code is owned by root, so the app cannot change it. Only
  `/app/storage`, where the `local` disk writes, belongs to the app user. Files written there are lost
  with the container: mount a volume on it, or use an S3 disk.
- **Port 8000**, bound to `0.0.0.0` inside the container (the default `127.0.0.1` would not be
  reachable from outside it). A platform that sets `PORT` moves it: `panther run` listens on `PORT` when
  it is set, and the health check asks there too.
- **A `HEALTHCHECK`** that runs `python -m bast.health`, the check of
  [`panther health`](../cli/commands.md#health) without the rest of the CLI: it asks the app's own
  `/health` for a `200`. It costs about 0.1 s of CPU, so it stays within its 5-second timeout even at
  0.2 CPUs. It probes every second until the app first answers (`--start-interval=1s`), then every 30
  seconds.

### The Compose services

| Service | When it exists | What it does |
|---|---|---|
| `app` | always | Builds the image and serves it on `127.0.0.1:8000`. |
| `db` | `database` | PostgreSQL 17, or MySQL 8.4 with `--database mysql`. Data is in the `db` volume. |
| `migrate` | `database` | Runs `panther migration:run` once and exits. The app, worker and scheduler wait for it to succeed. |
| `redis` | `jobs`, `rate_limits`, `cache` or `realtime` | Valkey 8 (a Redis-compatible server), with a password. |
| `worker` | `jobs` | `panther worker`, with a heartbeat health check. |
| `scheduler` | `jobs`, and `config/schedule.py` has entries | `panther scheduler`, with a heartbeat health check. With no entries the scheduler would exit at start, so `panther docker` leaves it out and says so; add entries and run `panther docker --force`. |
| `s3`, `s3-bucket` | `storage` | An S3 server (SeaweedFS) on `127.0.0.1:8333`, and a one-shot step that creates the bucket `bast-dev`. Data is in the `s3` volume. |

Only the app and the S3 API publish a port, and both are bound to `127.0.0.1`, so nothing else on your
network can reach the stack. Every third-party image is pinned by digest. The services that run your
image (`app`, `migrate`, `worker`, `scheduler`) drop every Linux capability (`cap_drop: [ALL]`) and
cannot gain privileges (`no-new-privileges`). `docker compose down -v` removes the containers and their
volumes.

With `--database mysql` the database is MySQL. `sqlite`, `mssql` and `oracle` are refused, because
Compose has no database server for SQLite and the image has no driver for the other two; see
[SQL Server](#sql-server-and-oracle).

### Settings you can change

The passwords have development defaults. Set them in your shell, or in the `.env` next to
`compose.yaml`, to change them:

| Variable | Default | Used for |
|---|---|---|
| `APP_KEY` | none, required | The app's signing key. |
| `DB_PASSWORD` | `change-me` | The database user's password, and the one in `DATABASE_URL`. |
| `DB_ROOT_PASSWORD` | `change-me` | MySQL's root password (`--database mysql`). |
| `REDIS_PASSWORD` | `change-me` | Redis's password, and the one in `REDIS_URL`. |
| `S3_SECRET` | `change-me` | The S3 server's secret key, and the one the app uses. |

`DB_PASSWORD` and `REDIS_PASSWORD` are placed into URLs as they are, so they may use **only letters,
digits and `-`, `.`, `_`, `~`**. A password with `@`, `/`, `:`, `%` or `#` in it breaks the URL.

Compose passes the app its settings as environment variables, never the whole `.env`. Anything else you
need (`MAIL_*`, a `STORAGE_DISK`, `CORS_ALLOWED_ORIGINS`) goes in a `compose.override.yaml`, which Compose
merges in and `panther docker --force` never touches. `.dockerignore` keeps it out of the image, so a key
in it stays on your machine:

```yaml
# compose.override.yaml
services:
  app:
    environment:
      MAIL_MAILER: console
```

The `x-app` block in `compose.yaml` is shared by `app`, `migrate`, `worker` and `scheduler`. An
override for a setting the worker also needs has to name that service too.

## The cache in the stack

With the `cache` feature, the stack runs `redis` and sets `CACHE_STORE=redis` with `REDIS_URL`. With a
`config/cache.py`, it sets no `CACHE_STORE`, because `redis` would name none of that file's stores and the
app would refuse to start. Name its default store in `compose.override.yaml`, as `panther docker` prints;
its redis stores without a `url` of their own reach the `redis` service through `REDIS_URL`:

```yaml
# compose.override.yaml
services:
  app:
    environment:
      CACHE_STORE: main
```

## OAuth in the stack

With the `oauth` feature, every service refuses to start without `OAUTH_CONSENT_URL`, `migrate` included,
and `compose.yaml` does not set it. Set it, and the public https `APP_URL` if you need one, for each service
that shares the `x-app` block:

```yaml
# compose.override.yaml
services:
  app:
    environment:
      OAUTH_CONSENT_URL: http://localhost:3000/connect
  migrate:
    environment:
      OAUTH_CONSENT_URL: http://localhost:3000/connect
```

Add `worker` and `scheduler` the same way when the stack runs them.

## S3 in the stack

With the `storage` feature, the stack runs an S3 server so uploads and links work on your machine. Two
rules explain how it is wired.

**Plain http to a Compose service is a development-only setting.** Bast refuses an S3 endpoint that is
not `https`, except to `localhost`, so a password never crosses a network in the clear. The app reaches
the S3 server as `http://s3:8333`, which is a host on a Docker network, not `localhost`. Compose
therefore sets `STORAGE_ALLOW_HTTP_ENDPOINT=true`. Bast honours that setting **only when `DEBUG=true`**:
with `DEBUG` off, startup refuses it.

```text
$ DEBUG=false STORAGE_ALLOW_HTTP_ENDPOINT=true panther run
Usage: panther run [OPTIONS]
Try 'panther run --help' for help.

Error: Importing app module 'app' failed: invalid settings for storage_allow_http_endpoint (values withheld)
```

The message names the setting and withholds every value. Remove `STORAGE_ALLOW_HTTP_ENDPOINT`, or use an
`https` endpoint. A production S3 endpoint keeps the normal rule.

**Links must open in your browser.** The app signs a link with the address it reaches the server at
(`http://s3:8333`), which your browser cannot resolve. `SPACES_PUBLIC_ENDPOINT` (or the disk option
`public_endpoint`) sets the address the link is signed for instead: `http://localhost:8333`, the port the
stack published. It is used only for links; the app still talks to `s3:8333`. It follows the same https
rule as the endpoint.

Without `config/storage.py`, Compose configures the settings-only `spaces` disk for you:

| Setting | Value in the stack |
|---|---|
| `STORAGE_DISK` | `spaces` |
| `SPACES_ENDPOINT` | `http://s3:8333` |
| `SPACES_PUBLIC_ENDPOINT` | `http://localhost:8333` |
| `SPACES_REGION` | `us-east-1` |
| `SPACES_BUCKET` | `bast-dev` |
| `SPACES_PATH_STYLE` | `true` |
| `SPACES_KEY`, `SPACES_SECRET` | `bastadmin`, and `S3_SECRET` |
| `STORAGE_ALLOW_HTTP_ENDPOINT` | `true` |

### If you have `config/storage.py`

Then you define the disks, so Compose sets no `STORAGE_DISK` or `SPACES_*`. It gives the containers the
server's address as `DEV_S3_*` variables, and `panther docker` prints a snippet for the end of
`config/storage.py`. The disk it defines exists only inside Compose, so the same file works unchanged
elsewhere:

```text
config/storage.py exists, so compose.yaml sets no STORAGE_DISK or SPACES_* settings; it gives the app the s3 service as DEV_S3_* variables. To use it, add these lines at the end of config/storage.py (the disk exists only inside Compose):

import os  # (with the other imports)

# The local S3 server of compose.yaml (`panther docker`), when running there.
if all(os.environ.get(name) for name in ("DEV_S3_ENDPOINT", "DEV_S3_PUBLIC_ENDPOINT", "DEV_S3_BUCKET", "DEV_S3_KEY", "DEV_S3_SECRET")):
    disks["compose-s3"] = {
        "driver": "s3",
        "bucket": os.environ["DEV_S3_BUCKET"],
        "region": "us-east-1",
        "endpoint": os.environ["DEV_S3_ENDPOINT"],
        "public_endpoint": os.environ["DEV_S3_PUBLIC_ENDPOINT"],
        "path_style": True,
        "key": os.environ["DEV_S3_KEY"],
        "secret": os.environ["DEV_S3_SECRET"],
    }

and make it the default in Compose with a compose.override.yaml (`--force` leaves that file alone):

services:
  app:
    environment:
      STORAGE_DISK: compose-s3
(add worker and scheduler the same way when compose.yaml has them)
```

Choosing the disk in `compose.override.yaml` and not in `config/storage.py` keeps your production
default (`STORAGE_DISK`) out of the development stack. See [Storage](../features/storage.md) for the
disk options.

### MinIO

The stack runs SeaweedFS, because it is the server Bast's own tests run against. Any S3-compatible
server takes the same settings: MinIO works the same way (path-style addressing, an http endpoint
allowed by `STORAGE_ALLOW_HTTP_ENDPOINT` in development). To use it, replace the `s3` and `s3-bucket`
services in your own copy of the file and keep the `SPACES_*` values. The generated file and its tests
cover SeaweedFS only.

## Build and run the image

The image does not need Compose. Build it from the project's root:

```sh
docker build -t notes .
```

Run it with its settings as environment variables. The image never contains `.env`, `APP_KEY` or a
password:

```sh
docker run --rm -p 8000:8000 -e APP_KEY="$APP_KEY" notes
```

For a real deployment, pass every setting the app needs (`DATABASE_URL`, `REDIS_URL`, `APP_URL`, ...)
from your platform's secret store; see [Configuration and secrets](../deployment/configuration.md).
Leave `DEBUG` unset. Then:

- **Run the migrations as a release step, once**, in a one-off container of the same image, before the
  new version takes traffic:

    ```sh
    docker run --rm -e APP_KEY="$APP_KEY" -e DATABASE_URL="$DATABASE_URL" notes panther migration:run
    ```

    ```text
    Migrated to head
    ```

    Do not run them from the app's start command: two replicas would race.
- **Run the worker and the scheduler from the same image**, with another command
  (`panther worker`, `panther scheduler`). Run as many workers as the load needs. The scheduler is safe
  to run more than once: each fire is queued once. The image's `HEALTHCHECK` asks for the web app, which
  a worker does not serve, so replace it, or a worker is marked unhealthy (and Swarm restarts it):

    ```sh
    docker run -d -e APP_KEY="$APP_KEY" -e REDIS_URL="$REDIS_URL" \
      --health-cmd "python -m bast.health --heartbeat /tmp/worker.heartbeat --max-age 60" \
      notes panther worker --heartbeat /tmp/worker.heartbeat
    ```

    or pass `--no-healthcheck` when your platform watches the process another way.
- **Harden the container.** The image runs as a non-root user. Your platform can go further: run with a
  read-only root filesystem (`--read-only`) and a `tmpfs` on `/tmp` (where the heartbeats go), with a
  writable volume on `/app/storage` if you use the `local` disk; drop every capability
  (`--cap-drop ALL`; the app needs none to listen on 8000); and forbid gaining privileges
  (`--security-opt no-new-privileges:true`). The generated `compose.yaml` does the last two.
- **Put a reverse proxy with HTTPS in front.** The image speaks plain HTTP. See
  [Reverse proxy and HTTPS](../deployment/reverse-proxy.md).

## Health checks for workers and schedulers

The web app answers `GET /health`, so the image's `HEALTHCHECK` is a request to it. A worker or a
scheduler has no port, so they write a **heartbeat** instead: with `--heartbeat PATH` (or the
`BAST_HEARTBEAT_FILE` variable) each touches the file when it starts and every 10 seconds after, from a
task on its event loop. `python -m bast.health --heartbeat PATH` (the same check as
`panther health --heartbeat PATH`) exits 0 when the file was touched in the last `--max-age` seconds
(60 by default). It loads only the standard library, so it starts fast: about 0.07 s of CPU.

The generated `compose.yaml` wires it for both, with the heartbeat in `/tmp`:

```yaml
  worker:
    command: ["panther", "worker", "--heartbeat", "/tmp/worker.heartbeat"]
    healthcheck:
      test: ["CMD", "python", "-m", "bast.health", "--heartbeat", "/tmp/worker.heartbeat", "--max-age", "60"]
      interval: 30s
      timeout: 5s
      start_period: 20s
      start_interval: 1s
      retries: 3
```

Because the image's `HEALTHCHECK` asks for the web app, which a worker does not serve, Compose
replaces it for the worker and the scheduler as above. Do the same on your platform: some platforms
ignore the image's `HEALTHCHECK` and want their own probe, such as a command probe running
`python -m bast.health --heartbeat ...`. Without `--heartbeat` a worker writes nothing, as before.

A heartbeat proves the process's event loop is turning, and nothing more. It does not check Redis or the
jobs themselves: a job that hangs while awaiting something leaves the loop turning, and the heartbeat
fresh. A worker whose loop is blocked for longer than `--max-age` (a job that does blocking work on the
loop) shows as unhealthy; so does one that has stopped. A worker that is shutting down and finishing
jobs keeps beating. With the generated settings a stuck worker is marked unhealthy about two minutes
after it stalls.

**Unhealthy does not mean restarted.** Docker and Compose only mark the container `unhealthy`; neither
restarts it for that (a `restart:` policy acts only when the process exits). An orchestrator that acts
on health (Swarm, or your platform's own probes) does, or you restart it yourself. See [Observability](../deployment/observability.md#health-checks-for-workers-and-schedulers).

## SQL Server and Oracle

`panther docker` refuses them, and the image does not carry their drivers:

```text
Usage: panther docker [OPTIONS]
Try 'panther docker --help' for help.

Error: --database: SQL Server needs Microsoft's ODBC driver in the image, which the generated Dockerfile does not install; use postgres or mysql.
```

For SQL Server, install Microsoft's ODBC Driver 18 in the run stage of the `Dockerfile` yourself, from
Microsoft's instructions (it needs a root step before `USER 10001:10001`), and point `DATABASE_URL` at
your server. See [Connect SQL Server](connect-sql-server.md). `panther docker --force` would overwrite
that edit: keep your changes in a copy, or do not re-run it. SQLite needs no server and runs inside the
app's own container; its file is lost with the container unless you mount a volume.

## Official image: not yet

Bast does not publish a Docker image, and `panther docker` does not assume one. The generated
`Dockerfile` builds on the official `python` image, pinned by digest, and installs your app and its
locked dependencies, Bast included.

**Why.** An image of Bast alone would not run an app, because what an app needs is its own code and
its locked dependencies. So Bast comes into your image the way your `pyproject.toml` asks for it: from
PyPI at the pinned release (`Bast[sqlite]==2.0.0a1`, as `panther new` writes it), or, for a project made
by a development build, from its GitHub repository at the commit `uv.lock` pins. The `Dockerfile` installs
git only in that second case. Nothing is published, signed or pushed to a registry for Bast, and no
registry account exists for it.

**The later path.** There is now a release to put in an image (`2.0.0a1`), but no official image yet.
If one is published, the decisions still to make are:

- **A registry:** which one, and who may push to it. This has not been chosen.
- **Signing:** keyless signing with cosign, so the image is tied to the CI run that built it and there is
  no long-lived signing key to guard, and a documented command to verify the signature.
- **Tags:** semantic-version tags (`2.0.0`, `2.0`), and the image digest published with every release so
  that a deployment can pin it, never a floating tag such as `latest` alone.

Until then, build your own image from the generated `Dockerfile`. It is the image the tests in
`tests/docker/` build and run.

## Verify

```sh
docker compose ps --all
```

Every long-running service (`app`, `db`, `redis`, `s3`, and `worker` and `scheduler` when present)
should be `healthy`. `migrate` and `s3-bucket` run once and show as `exited` with code 0. Then:

```sh
curl -s localhost:8000/health
```

```text
{"status":"ok"}
```

Make a real call, such as `POST /api/auth/register` with the `auth` feature, which needs the database.
Read the worker's and scheduler's logs with `docker compose logs worker scheduler`.

The repository's own tests build the generated files and bring up the stack for real, on PostgreSQL and
on MySQL: the image runs as user 10001 with no `.env` in it and becomes healthy; the stack comes up with
the app, worker, scheduler, database, Redis and S3 healthy, a user registers, and an upload through a
signed link is read back. They also check that a `compose.override.yaml` and credential files in the
project stay out of the image, and that `PORT` moves the server and its health check. They run in CI
(`pytest -m docker`, with `BAST_DOCKER_TESTS=1`).

## Not covered here

- **HTTPS and a public address.** See [Reverse proxy and HTTPS](../deployment/reverse-proxy.md).
- **A production database, Redis and bucket.** The stack's are for development. Point `DATABASE_URL`,
  `REDIS_URL` and the storage settings at your managed services, and do not run `compose.yaml` in
  production.
- **Backups** of the `db` and `s3` volumes, and Redis persistence.
- **Secrets.** Environment variables are visible to anyone who can run `docker inspect`. Use your
  platform's secret store for `APP_KEY` and the passwords.
- **Refreshing the pinned digests.** The images are pinned when `panther docker` is released. The
  repository's `scripts/docker-digests` updates them in the templates; it is a maintainer's tool, run
  by hand. For your own `Dockerfile`, change the digest when you want a newer base.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `Error: Dockerfile, .dockerignore, compose.yaml already exist; nothing was written. Pass --force to replace them.` | The files are there, and `panther docker` will not overwrite yours. Review them, then pass `--force`. `compose.override.yaml` is never touched |
| There is no `config/app.py` here | Run `panther docker` in the folder that holds `config/app.py` |
| The build stops at the dependencies step, or `uv sync --locked` says the lock needs updating | There is no `uv.lock`, or it is older than `pyproject.toml`. Run `uv lock` and commit it |
| `panther docker` printed a `uv add` line | The Bast requirement in `pyproject.toml` lacks extras the features need, or asks for no version and has no source (PyPI would give the old 1.x). Run the line, then `uv lock` |
| `uv lock` or the build picks Bast 1.x | The requirement is a bare `Bast[...]`. Pin the release: `Bast[sqlite]==2.0.0a1` |
| The build cannot clone Bast | The project takes Bast from GitHub (a `[tool.uv.sources]` entry from a development build) at the locked commit. It needs network access, and the commit must be on GitHub. Pin `rev` in `[tool.uv.sources]`, or depend on a release from PyPI instead |
| `required variable APP_KEY is missing a value` | Compose has no `APP_KEY`. Export it, or put it in a `.env` next to `compose.yaml` (`panther generate:key`) |
| `429 Too Many Requests` or `toomanyrequests` while pulling an image | Docker Hub limits anonymous pulls. Wait, or log in to Docker Hub yourself and run again |
| `Could not reach the database` in the app's log | The URL is wrong, often a `DB_PASSWORD` with a character outside letters, digits and `- . _ ~`. Use only those |
| `migrate` exits non-zero and the app never starts | Read `docker compose logs migrate`. The app waits for it to succeed |
| `worker` or `scheduler` is `unhealthy` | The heartbeat file is missing or older than 60 seconds: read `docker compose logs worker`. A worker that cannot reach Redis exits at start-up instead |
| `Unhealthy: the heartbeat ... is stale` or `is missing` | What `panther health --heartbeat` prints when the process stopped or never started, or `--heartbeat` was not given to it |
| `The heartbeat directory ... does not exist` | `--heartbeat` names a directory that is not there. Use a path in `/tmp` or create the directory |
| `No module named bast.health`, or `No such option: --heartbeat` | `uv.lock` pins a Bast older than `panther docker`. Move the pin in `pyproject.toml` (or the `rev` in `[tool.uv.sources]`), run `uv lock --upgrade-package bast`, then build again |
| A worker run with `docker run` is `unhealthy` | It kept the image's web `HEALTHCHECK`. Pass `--health-cmd "python -m bast.health --heartbeat ..."` or `--no-healthcheck`; see [Build and run the image](#build-and-run-the-image) |
| `config/schedule.py has no entries, so compose.yaml has no scheduler` | The schedule is empty, and a scheduler would exit at start. Add entries, then run `panther docker --force` |
| `compose.yaml is a directory; remove it first. Nothing was written.` | Something other than a file is in the way, or the file or folder is not writable. Fix it and run again: nothing was changed |
| `SPACES_ENDPOINT must be an https URL ...` | An `http` S3 endpoint outside `localhost` without `STORAGE_ALLOW_HTTP_ENDPOINT=true` and `DEBUG=true`. In production use an `https` endpoint |
| `invalid settings for storage_allow_http_endpoint (values withheld)` at start-up | `STORAGE_ALLOW_HTTP_ENDPOINT=true` without `DEBUG=true`. Remove it in production, or set `DEBUG=true` in development |
| A download link does not open in the browser | The link was signed for `http://s3:8333`. Set `SPACES_PUBLIC_ENDPOINT` (or the disk's `public_endpoint`) to `http://localhost:8333` |
| `port is already allocated` on 8000 or 8333 | Another process uses it. Stop it, or change the port in `compose.override.yaml` with `ports: !override` (Compose 2.24 or later) |
| `docker compose` says the app is `unhealthy` | The `/health` call failed. Read `docker compose logs app`. Compose does not restart it for that |
| A migration is "not found" in the container | `migrations/` is not in the image, or `.dockerignore` excludes it |
| An older project has no `pyproject.toml` | `panther new` now writes one. Add one by hand with the pinned `Bast` requirement shown in a new project (`Bast[sqlite]==2.0.0a1`), then `uv lock` |

## Related

- [`panther docker`](../cli/commands.md#docker) and [`panther health`](../cli/commands.md#health)
- [Deploying](../deploying.md)
- [Production checklist](../deployment/checklist.md)
- [Storage](../features/storage.md)
- [Connect PostgreSQL](connect-postgres.md)
- [Run a background job](background-job.md) and [Schedule a recurring job](recurring-job.md)
