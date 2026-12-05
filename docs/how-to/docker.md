# Deploy with Docker

Bast does not ship an image. This page writes a Dockerfile for your app, and a Compose file that runs
the web app, a worker, the scheduler, PostgreSQL and Redis together. It is a starting point for a single
host or for trying the shape of a deployment. It is not a production platform: put a reverse proxy with
HTTPS in front of it, and read [Deploying](../deploying.md) and the
[production checklist](../deployment/checklist.md) first.

## Before you start

- A Bast project with committed migrations (`migrations/versions/`), and `jobs` in its features if you
  want the worker and scheduler.
- Docker with the Compose plugin.
- An `APP_KEY`: at least 32 bytes, kept secret (rotate it with `panther key:rotate`). `panther generate:key` writes one into `.env`.
- A commit of Bast to install. Bast is not on PyPI, so the image installs it from its GitHub
  repository. Pin a commit, not a branch.

## Steps

1. **Write the Dockerfile**, in the project root:

    ```dockerfile
    # Dockerfile
    FROM python:3.13-slim

    # Bast is not on PyPI: install it from a commit of its repository (pin a commit, not a branch).
    ARG BAST_REF=main
    RUN pip install --no-cache-dir "Bast[postgres,auth,jobs] @ https://github.com/moluwole/Bast/archive/${BAST_REF}.zip"

    RUN useradd --create-home app
    WORKDIR /app
    COPY --chown=app:app . /app
    USER app

    EXPOSE 8000
    # Bind 0.0.0.0: the default, 127.0.0.1, is not reachable from outside the container.
    CMD ["panther", "run", "--host", "0.0.0.0", "--port", "8000"]
    ```

    Choose the extras your app needs (`postgres`, `mysql`, `auth`, `jobs`, `s3`). SQL Server needs
    Microsoft's ODBC driver installed in the image as well; add it to the Dockerfile from Microsoft's
    instructions. Build with `--build-arg BAST_REF=<commit>` to pin Bast. The app runs as a non-root user.

2. **Keep local files out of the image** with a `.dockerignore`:

    ```text
    # .dockerignore
    .env
    .venv/
    __pycache__/
    *.db
    .git/
    ```

    `.env` stays out of the image so a secret is never baked in. Compose passes settings as environment
    variables instead.

3. **Write the Compose file:**

    ```yaml
    # docker-compose.yml
    x-app: &app
      build: .
      environment: &env
        APP_KEY: ${APP_KEY:?run `panther generate:key` or export APP_KEY}
        APP_URL: http://localhost:8000
        DATABASE_URL: postgresql+asyncpg://notes:${POSTGRES_PASSWORD:-change-me}@db:5432/notes
        DATABASE_LOCK_TIMEOUT: "10"
        QUEUE_DRIVER: redis
        REDIS_URL: redis://redis:6379/0
      depends_on:
        db:
          condition: service_healthy
        redis:
          condition: service_healthy

    services:
      app:
        <<: *app
        ports:
          - "8000:8000"
        healthcheck:
          test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"]
          interval: 10s
          timeout: 3s
          retries: 5

      worker:
        <<: *app
        command: ["panther", "worker"]

      scheduler:
        <<: *app
        command: ["panther", "scheduler"]

      db:
        image: postgres:16
        environment:
          POSTGRES_USER: notes
          POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-change-me}
          POSTGRES_DB: notes
        volumes:
          - db-data:/var/lib/postgresql/data
        healthcheck:
          test: ["CMD-SHELL", "pg_isready -U notes -d notes"]
          interval: 5s
          timeout: 3s
          retries: 10

      redis:
        image: redis:7-alpine
        volumes:
          - redis-data:/data
        healthcheck:
          test: ["CMD", "redis-cli", "ping"]
          interval: 5s
          timeout: 3s
          retries: 10

    volumes:
      db-data:
      redis-data:
    ```

    - Compose reads `APP_KEY` from your shell or a `.env` file **next to the Compose file**. That file is
      Compose's own, outside the image. Without `APP_KEY`, `docker compose` refuses to start and prints the
      hint.
    - Change `POSTGRES_PASSWORD` from `change-me` before you use this for anything real, and give Redis a
      password if it is reachable from anywhere but this network.
    - `DATABASE_LOCK_TIMEOUT` bounds lock waits on PostgreSQL, so a stuck transaction cannot hang requests.
    - The `/health` check answers without touching the database, so it shows the process is up, not that
      the database works.
    - `jobs` needs the worker. Drop the `worker`, `scheduler` and `redis` services, and `QUEUE_DRIVER` and
      `REDIS_URL`, if your app does not use `jobs`.

