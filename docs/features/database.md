# Database

The `database` feature gives you **models** (`bast.Model`), the query API, one session and one
transaction per action, **record parameters** on actions (an action that takes an `Order` is handed
the loaded, policy-checked record), and the `panther migration:*` commands. Turn it on when your app
stores anything. Everything that stores data in Bast ([auth](auth.md), [organizations](organizations.md),
[audit](audit.md)) sits on top of it.

## Turning it on

You need three things: the feature in `config/app.py`, the install extra for your database, and
`DATABASE_URL`.

```python
# config/app.py
features = ["database"]
```

```sh
pip install "Bast[sqlite]==2.0.0a1"   # or [postgres], [mysql], [mssql] or [oracle]
export DATABASE_URL=sqlite+aiosqlite:///app.db
```

See [Installation](../get-started/installation.md) for the other ways to install, a checkout included.
Without `DATABASE_URL`, the app refuses to start with `DATABASE_URL is not set: the 'database' feature
needs it (set it in the environment or .env)`. The full list of settings is [at the end of this page](#settings).

## A basic example

A model is a class: its annotations are its columns. A string that must be unique needs a
`max_length` (see [below](#a-unique-or-indexed-string-needs-max_length)).

```python
# models.py
from bast import Model, field


class Customer(Model):
    name: str
    email: str = field(unique=True, max_length=320)
```

Outside an action (a script, a seed) open a context to get a session and a transaction, and use
the query API. This script ran against SQLite and printed `['Ada', 'ADA Lovelace', 'Granada']` and `3`:

```python
# seed.py
import asyncio

import bast

from app import app
from models import Customer


async def main() -> None:
    async with bast.context(actor=bast.system("seed"), org=None, label="seed"):
        await Customer(name="Ada", email="ada@example.com").save()
        await Customer(name="Granada", email="granada@example.com").save()
        found = await Customer.where(name__contains="ada").get()   # "Ada" and "Granada"
        print([c.name for c in found], await Customer.where(name__contains="ada").count())


asyncio.run(main())
```

In an action, the context is already open, and a parameter typed as a model is a **record
parameter**: Bast loads the record (in the caller's organization, when `organizations` is on) and
checks the policy against it before `handle` runs. The shop's `ApproveOrder` takes `order: Order`:

```python title="examples/shop/actions.py"
--8<-- "examples/shop/actions.py:events-approve-order"
```

If the order does not exist (or belongs to another organization) the caller gets `not_found` and
`handle` never runs. [Models](../models.md) and [actions](../actions.md) cover the rest of the API.

## How it works

Every action runs in **one transaction**: the pipeline opens a session, loads the record parameters,
checks the policy, runs `handle`, then commits; an error rolls the whole thing back. The audit entry
and [events](events.md) come after the commit. A non-mutating action (`mutates = False`) runs
read-only: a write in it is refused.

A model is registered when its class is defined and mapped to a table when the app is built
(`Bast(...)` configures the registry once the feature list is known). A project that defines a
`Model` while `database` is off is refused at start-up. `bast.context(...)` outside an action gives
a session the same way and records one audit entry (if `audit` is on and something was written).

Bast runs on any async SQLAlchemy database. Four databases (MySQL and MariaDB counted as one) are
**supported**: the whole test suite runs on each of them, on every change. Everything else is **best-effort**.

## Supported databases

| Database | `DATABASE_URL` | Install | Tier |
|---|---|---|---|
| PostgreSQL 16 | `postgresql+asyncpg://user:password@host/dbname` | `pip install "Bast[postgres]"` (asyncpg) | supported |
| MySQL 8.4 | `mysql+asyncmy://user:password@host/dbname?charset=utf8mb4` | `pip install "Bast[mysql]"` (asyncmy, cryptography) | supported |
| MySQL 8.4, aiomysql driver | `mysql+aiomysql://user:password@host/dbname?charset=utf8mb4` | `pip install "Bast[mysql]"` (installs asyncmy, not aiomysql: add `aiomysql` yourself) | best-effort: the suite runs on asyncmy |
| MariaDB 11.4 | `mariadb+asyncmy://user:password@host/dbname?charset=utf8mb4` | `pip install "Bast[mysql]"` | supported |
| SQL Server 2022 | `mssql+aioodbc://user:password@host:1433/dbname?driver=ODBC+Driver+18+for+SQL+Server` | `pip install "Bast[mssql]"` (aioodbc), plus Microsoft's ODBC driver on the machine | supported |
| SQLite | `sqlite+aiosqlite:///app.db` | `pip install "Bast[sqlite]"` (aiosqlite) | supported, for development and tests: one writer |
| Oracle | `oracle+oracledb://user:password@host:1521/?service_name=NAME` | `pip install "Bast[oracle]"` (oracledb) | best-effort |
| CockroachDB, others | the dialect's own async URL | install the dialect and its driver yourself | best-effort |

- Every extra is `database` plus a driver: `postgres` (asyncpg), `sqlite` (aiosqlite), `mysql`
  (asyncmy and `cryptography`, which MySQL 8's default `caching_sha2_password` login needs),
  `mssql` (aioodbc) and `oracle` (oracledb). `Bast[all]` has `postgres`, `sqlite` and `mysql`; it does
  not include `mssql` or `oracle`.
- A URL whose scheme is in the table gets the friendly message when its driver is missing
  (`'database' needs: pip install 'Bast[mysql]' (DATABASE_URL uses asyncmy)`). Any other scheme
  is passed to SQLAlchemy as it is. If SQLAlchemy has no dialect for it, or the driver is synchronous
  (`sqlite://`, `postgresql://`), start-up stops with a message that names the scheme, never the URL, and
  what to change (`no SQLAlchemy dialect for 'cockroachdb+asyncpg': install sqlalchemy-cockroachdb`;
  `'sqlite' is synchronous ...: use sqlite+aiosqlite://`).
- Best-effort means the code is written to work there, but nothing tests it: you may meet a bug
  that the supported databases do not have. Bug reports are welcome.
- A MySQL or MariaDB URL with no `charset` gets `charset=utf8mb4` (the app, workers and
  `panther migration:*` alike). One that names another charset (`utf8`, `utf8mb3`, `latin1`, ...) is
  refused at start-up: Bast's columns are `utf8mb4`, and a connection in another charset would store or
  compare text differently.
- SQL Server: ODBC Driver 18 encrypts the connection and verifies the server's TLS certificate. A local
  development container (as `scripts/test-db` starts) has a self-signed one, so its URL needs
  `&TrustServerCertificate=yes`. That turns the verification off: never use it in production; give the
  server a certificate the machine trusts instead. Without it, start-up stops with a message saying so.
- On SQL Server, percent-encode a password that has `&`, `;` or `#` in it (`urllib.parse.quote_plus`), in
  the URL or in `odbc_connect`. Unencoded, the URL and the ODBC driver read it differently, so Bast refuses
  it at start-up.
- On server databases, write every `@` as `%40` (`urllib.parse.quote_plus`) except the one between the
  password (or user) and the host: in the user name, the password, and query values too. A password
  that contains `#` or `?`, or a user name that contains `/`, must be percent-encoded as well. Encoding
  the whole user name and password with `quote_plus` always works (an Azure-style `user@server` becomes
  `user%40server`). Bast cannot tell a raw `@` in a query value apart from a password that holds `@`, so
  it refuses the URL at start-up. Write
  `postgresql+asyncpg://u:p@h/db?application_name=a%40b`, not `...application_name=a@b`. For
  `odbc_connect`, use three slashes (`mssql+aioodbc:///?odbc_connect=...`), where the `@` in `PWD=a@b`
  is the only one, or encode it.

Which versions:

| Database | Tested on | Oldest supported | Why that one |
|---|---|---|---|
| PostgreSQL | 16 | 12 | nothing newer is needed; older releases are untested |
| MySQL | 8.4 | 8.0.24 | the timestamp default is an expression (`DEFAULT (UTC_TIMESTAMP(6))`), new in 8.0.13; 8.0.13 to 8.0.23 reject `CREATE INDEX` on a table with an expression default (error 1067) |
| MariaDB | 11.4 | 10.6 | `RETURNING` on inserts (10.5) and expression defaults; 10.6 is the oldest long-term release |
| SQL Server | 2022 | 2017 | `_SC` collations, filtered indexes and `DATETIME2` need 2012; 2017 is the oldest Microsoft still supports |
| SQLite | the one bundled with Python 3.12, 3.13 and 3.14 | 3.35 | `RETURNING` and `DROP COLUMN` |

Every pull request and every change to `main` runs the suite on the "Tested on" versions. A weekly
workflow (`oldest-databases.yml`) runs the full suite on each oldest supported version, SQLite 3.35.5
included. Versions between the two are not tested. The tests also run on SQL Server through a Linux container: see
[CONTRIBUTING](https://github.com/moluwole/Bast/blob/main/CONTRIBUTING.md#running-the-checks) and `scripts/test-db`.

Step-by-step setup for each server: [PostgreSQL](../how-to/connect-postgres.md),
[MySQL and MariaDB](../how-to/connect-mysql.md), [SQL Server](../how-to/connect-sql-server.md).

## Connection settings

| Setting | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | none | the database. Required by `database` |
| `DATABASE_POOL_SIZE` | `5` | connections each process keeps open. At least 1 |
| `DATABASE_MAX_OVERFLOW` | `10` | extra connections the pool may open under load. At least 0 |
| `DATABASE_POOL_RECYCLE` | `1800` | seconds before a pooled connection is replaced. `-1` turns it off. Keep it below MySQL's `wait_timeout` and any proxy's idle limit |
| `DATABASE_POOL_PRE_PING` | `true` | test a pooled connection before each use, and replace it if the server dropped it. It costs one round trip per checkout |
| `DATABASE_POOL_TIMEOUT` | `30` | seconds a request waits for a free pooled connection before it fails. Above 0 |
| `DATABASE_LOCK_TIMEOUT` | unset | seconds a statement may wait for a lock before it fails (below) |

The five pool settings apply to every server database. SQLite keeps its own pool and ignores them.
A bad value (a pool size of `0`, say) stops the app at start-up. The pool is per process: the web app,
`panther worker` and `panther scheduler` each have their own.

**`DATABASE_LOCK_TIMEOUT`** is off by default. On PostgreSQL and SQL Server, which wait for a lock with no
limit, the app logs a warning at start-up while it is unset: one stuck transaction can then hang every
request that needs its rows. Set it in production. It is a finite number of seconds above zero and at most
`2147483` (a value outside that range stops start-up, saying so). Fractions are allowed (MySQL and MariaDB
round up). What it sets:

| Database | What Bast sets on every new connection |
|---|---|
| PostgreSQL | `lock_timeout` |
| SQL Server | `LOCK_TIMEOUT` (SQL Server waits forever without it) |
| MySQL, MariaDB | `innodb_lock_wait_timeout` only, rounded up to whole seconds (at least 1). That covers row locks. Metadata locks follow `lock_wait_timeout`, which Bast does not set |
| SQLite | `busy_timeout`, in place of the 5 second default |
| Oracle and others | nothing |

A request whose lock wait times out (MySQL and MariaDB error 1205, PostgreSQL `lock_not_available`, SQL
Server 1222, SQLite "database is locked") is rolled back and answered as `busy`: REST 503 with
`Retry-After: 1`, GraphQL error code `busy`, message "The database is busy; try again in a moment". It is
audited as failed (`Busy`) and logged as a warning, without a traceback. Clients may retry it.

## Cancelled statements

A request deadline, a job's time limit, a client that disconnects or your own `asyncio.timeout` can cancel a
statement while it runs. Bast then closes that connection, the database rolls its transaction back, and the
cancellation goes on to the caller. An audit entry that cannot be written at that point is logged and does not
replace the `CancelledError`. A job's time limit reaches the audit step as a `TimeoutError`, an ordinary error: there,
an audit entry that cannot be written still fails the job with the audit's own error.

- **On SQLite**, nothing interrupts the statement running, so the caller gets the cancellation once it has ended. A
  wait for the write lock ends within the busy timeout (`DATABASE_LOCK_TIMEOUT`, or 5 seconds); a slow query runs to
  its end. A second cancellation returns at once, and the connection closes when the statement ends. A context that
  had written, or an audited action, then writes its failure audit entry, which can wait for the lock as long again;
  if it cannot be written, it is logged.
- **During the commit**, the database may be storing the change already, so Bast waits for its answer: see
  [below](#cancelled-during-the-commit).
- **If you catch the cancellation inside a context** (an `asyncio.timeout` around one query), the context cannot
  go on once a statement was cut off: its next use, or its commit, raises
  [`TransactionRolledBack`](../reference/errors.md#after-a-refusal-the-context-is-finished).

### Cancelled during the commit

Once the `COMMIT` has been sent, only the database knows how it ends. Bast holds the cancellation back and waits up to
5 seconds for the answer. The time is fixed, and an ordinary commit has no such limit.

| The database | Audited as | Events | The caller |
|---|---|---|---|
| saved the change | `succeeded` | dispatched | gets the cancellation, after the audit entry and the events |
| refused it | `failed` | dropped | gets the cancellation |
| did not answer in time, or the connection was lost | `unknown` | dropped | gets the cancellation |

- **`unknown` means the change may or may not be saved.** Look at the data before you repeat the work, or make it safe to
  run twice. The entry has 5 seconds of its own; past that the caller goes on, and the entry is written as soon as the
  database answers. One that cannot be written is logged as an error.
- **A time limit** that ends during a commit counts as met when the change is saved: the job
  succeeds. This is so for the commit that ends the job. A limit that ends during the commit of a
  [chunk](jobs.md#chunked-commits), or of a context the job opened, still ends the attempt. Your own
  `asyncio.timeout` around the call still raises `TimeoutError`, though the change is saved.
- **After the commit**, the cancellation also waits for the audit entry and the event handlers, 5 seconds at most for both
  together. Past that, or at a second cancellation, it goes on to the caller, and they finish on their own.
- **An app that stops** waits up to 10 seconds for the entries and handlers still finishing on their own. A handler that
  takes longer is cut off, as is everything when the process is killed. Bast logs an error naming what it stopped waiting
  for. Give a handler that calls another service a time limit of its own (`asyncio.timeout`): Bast sets none.
- **A context whose commit was `unknown`** cannot be used again: a later use raises
  [`TransactionRolledBack`](../reference/errors.md#after-a-refusal-the-context-is-finished).
- [After-action hooks](../actions.md#after-action-hooks) do not run for a call that was cancelled.

On SQLite, Bast opens its own kind of connection, which releases the database's lock as it closes. An engine you
make with `create_engine` and your own `creator`, `async_creator` or `connect_args["async_creator_fn"]` opens
yours instead, and one with your own sqlite3 `factory` closes as sqlite3 does: a cancelled write can then keep the
database locked until Python frees its cursor.

## Strings: types, collation and case

Bast makes a string compare the same way on every database where it can: equal only when it is the
same text, with the same case and accents, as on PostgreSQL.

- MySQL and MariaDB columns are `utf8mb4` with the `utf8mb4_bin` collation.
- SQL Server columns are `NVARCHAR`, so any script is stored. A unique or indexed string (and one in a
  unique key) uses the binary collation `Latin1_General_100_BIN2`, so two values are equal only when they
  are the same text, as on the other databases. Other text uses `Latin1_General_100_CS_AS_SC` (see below).
- A `str` with no `max_length` is `TEXT` (on SQL Server `NVARCHAR(MAX)`).
- MySQL and MariaDB run in strict mode: Bast adds `STRICT_ALL_TABLES` to the server's own modes on
  every connection, so a value that is too long is an error, never silently cut. This is for the app,
  workers and scheduler. `panther migration:*` connects plainly and does not set it.

What still differs, because the database's own rules decide it. On SQL Server, "other text" is a
string that is not unique, not indexed and in no unique key (a `name`, a `note`); unique and indexed
strings there compare exactly, like the other databases:

| | PostgreSQL, SQLite | MySQL, MariaDB | SQL Server, unique or indexed | SQL Server, other text |
|---|---|---|---|---|
| Trailing spaces (`'a'` and `'a '`) | different | equal | equal | equal |
| Full-width and half-width letters (`ａ` and `a`) | different | different | different | equal |
| Hiragana and katakana (`あ` and `ア`) | different | different | different | equal |
| Ignorable characters (`a` with a soft hyphen in it, and `a`) | different | different | different | equal |
| `ß` and `ss` | different | different | different | equal |
| Canonically equivalent spellings (`é` as one character, and `e` plus a combining accent) | different | different | different | equal |
| Sort order (`order_by` on a string) | the database's collation (SQLite: byte order) | `utf8mb4_bin`: by code point | `Latin1_General_100_BIN2`: by UTF-16 code unit | `Latin1_General_100_CS_AS_SC`: dictionary order |

Do not rely on a trailing space to tell two values apart: a unique `email` on MySQL or SQL Server
treats `ada@example.com` and `ada@example.com ` as one value. On SQL Server, a `where(name=...)` on
other text matches the variants above too; make the field unique or indexed if it must not.

**`contains` is case-insensitive** on every database. It is `ilike`, with an explicit `ESCAPE '/'`:
`%`, `_`, `[` and `/` in the search text match themselves. Bast never uses `LIKE BINARY`. PostgreSQL uses
`ILIKE`. Elsewhere it is `lower(column) LIKE lower(pattern)`, so it works on a case-sensitive column.
SQLite's `lower()` folds only ASCII letters (`A` to `Z`): `contains="é"` does not find `É` there. The
other databases fold Unicode.

<!-- skip: next "needs a built app and a database, as in seed.py above" -->
```python
await Customer.where(name__contains="ada").get()   # finds "Ada", "ADA" and "Granada"
```

## A unique or indexed string needs `max_length`

A `str` field that is `unique=True` or `index=True` must have a `max_length`, and the model is refused
at start-up without one:

```python
email: str = field(unique=True, max_length=320)    # fine
slug: str = field(unique=True)                     # ConfigurationError: add max_length
```

The error, raised when the model class is defined (so when the module is imported, before the app
serves anything), reads `Customer.slug: a unique or indexed str field needs a length: add max_length`.

The longest allowed is 768 characters. For a unique field on a tenant model (any model that is not
`global_model = True`) it is 766. The reason is MySQL's 3072-byte key limit and `utf8mb4`'s 4 bytes a
character: 768 x 4 = 3072. A tenant model's unique key also holds `organization_id` (8 bytes) once
`organizations` is on, and `panther organizations:backfill` adds it, so 8 + 766 x 4 = 3072. The cap
is checked on every database, SQLite and PostgreSQL included, so a project can move between them.
It is checked even while `organizations` is off, so turning it on later never breaks a model. A plain
`index=True` on a tenant model, and any field of a global model, may go to 768.

## Ordering by a column that can be null

`order_by` puts nulls last, in either direction, on every database. PostgreSQL, SQLite and Oracle say
`NULLS LAST`, and on PostgreSQL an index built with the same ordering can serve it. MySQL, MariaDB and
SQL Server have no `NULLS LAST`, so Bast sorts on a `CASE WHEN col IS NULL ...` key first: an index on
the column cannot serve that sort. On a large table, sort by a column that is not null, or accept
the scan.

`Query.aggregate()` (grouped counts, sums and day, month and year buckets, used by
[reports](reports.md)) groups in a subquery and orders its result, nulls last in the same way. That keeps
MySQL's `only_full_group_by` mode satisfied on every database.

## Database notes

- **SQL Server needs `READ_COMMITTED_SNAPSHOT ON`.** Without it a read waits for another
  transaction's uncommitted write, and a request can wait on itself. The web app (as it starts),
  `panther worker` and `panther scheduler` connect once at start-up and check; with it off they stop
  there, before serving anything, with this message naming your database:

  ```sql
  ALTER DATABASE [<db>] SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE
  ```

  `ROLLBACK IMMEDIATE` rolls back every open transaction on that database, so run it when it is quiet.
  `panther migration:*` does **not** make this check: a migration changes the schema and runs no
  actions or requests, so it never meets the read-waits-on-write problem RCSI prevents, and the database
  can be migrated before RCSI is turned on. SNAPSHOT isolation is not supported (it fails
  with SQL Server error 3960): use only the read committed setting.
- **SQL Server runs its driver calls on threads of its own.** aioodbc blocks a thread for every call,
  a lock wait included. Each SQL Server engine has a thread for every connection the pool can open
  (`DATABASE_POOL_SIZE` + `DATABASE_MAX_OVERFLOW`, plus 4), so requests queued on one row lock can never
  take the thread the lock holder needs to finish. The calls of one connection run one after the other.
  `create_engine` refuses a thread pool of your own (`connect_args={"executor": ...}`) with a `ConfigurationError`.
- **SQL Server: a cancelled call stops its statement.** Bast asks the server to stop it and waits at most 5 seconds.
  A server that does not answer in time costs the pool that connection: it is closed in the background and never used
  again, a warning is logged, and until it is closed the statement may hold its locks and its thread. When every
  thread is held that way, a new connection fails after `DATABASE_POOL_TIMEOUT` seconds with an error that says so.
- **MySQL and MariaDB: DDL is not transactional.** Each `CREATE`, `ALTER` and `DROP` commits by
  itself, so a migration that fails part-way leaves a half-applied schema that Alembic cannot roll
  back. The same holds on Oracle. Back up first. On these databases `panther migration:run`,
  `migration:rollback` and `migration:reset` print a warning (once, on stderr) before they apply a
  revision, and `panther organizations:backfill` prints it when it writes its migration. On PostgreSQL,
  SQLite and SQL Server a failed migration rolls back whole.
- **SQLite does not hand out a deleted row's id again.** Bast creates its tables with `AUTOINCREMENT`, so
  PostgreSQL, MySQL 8 and later, MariaDB 10.2.4 and later, SQL Server and SQLite behave the same: a new row
  does not take the id of a deleted one (a revoked API key's id does not go to a later key). A later
  migration that rebuilds a table on SQLite keeps `AUTOINCREMENT` and the table's id counter; when it
  cannot, it prints a warning naming the table, and `UPGRADE.md` shows how to rebuild that table. A SQLite
  table made by an older release keeps reusing ids until you rebuild it, and restoring an older backup
  rewinds the counters on any database: see
  [`UPGRADE.md`](https://github.com/moluwole/Bast/blob/main/UPGRADE.md#sqlite-no-longer-hands-out-a-deleted-rows-id-again).
- **SQLite keeps a decimal as a float.** It has no exact `NUMERIC` column, so a `Decimal` field is exact there
  only up to about 15 significant digits; the other supported databases store every digit the field declares.
  See [Decimal digits and places](../orm/reference-fields.md#decimal) (ticket 17tnw2bvrbh).
- **CockroachDB (best-effort)** can end a transaction with a serialization error (SQLSTATE `40001`)
  that the client is expected to retry. Bast does not retry it for you: the request fails, so retry it
  from the client. Jobs go through the usual job retries.
- **Oracle (best-effort)** has no row-lock or lock-timeout settings from Bast and no transactional DDL.
- **Full-text search** (the [`search`](search.md) feature, a model's `Meta.search` and `Model.search()`) runs on
  PostgreSQL, MySQL, MariaDB, SQL Server and SQLite, each with its own full-text index. SQL Server needs its
  Full-Text Search component for it. What each database stems, skips and when it sees a change is on the
  [search page](search.md#per-database).

## Refusals that leave work behind

Some refusals must still change something once the action has rolled back: refreshing a reused
token is refused, and the token's whole family is revoked all the same. Bast runs that work (a
follow-up) right after the rollback, in a transaction of its own. It is internal to Bast's own
actions for now, not an API for yours. What it means for you:

- **No extra connection.** On the REST door the follow-up runs on the request's own connection,
  which the rollback has just freed. Size the pool for your requests, nothing more. On SQL Server it takes another when
  the refused action's statement was cancelled and has not stopped yet.
- **It has a time budget:** what is left of the action's time limit, but at least 5 seconds and at
  most 30.
- **`JOB_VISIBILITY_MARGIN` must be at least 20** (the default is 30). A job past its limit may
  still spend those 5 seconds on follow-ups, 5 on the last one's commit, and 5 on its audit entry and event handlers. The
  other 5 are for settling the job before the queue hands it out again;
  a lower value is refused at start-up.

## Indexes, checks and triggers

A model's `Meta` declares what the database itself keeps true, beyond one column's `unique` and `index`:

```python
from bast import Check, Index, Lower, Model, Trigger, field

LIVE = {"postgresql": "is_deleted = false", "sqlite": "is_deleted = 0", "mssql": "is_deleted = 0"}


class Product(Model):
    name: str = field(max_length=200)
    sku: str | None = field(max_length=40, default=None)
    rate: int = 0
    is_deleted: bool = False

    class Meta:
        indexes = [
            Index(Lower("name"), unique=True, where=LIVE),  # one live product per name, any case
            Index("sku", "name"),                            # a composite index for a query
        ]
        checks = [Check("rate >= 0 AND rate <= 100", name="rate_range")]
        external = ["ix_products_name_trgm"]                 # made by hand in a migration
```

- **`Index(*columns, unique=False, where=None, name=None)`.** A column is a field name, or `Lower("field")`
  for `lower(field)`, a case-insensitive key over a `str` field. `where` makes the index partial: only the
  rows it matches are indexed, so a unique index is unique among them only (live rows, say, while deleted
  ones keep their name). On a tenant model `organization_id` is put first by Bast, so a unique index is
  unique within each organization; do not name it. The index is named `ix_<table>_<columns>` (`uq_` when
  unique, `lower_<field>` for a `Lower`), or `name`. A name is at most 63 characters.
- **`Check(sql, name)`** is a CHECK constraint named `ck_<table>_<name>`: the database refuses a row that
  breaks it.
- **`Trigger(name, create, drop)`** is a trigger, made by the `create` statements and removed by the `drop`
  ones (a migration's downgrade). Each is one statement or a list of them. For rows that must never change, inherit
  [`AppendOnly`](../how-to/append-only.md) instead of writing the triggers yourself.
- **`external`** names indexes, constraints and triggers on the table that a migration made by hand.
  `migration:create` never creates or drops them (without it, it writes a `drop_index` for an index the
  models do not declare).

SQL text (`where`, a check, a trigger's statements) is passed to the database as written. Give one string
for every database, or a dict by database: `postgresql`, `sqlite`, `mysql`, `mariadb`, `mssql`. A
database the dict leaves out is refused when the table or migration is created there, with the model and the
object's name. Write boolean tests per database: PostgreSQL wants `is_deleted = false`, SQL Server
`is_deleted = 0`, and SQLite, MySQL and MariaDB read either.

Not every database has every form. Where one cannot, the table or migration is refused with the reason:

| Form | PostgreSQL | SQLite | MySQL | MariaDB | SQL Server |
|---|---|---|---|---|---|
| composite, unique | yes | yes | yes | yes | yes (a nullable column is filtered `IS NOT NULL`, as for a unique field) |
| partial (`where`) | yes | yes | indexes every row | indexes every row | yes (a filtered index) |
| partial and unique | yes | yes | refused: "MySQL has no partial indexes" | refused | yes (a filtered index) |
| `Lower(...)` | yes | yes (ASCII letters only) | yes (a functional key part) | refused: "MariaDB has no expression indexes" | refused: "SQL Server has no expression indexes" |
| `Check` | yes | yes | yes | yes | yes |
| `Trigger` | its SQL | its SQL | its SQL | its SQL | its SQL |

SQL Server's filtered indexes take simple comparisons only (no `OR`, no functions); a `where` it does not
accept fails when the index is created.

**In migrations.** `migration:create` writes what the database lacks, by name: an index, a check or a trigger
the table does not have yet. Run it again with no model change and it finds nothing. It drops a check named
`ck_<table>_...` and an index named `uq_...` or `ix_...` that the models no longer declare (Alembic drops a
plain index itself; SQLite and MySQL hide expression indexes from it, so Bast drops those, with a warning that
names each one); it never drops a
trigger of yours, or a name in `external`. The triggers Bast made for an [append-only](../how-to/append-only.md) model it
drops, with a warning, once the model no longer is. It does not compare definitions: to change a `where`, a check's SQL or a
trigger, give it a new name (and drop the old one by hand, for a trigger). The revision holds each database's
SQL and picks the one it runs on, so it runs on another database than it was written against, and stops with
the reason on one that cannot have the form. The one exception is the downgrade of a dropped check or index:
it puts back what the database had, so it runs on that database only. A check or index name in the database
that is not letters, digits and underscores is left alone, with a warning. On SQLite a check is added or
dropped by rebuilding the table (SQLite has no `ALTER TABLE ... ADD CONSTRAINT`), and Alembic rebuilds a table
to change a column; either way the revision notes the table's expression indexes and triggers first and puts
back those the rebuild lost, on upgrade and on downgrade. `create_all` (tests, `bast.testing`) makes all of
them, triggers included, and runs a trigger's `drop` before it drops the table. The app's `include_object`
applies: a table it leaves out gets nothing.

**Refused rows.** A row the database refuses for an index or a check is `InvalidInput` on every door (REST
422 `validation_error`), like a unique field's. MySQL and MariaDB report a broken check as an error of another
kind (3819, 4025); Bast reads it the same way. A trigger's own refusal is the database's error: on
PostgreSQL raise it with `ERRCODE = 'restrict_violation'` (and on SQLite with `RAISE(ABORT, ...)`) to make it
`InvalidInput` too. On MySQL and MariaDB, a `SIGNAL` with the error number of a broken constraint does the same, such as
`SIGNAL SQLSTATE '23000' SET MYSQL_ERRNO = 1451`. A `SIGNAL` without one, and SQL Server's `THROW`, come back as
`internal_error`. See the example in
[`Meta.triggers`](../orm/reference-fields.md#metatriggers).

**Built-in models.** Bast's own models declare their composite keys, indexes and column defaults with
private class attributes (`_bast_unique_together`, `_bast_indexes`, `_bast_server_defaults`). They are
internal: their names are in existing databases, so they stay as they are. Use `Meta.indexes` in your
models.

## Migrations

`panther migration:create -m "message"` writes a migration for the difference between
your models and the database, `panther migration:run` applies it, `migration:rollback` undoes the
latest and `migration:reset` undoes all of them (it asks first). The flags are in the
[command reference](../cli/commands.md).

A migration runs on any supported database, whichever one it was written against: the timestamps'
default (`created_at`, `updated_at`) is written as a lookup the migration resolves when it runs, so it
is the database's own UTC clock with microseconds everywhere (`UTC_TIMESTAMP(6)` on MySQL and MariaDB,
`SYSUTCDATETIME()` on SQL Server).

A unique field that can be null is a unique index rather than a unique constraint: any number of rows may
leave it empty, on every database. On SQL Server the index is filtered (`WHERE <column> IS NOT NULL`),
because SQL Server otherwise treats NULL as one value. A tenant model's per-organization key on such a
field works the same way.

On SQL Server a column's database default is a constraint of its own, and SQL Server refuses to drop a column
that has one (error 5074). So a migration that drops such a column writes
`op.drop_column(..., mssql_drop_default=True)`, which drops the constraint first; the other databases ignore
the flag. This comes from the `drop_tables_whole` hook in `migrations/env.py`: a project made by `panther new`
has it, and an older project adds it as shown under "MySQL rollbacks of an old project" below.
Revisions already written are not changed.

On PostgreSQL, a revision that puts back a dropped unique constraint, or a dropped table that has one, says nothing
about NULLs unless the constraint is `NULLS NOT DISTINCT`, which it keeps. That constraint needs PostgreSQL 15 or
later; every other one rolls back on PostgreSQL 12 too. This comes from the same `drop_tables_whole` hook.

**A database made before this release.** None of this is automatic, and `migration:create` writes nothing
for it:

- **Unbounded text columns stay as they were.** A `str` with no `max_length` used to be an
  unbounded `VARCHAR`. Bast now calls the same column `TEXT` and sees no difference, so no migration
  is written and the column is left alone.
- **MySQL and MariaDB keep their old collation.** Autogenerate does not compare collations. To
  get `utf8mb4_bin` on a table, write the change by hand, one table at a time:

  ```sql
  ALTER TABLE users CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
  ```

- **SQL Server:** existing `VARCHAR` columns show up as `NVARCHAR` in the first
  `migration:create`. Review that migration: it changes the type, and the data with it.
- **SQL Server keeps the old collation on unique and indexed strings.** Autogenerate does not compare
  collations, so a table made before this release keeps `Latin1_General_100_CS_AS_SC` on, say,
  `users.email`, which equates the variants in the table above. Change each such column by hand: drop
  its unique constraint or index, `ALTER TABLE users ALTER COLUMN email NVARCHAR(320) COLLATE
  Latin1_General_100_BIN2 NOT NULL`, then create the constraint or index again.
- **MySQL rollbacks of an old project.** A project's `migrations/env.py` is its own copy. To roll
  back a migration that creates tables on MySQL or MariaDB (error 1553, "needed in a foreign key
  constraint"), add the hook that drops tables whole, in `process_revision_directives`:

  ```python
  from bast.models.migrate import drop_tables_whole

  def process_revision_directives(context_, revision, directives):
      drop_tables_whole(directives[0])
      ...   # the rest as before
  ```

  Or regenerate `env.py` from a new `panther new` project. Then delete the `drop_index` lines
  that sit above each `drop_table` in the old revisions' `downgrade()`.
- **The DDL warning in an old project.** For the warning above, add one line to `env.py`, right after
  `context.configure(...)` in `do_run_migrations`:

  ```python
  from bast.models.migrate import warn_before_ddl

  warn_before_ddl(context.get_context())
  ```

- **Old revisions keep the default they were written with.** A revision written before this release
  against SQLite or PostgreSQL says `server_default=sa.text('CURRENT_TIMESTAMP')` or `sa.text('now()')`.
  Before running it on MySQL, MariaDB or SQL Server, change those to the database's UTC clock
  (`UTC_TIMESTAMP(6)`, `SYSUTCDATETIME()`).
- **A nullable unique field** made before this release is a unique constraint of the same name. Depending
  on the database, `migration:create` writes a migration that swaps it for the unique index described
  above, or sees no change. On SQL Server, swap it by hand if the column must hold several empty values:
  drop the constraint, then `CREATE UNIQUE INDEX uq_<table>_<column> ON <table> (<column>) WHERE <column>
  IS NOT NULL`.

## Security considerations

- **Keep `DATABASE_URL` secret.** It holds the password. Bast never puts the URL in an error or a log
  line: a start-up error names the scheme, never the URL, and a `panther` command that cannot connect
  prints `Could not reach the database: ConnectionError (details withheld: they may contain the database URL)`
  (the class name varies). Put it in the environment or an untracked `.env`, not in code.
- **A constraint or data error never reaches the caller.** It becomes `InvalidInput` on every database
  (`This Customer conflicts with existing data or is missing a required value`), with no SQL, no value and
  no driver's message. Wrong values are refused before that, by [what `save()` checks](../models.md#what-save-checks).
- **SQL Server: never use `TrustServerCertificate=yes` in production.** It turns off certificate
  verification, so the connection can be intercepted.
- **Give the application's database user only what it needs.** `migration:*` needs rights to change
  the schema; the web app, worker and scheduler do not.
- **Search text is escaped.** `contains` matches `%`, `_`, `[` and `/` as themselves, so a search box
  cannot be turned into a pattern.

## Limitations

- SQLite has one writer and a pool of its own: use it for development and tests, not for a busy app.
- A `Decimal` on SQLite is exact to about 15 significant digits only (ticket 17tnw2bvrbh).
- A `Decimal` field holds at most 38 digits and 30 places, what SQL Server and MySQL hold.
- A string that is unique or indexed is at most 768 characters (766 on a tenant model).
- Trailing spaces and, on SQL Server's non-key text, several Unicode variants compare equal; see the
  [table above](#strings-types-collation-and-case).
- Sorting nulls last on MySQL, MariaDB and SQL Server cannot use an index on that column.
- Bast does not retry a CockroachDB serialization error; the client must.
- MySQL, MariaDB and Oracle cannot roll back a migration that fails part-way.
- One database per app. Bast has no read replicas and no sharding.

## Common errors

| Message | Cause | Fix |
|---|---|---|
| `DATABASE_URL is not set: the 'database' feature needs it (set it in the environment or .env)` | the feature is on, the URL is not set | set `DATABASE_URL` |
| `'database' needs: pip install 'Bast[sqlite]' (DATABASE_URL uses aiosqlite)` | the URL's driver is not installed | install the extra it names |
| `DATABASE_URL: 'sqlite' is synchronous, and Bast needs an async driver: use sqlite+aiosqlite://` | a synchronous URL (`sqlite://`, `postgresql://`) | use the async scheme from the table above |
| `DATABASE_URL: no SQLAlchemy dialect for 'cockroachdb+asyncpg': install sqlalchemy-cockroachdb` | an unlisted scheme whose dialect is missing | install the dialect and its driver |
| `DATABASE_URL names a charset other than utf8mb4; Bast needs utf8mb4 on MySQL and MariaDB: use charset=utf8mb4, or leave it out` | a MySQL or MariaDB URL with another charset | use `utf8mb4` or drop the parameter |
| `Customer.slug: a unique or indexed str field needs a length: add max_length` | `unique=True` or `index=True` on a `str` with no `max_length` | add `max_length` (at most 768, 766 for a unique field on a tenant model) |
| `Customer needs the 'database' feature: add it to features in config/app.py` | a `Model` is defined and `database` is off | add `database` to `features` |
| `this needs the 'database' feature` | `ctx.session` read in an app without `database` | turn the feature on |
| `SQL Server database <name> has READ_COMMITTED_SNAPSHOT off; Bast requires it on ...` | SQL Server without RCSI | run the `ALTER DATABASE` statement it prints, when the database is quiet |
| `SQL Server's TLS certificate could not be verified ...` | ODBC Driver 18 does not trust the server's certificate | give the server a trusted certificate; for a local container only, `TrustServerCertificate=yes` |
| REST 503 `busy`, GraphQL code `busy`: "The database is busy; try again in a moment" | a lock wait timed out, or the database stopped a statement at its time limit (its own `statement_timeout`, or the bound GraphQL subscription delivery sets) | retry; find the transaction that holds the lock, or the slow query |
| `InvalidInput`: "This Customer conflicts with existing data or is missing a required value" | a unique, foreign-key, not-null or CHECK constraint failed on save | send a value that satisfies the constraint |
| `InvalidInput`: "This Customer holds a value the database cannot store" | a value Bast does not check: inside a JSON field, from a SQL expression, or beyond [a limit of that database](../models.md#what-save-checks) | correct the value |
| `Product.Meta.indexes: uq_products_organization_id_name: MySQL has no partial indexes, ...` | a partial unique index on MySQL or MariaDB | drop `where` (unique over every row), or keep the rule in the action |
| `Product.Meta.indexes: ...: MariaDB has no expression indexes (Lower)` (or SQL Server) | `Lower(...)` on MariaDB or SQL Server | index the field itself; for a case-insensitive key, store the folded value in a field of its own |
| `Product.Meta.checks: ck_products_rate_range: no SQL for mssql` | a per-database dict that leaves out the database in use | add that database's SQL |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | none | the database; required |
| `DATABASE_POOL_SIZE` | `5` | connections each process keeps open |
| `DATABASE_MAX_OVERFLOW` | `10` | extra connections under load |
| `DATABASE_POOL_RECYCLE` | `1800` | seconds before a connection is replaced; `-1` never |
| `DATABASE_POOL_PRE_PING` | `true` | test a connection before each use |
| `DATABASE_POOL_TIMEOUT` | `30` | seconds to wait for a free connection |
| `DATABASE_LOCK_TIMEOUT` | unset | seconds a statement may wait for a lock |
| `JOB_VISIBILITY_MARGIN` | `30` | at least 20: leaves a job room for its commit and its follow-ups (see [Refusals that leave work behind](#refusals-that-leave-work-behind)) |

Details of each pool setting are in [Connection settings](#connection-settings), and every setting
in the [settings reference](../reference/settings.md).

## Related

- Reference: [`bast.database`](../reference/database.md), [settings](../reference/settings.md),
  [errors](../reference/errors.md), [the kernel](../reference/bast.md).
- Guides: [connect PostgreSQL](../how-to/connect-postgres.md),
  [connect MySQL or MariaDB](../how-to/connect-mysql.md),
  [connect SQL Server](../how-to/connect-sql-server.md),
  [write scripts and seeds](../how-to/scripts-and-seeds.md),
  [add organizations to an existing app](../how-to/add-organizations.md).
- Concepts: [models](../models.md), [actions](../actions.md),
  [transactions and events](../architecture/transactions-and-events.md),
  [deploying](../deploying.md).
