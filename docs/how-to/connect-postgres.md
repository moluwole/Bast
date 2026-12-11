# Connect PostgreSQL

Bast reads the database from one setting, `DATABASE_URL`. This page points an app at PostgreSQL,
creates its tables and checks the connection. PostgreSQL 16 is the version the whole test suite runs
on; 12 is the oldest Bast supports.

## Before you start

- An app with the `database` feature on (`features = ["database", ...]` in `config/app.py`).
- A PostgreSQL server, a database, and a role that can create tables in it.
- The async driver, which comes with the `postgres` extra.

## Steps

1. **Install the driver** with the Bast version you use:

    ```sh
    pip install "Bast[postgres]==2.0.0a1"
    ```

    In a checkout of Bast: `pip install -e ".[postgres]"`.

    Add `auth`, `jobs` and any other extras your app uses, for example `".[postgres,auth,jobs]"`. The
    `postgres` extra installs `asyncpg`.

2. **Set `DATABASE_URL`** in `.env` (or in the real environment, which wins over `.env`):

    ```sh
    DATABASE_URL=postgresql+asyncpg://notes:change-me@localhost:5432/notes
    ```

    The scheme must be `postgresql+asyncpg`. A plain `postgresql://` URL names a synchronous driver,
    and Bast stops at start-up and says so. Percent-encode the whole user name and the whole password
    (`urllib.parse.quote_plus`): a raw `@`, `#` or `?` in either, a `/` in the user name, or an `@`
    in a query value is refused at start-up. See
    [Database notes](../features/database.md#database-notes).

3. **Bound lock waits.** PostgreSQL waits for a row lock with no limit by default, so one stuck
   transaction can hang every request that needs the same rows. Until you set a limit, every start
   logs this warning:

    ```text
    DATABASE_LOCK_TIMEOUT is not set: on PostgreSQL a statement waits for a lock with no limit, so a stuck transaction can hang requests. Set it (in seconds) to bound lock waits
    ```

    Set it in production:

    ```sh
    DATABASE_LOCK_TIMEOUT=10
    ```

    Bast sets PostgreSQL's `lock_timeout` on every new connection. A request whose lock wait times out
    is rolled back and answered as `busy`: REST `503` with `Retry-After: 1`, GraphQL error code
    `busy`. The client may retry it.

4. **Create the tables.** The first migration creates your models' tables and, with `auth`, the
   account tables:

    ```sh
    panther migration:create -m "start"
    panther migration:run
    ```

    ```text
    Created migrations/versions/20261205_12b327532743_start.py
    Migrated to head
    ```

    A failed migration on PostgreSQL rolls back whole, because PostgreSQL's DDL is transactional.

5. **Start the app:**

    ```sh
    panther run
    ```

## Verify

```sh
curl -s localhost:8000/health
```

```text
{"status":"ok"}
```

`/health` answers without touching the database, so it proves the app started, not that the database
answers. Use a real call: register a user (with `auth` on) or `GET /api/<plural>` for an exposed
model.

You can also ask PostgreSQL what Bast created:

```sh
psql "postgresql://notes:change-me@localhost:5432/notes" -c '\dt'
```

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | none | the database. Required by `database` |
| `DATABASE_POOL_SIZE` | `5` | connections each process keeps open |
| `DATABASE_MAX_OVERFLOW` | `10` | extra connections the pool may open under load |
| `DATABASE_POOL_RECYCLE` | `1800` | seconds before a pooled connection is replaced; `-1` turns it off |
| `DATABASE_POOL_PRE_PING` | `true` | test a pooled connection before each use |
| `DATABASE_POOL_TIMEOUT` | `30` | seconds a request waits for a free connection |
| `DATABASE_LOCK_TIMEOUT` | unset | seconds a statement may wait for a lock |

The pool is per process: the web app, `panther worker` and `panther scheduler` each have their own,
so size the server's `max_connections` for all of them together. A bad value (a pool size of `0`)
stops the app at start-up. See [the settings reference](../reference/settings.md).

TLS options belong in the URL's query string, where asyncpg reads them (`?ssl=require`). Bast passes
the query to the driver as it is.

## What differs between databases

Bast makes strings compare the same way on every database where it can: PostgreSQL's behaviour is
the model, and the others are made to match it. Where they cannot match, the difference is real:

- **Trailing spaces.** PostgreSQL and SQLite treat `'a'` and `'a '` as different; MySQL, MariaDB and
  SQL Server treat them as equal. Do not rely on a trailing space to tell two values apart.
- **`contains` is case-insensitive** on every database (it is `ILIKE` here).
- **Nulls sort last** in `order_by`, either direction, on every database. On PostgreSQL an index built
  with the same ordering can serve the sort.
- **A unique or indexed `str` needs `max_length`**, at most 768 characters (766 on a model that has an
  `organization_id`). The limit comes from MySQL's index size, and Bast checks it on every database so
  a project can move between them.
- **SQLite** is for development and tests: one writer at a time. Do not run production on it.

See [the database feature page](../features/database.md) for the whole list.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `DATABASE_URL: 'postgresql' is synchronous, and Bast needs an async driver: use postgresql+asyncpg://` | The URL has no `+asyncpg`. Change the scheme |
| `'database' needs: pip install 'Bast[postgres]' (DATABASE_URL uses asyncpg)` | The driver is not installed. Install the `postgres` extra |
| `Could not reach the database: ConnectionRefusedError (details withheld: they may contain the database URL)` | Nothing listens on that host and port. Bast names the error's class and hides its text, because the text can hold the URL. Check the host, port and that the server accepts connections from this machine |
| `Could not reach the database: DBAPIError (details withheld ...)` | The server answered and refused: a wrong password, role or database name. Try the same URL with `psql` |
| `DATABASE_URL is not set: the 'database' feature needs it (set it in the environment or .env)` | The setting is missing, or the app was started in a directory without your `.env` |

## Related

- [Connect MySQL or MariaDB](connect-mysql.md) and [Connect SQL Server](connect-sql-server.md)
- [Deploy with Docker](docker.md): an app, a worker and PostgreSQL together
- [Testing a Bast app](../testing/index.md#the-test-database): run your suite on PostgreSQL too
- [Settings reference](../reference/settings.md)