4. **Build and start the database and the app:**

    ```sh
    docker compose up -d --build db redis app
    ```

5. **Run the migrations once**, in a one-off container, before the first real traffic and after every
   release that adds one:

    ```sh
    docker compose run --rm app panther migration:run
    ```

    ```text
    Migrated to head
    ```

    Do not run migrations from the app's start-up command. Run them as a step of your release, once, so two
    replicas do not race.

6. **Start the worker and the scheduler:**

    ```sh
    docker compose up -d worker scheduler
    ```

    Run one worker process per group of queues you need, and as many as the load wants. The scheduler is
    safe to run more than once: each fire is claimed in Redis, and only one process queues the job.

## Verify

```sh
docker compose ps --format 'table {{.Service}}\t{{.Status}}'
```

```text
SERVICE     STATUS
app         Up 15 seconds (healthy)
db          Up 20 seconds (healthy)
redis       Up 20 seconds (healthy)
scheduler   Up 6 seconds
worker      Up 6 seconds
```

```sh
curl -s localhost:8000/health
```

```text
{"status":"ok"}
```

Then make a real call: register a user with `POST /api/auth/register`, which needs the database, and
read the worker's and scheduler's logs with `docker compose logs worker scheduler`:

```text
scheduler-1  | Scheduler serving 1 entry
scheduler-1  | queued summarise-work as job Nsn2mpeaBjoKg0dyVIcFfU
```

This stack was built and run to check this page: the image built, the migration ran, all five services
came up, `/health` answered, a user registered, and the worker and scheduler logged jobs.

## Not covered here

- **HTTPS and a public address.** The app speaks plain HTTP on port 8000. Put a reverse proxy in front;
  see [Reverse proxy and HTTPS](../deployment/reverse-proxy.md).
- **Backups** of the `db-data` volume, and Redis persistence settings.
- **Scaling and a managed database.** Point `DATABASE_URL` at a managed PostgreSQL instead of the `db`
  service, and remove `db` from the file.
- **Secrets.** Environment variables in a Compose file are visible to anyone who can run
  `docker inspect`. Use your platform's secret store for `APP_KEY` and the database password.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `required variable APP_KEY is missing a value: run panther generate:key or export APP_KEY` | Compose has no `APP_KEY`. Export it, or put it in a `.env` next to the Compose file |
| `Could not reach the database: ... (details withheld ...)` in the app's log | `db` was not ready, or `DATABASE_URL` is wrong. The `depends_on` health check normally prevents the first |
| The app answers on the container's port but not from the host | It is bound to `127.0.0.1`. Keep `--host 0.0.0.0` in the `CMD` |
| `docker compose` says the app is `unhealthy` | The `/health` call failed. Read `docker compose logs app` |
| Jobs are queued and never run | The `worker` service is not running, or it serves other queues |
| `'jobs' needs REDIS_URL` | `REDIS_URL` is not set on that service. The `&env` block applies to all three |
| A migration is "not found" in the container | `migrations/` is not in the image, or `.dockerignore` excludes it |

## Related

- [Deploying](../deploying.md)
- [Production checklist](../deployment/checklist.md)
- [Connect PostgreSQL](connect-postgres.md)
- [Run a background job](background-job.md) and [Schedule a recurring job](recurring-job.md)
