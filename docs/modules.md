# Features (opt-in modules)

Bast is a small kernel plus feature modules. The kernel is always there: settings, actions,
policies, the pipeline, the REST and GraphQL doors, validation, errors, in-process events and the
`panther` command. Everything else is **off until you list it** in your project's `config/app.py`:

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "jobs", "mail", "storage"]
```

A project with no `config/app.py` (or an empty list) is a kernel-only app: plain actions that take
and return typed values, no database, no accounts. A feature that is off is not imported, adds no
middleware or routes, runs no queries and creates no tables.

`Bast(...)` checks the list when the app is built, before anything is imported, and refuses to
start with a message naming the fix. It never waits for the first request:

| Mistake | What Bast says (abridged) |
|---|---|
| A misspelled feature | `Unknown feature 'databse': the features are database, auth, organizations, audit, jobs, mail, storage, mcp` |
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
and a `.env` with a fresh `APP_KEY`.

## At a glance

| Feature | Needs | Install extra | Settings |
|---|---|---|---|
| `database` | `DATABASE_URL` | `Bast[database]`, plus a driver: `Bast[postgres]`, `Bast[mysql]` (MariaDB too), `Bast[mssql]`, `Bast[sqlite]` or `Bast[oracle]` | `DATABASE_URL`, `DATABASE_POOL_*`, `DATABASE_LOCK_TIMEOUT` |
| `auth` | `database` | `Bast[auth]` | `APP_KEY` (at least 32 bytes), `ACCESS_TOKEN_TTL`, `REFRESH_TOKEN_TTL` |
| `organizations` | `auth` | none beyond `auth` | `ORGANIZATION_HEADER` |
| `audit` | `database` | none beyond `database` | none |
| `jobs` | nothing (`database` for jobs with record parameters) | `Bast[jobs]` with `QUEUE_DRIVER=redis` (the default); none with `memory` | `QUEUE_DRIVER`, `REDIS_URL`, `JOB_STATUS_RETENTION`, `JOB_VISIBILITY_MARGIN` |
| `mail` | nothing (a delivering mailer needs a from address) | none for console and SMTP; `Bast[mailgun]`, `Bast[resend]` or `Bast[ses]` for those | `MAIL_MAILER`, `MAIL_FROM_ADDRESS`, `APP_KEY` (with `jobs`), `MAIL_HOST`, `MAIL_PORT`, `MAIL_USERNAME`, `MAIL_PASSWORD`, `MAILGUN_*`, `RESEND_KEY`, `SES_*` |
| `storage` | nothing (a local disk needs `APP_KEY`, at least 32 bytes) | none for local disks; `Bast[s3]` for S3, Spaces, R2 and MinIO | `STORAGE_DISK`, `STORAGE_ROOT`, `APP_URL`, `APP_KEY`, `SPACES_*`, `UPLOAD_MAX_BYTES` |
| `mcp` | nothing (`database` and `auth` if tools need records and callers) | `Bast[mcp]` | none |

The kernel's own settings (`APP_NAME`, `DEBUG`, `DEFAULT_PAGE_SIZE`, `MAX_PAGE_SIZE`,
`GRAPHQL_MAX_DEPTH`, `GRAPHQL_MAX_ROOT_FIELDS`, `GRAPHQL_MAX_RELATION_LOADS`, `GRAPHQL_IDE`) apply
whatever is on; `.env.example` lists them with their defaults. `GRAPHQL_IDE` has no fixed default: unset,
it follows `DEBUG`.

## `database`

**Gives you:** models (`bast.Model`), the query API, a session and one transaction per action,
record parameters on actions (an action that takes an `Order` is handed the loaded, policy-checked
record), and `panther migration:*`.

**Needs:** `DATABASE_URL`, `pip install "Bast[database]"` and the driver for your URL (the table below).

Bast runs on any async SQLAlchemy database. Four databases (MySQL and MariaDB counted as one) are
**supported**: the whole test suite runs on each of them, on every change. Everything else is **best-effort**.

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

Which versions:

| Database | Tested on | Oldest supported | Why that one |
|---|---|---|---|
| PostgreSQL | 16 | 12 | nothing newer is needed; older releases are untested |
| MySQL | 8.4 | 8.0.24 | the timestamp default is an expression (`DEFAULT (UTC_TIMESTAMP(6))`, new in 8.0.13); 8.0.13 to 8.0.23 reject `CREATE INDEX` on such a table (error 1067) |
| MariaDB | 11.4 | 10.6 | `RETURNING` on inserts (10.5) and expression defaults; 10.6 is the oldest long-term release |
| SQL Server | 2022 | 2017 | `_SC` collations, filtered indexes and `DATETIME2` need 2012; 2017 is the oldest Microsoft still supports |
| SQLite | the one bundled with Python 3.12 and 3.13 | 3.35 | `RETURNING` and `DROP COLUMN` |

Every pull request and every change to `main` runs the suite on the "Tested on" versions. A weekly workflow
(`oldest-databases.yml`) runs the full suite on each oldest supported version, SQLite 3.35.5 included.
Versions between the two are not tested.

- The tests also run on SQL Server through a Linux container: see
  [CONTRIBUTING](https://github.com/moluwole/Bast/blob/main/CONTRIBUTING.md#running-the-checks) and `scripts/test-db`.

### Connection settings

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

### Strings: types, collation and case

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

```python
await Customer.where(name__contains="ada").get()   # finds "Ada", "ADA" and "Granada"
```

### A unique or indexed string needs `max_length`

A `str` field that is `unique=True` or `index=True` must have a `max_length`, and the model is refused
at start-up without one:

```python
email: str = field(unique=True, max_length=320)    # fine
slug: str = field(unique=True)                     # ConfigurationError: add max_length
```

The longest allowed is 768 characters. For a unique field on a tenant model (any model that is not
`global_model = True`) it is 766. The reason is MySQL's 3072-byte key limit and `utf8mb4`'s 4 bytes a
character: 768 x 4 = 3072. A tenant model's unique key also holds `organization_id` (8 bytes) once
`organizations` is on, and `panther organizations:backfill` adds it, so 8 + 766 x 4 = 3072. The cap
is checked on every database, SQLite and PostgreSQL included, so a project can move between them.
It is checked even while `organizations` is off, so turning it on later never breaks a model. A plain
`index=True` on a tenant model, and any field of a global model, may go to 768.

### Ordering by a column that can be null

`order_by` puts nulls last, in either direction, on every database. PostgreSQL, SQLite and Oracle say
`NULLS LAST`, and on PostgreSQL an index built with the same ordering can serve it. MySQL, MariaDB and
SQL Server have no `NULLS LAST`, so Bast sorts on a `CASE WHEN col IS NULL ...` key first: an index on
the column cannot serve that sort. On a large table, sort by a column that is not null, or accept
the scan.

### Database notes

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
  take the thread the lock holder needs to finish.
- **MySQL and MariaDB: DDL is not transactional.** Each `CREATE`, `ALTER` and `DROP` commits by
  itself, so a migration that fails part-way leaves a half-applied schema that Alembic cannot roll
  back. The same holds on Oracle. Back up first. On these databases `panther migration:run`,
  `migration:rollback` and `migration:reset` print a warning (once, on stderr) before they apply a
  revision, and `panther organizations:backfill` prints it when it writes its migration. On PostgreSQL,
  SQLite and SQL Server a failed migration rolls back whole.
- **CockroachDB (best-effort)** can end a transaction with a serialization error (SQLSTATE `40001`)
  that the client is expected to retry. Bast does not retry it for you: the request fails, so retry it
  from the client. Jobs go through the usual job retries.
- **Oracle (best-effort)** has no row-lock or lock-timeout settings from Bast and no transactional DDL.

### Refusals that leave work behind

Some refusals must still change something once the action has rolled back: refreshing a reused
token is refused, and the token's whole family is revoked all the same. Bast runs that work (a
follow-up) right after the rollback, in a transaction of its own. It is internal to Bast's own
actions for now, not an API for yours. What it means for you:

- **No extra connection.** On the REST door the follow-up runs on the request's own connection,
  which the rollback has just freed. Size the pool for your requests, nothing more.
- **It has a time budget:** what is left of the action's time limit, but at least 5 seconds and at
  most 30.
- **`JOB_VISIBILITY_MARGIN` must be at least 10** (the default is 30). A job past its limit may
  still spend those 5 seconds on follow-ups and its audit entry before the queue hands it out again;
  a lower value is refused at start-up.

### Migrations

`panther migration:create -m "message"` writes a migration for the difference between
your models and the database, `panther migration:run` applies it, `migration:rollback` undoes the
latest and `migration:reset` undoes all of them (it asks first).

A migration runs on any supported database, whichever one it was written against: the timestamps'
default (`created_at`, `updated_at`) is written as a lookup the migration resolves when it runs, so it
is the database's own UTC clock with microseconds everywhere (`UTC_TIMESTAMP(6)` on MySQL and MariaDB,
`SYSUTCDATETIME()` on SQL Server).

A unique field that can be null is a unique index rather than a unique constraint: any number of rows may
leave it empty, on every database. On SQL Server the index is filtered (`WHERE <column> IS NOT NULL`),
because SQL Server otherwise treats NULL as one value. A tenant model's per-organization key on such a
field works the same way.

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

## `auth`

**Gives you:** users, register, login with rotating refresh tokens, API keys, and an actor on every
request, so policies can ask who is calling and which roles they hold.

**Needs:** `database`, `APP_KEY` (at least 32 bytes; it signs access tokens; `panther generate:key`
writes one), `pip install "Bast[auth]"`. `ACCESS_TOKEN_TTL` (default 900 seconds) and
`REFRESH_TOKEN_TTL` (default 2592000) are the token lifetimes. With `mcp` on as well,
`MCP_TOKEN_DEFAULT_TTL_DAYS` (default 90, from 1 to 3650) is how many days a [personal MCP
token](#signing-in-an-agent) lasts when it is created without `expires_in_days`.

Without `organizations`, roles are **app-wide**: a user holds a set of roles that apply
everywhere (the `user_roles` table), and an API key is an app-wide key with one role.
Registering creates a user with **no roles**, so nobody can do anything role-guarded yet. Bootstrap
the first owner from the command line, then grant others over the API:

```sh
panther users:grant ada@example.com owner
```

```sh
# an owner (or an admin, for any role but owner) assigns a role to a user id
curl -s localhost:8000/api/auth/roles -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"user_id": 2, "role": "manager"}'
```

(`AssignRole` is `POST /api/auth/roles`.) With `organizations` on, roles come from memberships
instead and `users:grant` takes `--organization SLUG`.

**Signing out everywhere.** Refresh tokens rotate: each use revokes the token and issues a new one.
Presenting a rotated token again, while it is of the current session generation and not expired, is
taken as theft. That, and a password reset, sign the user out everywhere. Any other revoked token (one
logged out, one revoked by a sign-out, one from before the last sign-out, an expired one) is simply
refused: replaying an old token cannot sign the user out again, and a client that refreshes a token it
logged out ends no other session. Every refresh token and access token carries the user's session generation
(`users.session_generation`) from when it was issued; signing out moves the generation on, and from then
a token of an older generation is refused: a refresh token no longer refreshes, and an access token is
refused on the next request, not when it expires. This holds for a token issued while the reset was
running, and for a login with the old password that raced it: tokens are issued only under a lock on the
user row, and login first checks that the row still has the password it verified. No clock decides, so
app hosts whose clocks disagree change nothing. Every live refresh token is also revoked, as cleanup.
A project made before these columns existed gets them from `panther migration:create`: three nullable
columns, `users.session_generation`, `refresh_tokens.generation` and `refresh_tokens.revoked_reason`. Run
the migration before deploying the new code: without the columns, Refresh and Logout fail. Existing rows
keep NULL: a NULL generation counts as generation 0, and a revoked token whose `revoked_reason` is NULL
(rotated before the upgrade) counts as rotated, so presenting it again in the current generation signs the
user out, at most once. Access tokens issued before the upgrade carry no generation and are refused:
clients refresh.

What a sign-out does **not** end:

- **API keys.** They are not tied to a user's sessions, so a reset leaves them working. To revoke one
  today, delete its row (a deleted key is refused on its next use), for example in a script:
  `async with bast.context(actor=bast.system("ops"), org=None): await (await ApiKey.find_or_fail(key_id)).delete()`.
  A revocation action is planned (ticket 17tnw2bpq0k).
- **Queued jobs.** A job runs as the actor that queued it, looked up again before each run: it still runs
  after a sign-out, as long as the user exists, is active (and, with `organizations`, is still a member).
  To stop a user's jobs, deactivate the account (`users.is_active = false`) or remove the membership.

**Password reset.** With `mail` on, `POST /api/auth/password-reset/request` mails a one-hour reset token and
always answers `{"ok": true}`, known account or not: the answer's body is identical either way, but
its timing is not. For a known address the request writes the token and hands the mail over before
it answers; with `jobs` off it waits on the provider too, so a slow response can tell a known address
from an unknown one. With `jobs` on, handing over is one Redis write. An account saved with an address the mail module
cannot send to (one it would now refuse at registration) still signs in but cannot reset its password
by mail; an admin can change the address.

## `organizations`

**Gives you:** tenancy. Every tenant model gets an `organization_id` column, every query and save
is confined to the caller's organization (named by the `X-Organization` header; change the name
with `ORGANIZATION_HEADER`), and another organization's record is `not_found`, never `forbidden`.
Registering creates an organization and makes the registrant its owner; roles are per
organization, and invitations bring in others.

**Needs:** `auth` (and so `database`).

With `organizations` **off**, models are plain tables with no `organization_id`, and a request
that carries the organization header is refused (422 `validation_error`, "organizations are not
enabled in this app"), so a client that expects tenancy never silently gets unscoped data.

### Turning organizations on later

If the project already has rows, switching `organizations` on is a data migration, not just a new
column. `panther migration:create` **refuses** (exit code 2) and points to the command that does
it:

```sh
panther organizations:backfill --name "Acme"
panther migration:run
```

`organizations:backfill --name NAME [--slug SLUG]` writes a migration that creates one
organization, puts every existing row and every user into it and makes the new column
`NOT NULL`. Each user becomes a member: a user with no app-wide roles becomes `member`, and a
user with several app-wide roles collapses to one (`owner` if held, else `admin`, else the first by name), which the migration
prints as it runs. The `user_roles` table is dropped. Review the generated migration before running it.
With `auth` and `mcp` on, existing [personal MCP tokens](#signing-in-an-agent) move into the new organization and
keep working: the migration dates each new membership to its user's `created_at`, so no token counts as older
than its user's membership.

## `audit`

**Gives you:** one audit entry for every mutating action (create, update, any custom action),
whether it succeeded, was denied or failed, with the door (`rest`, `graphql` or `tool`), the actor and the
record, in the `bast_audit_entries` table. Reads are not audited. When a call came through a personal
[MCP token](#signing-in-an-agent), the entry's nullable `credential` column holds that token's name (it is empty
for every other call).

**Redacted from the stored inputs** (the value becomes `"[redacted]"`, the key stays):

- any key whose name contains password, passwd, secret, token, authorization, api key
  (`api_key`, `api-key`, `apikey`), credential, cookie, private key or session, in any case;
- every `field(hidden=True)` of the action's models (its resource, its record parameters, and any
  model whose `input_model()`, or a subclass of it, it takes), whatever the field is called: as an
  argument, inside a model input, or nested in a list, dict, type alias, TypedDict or dataclass.
  Any key with that name is redacted at any depth.
  Hidden fields are found from the declared parameter types, so a model validated only inside a
  custom validator is not covered.

Secrets written inside free-text values are not redacted.

**Needs:** `database`. No settings.

## `jobs`

**Gives you:** background work. A `Job` is an action that is queued instead of run, and a worker
runs it later, outside the request. You get `Job.dispatch`, retries with backoff, a time limit,
progress reporting, a job status you can read over REST and GraphQL, recurring jobs declared in
`config/schedule.py`, and the `panther worker`, `panther scheduler`, `panther jobs:failed` and
`panther jobs:retry` commands.

**Needs:** nothing in `features` (add `database` if a job takes a record, and `auth` if jobs are
queued by signed-in users). With `QUEUE_DRIVER=redis` (the default) it needs `REDIS_URL` and
`pip install "Bast[jobs]"`. With `QUEUE_DRIVER=memory` it needs neither.

| Setting | Default | Meaning |
|---|---|---|
| `QUEUE_DRIVER` | `redis` | `redis` (shared by the app and its workers) or `memory` (this process only; nothing runs the jobs except `run_pending`) |
| `REDIS_URL` | none | for example `redis://localhost:6379/0`; kept secret in logs and errors |
| `JOB_STATUS_RETENTION` | `604800` | seconds a finished job's status can be read (seven days); at least `3600` when `config/schedule.py` has entries (startup refuses less) |
| `JOB_VISIBILITY_MARGIN` | `30` | seconds added to a job's time limit before a job nobody settled is handed out again |

Redis 7 (or Valkey 7 or 8), a single server: not a cluster.

### A job

```python
from bast import Context, Job

class ImportCustomers(Job):
    """Create customers from a list, reporting progress as it goes."""

    policy = "customers.import"
    timeout = 600      # seconds a run may take (default 300)
    retries = 2        # extra tries after a failure (default 3)

    async def handle(self, ctx: Context, customers: list[NewCustomer]) -> None:
        await ctx.progress(0, len(customers), "starting")
        for done, new in enumerate(customers, start=1):
            await Customer(name=new.name, email=new.email).save()
            await ctx.progress(done, len(customers), f"imported {new.name}")
```

A job is written like any other action: a docstring, a `policy`, and `handle(self, ctx, ...)` with
typed inputs. Its policy applies and every attempt writes an audit entry (the door is `job`). No
door serves it: the only way in is `dispatch`.

| Attribute | Default | Meaning |
|---|---|---|
| `queue` | `"default"` | the queue it waits in |
| `retries` | `3` | how many times a failed run is tried again |
| `backoff` | `5.0` | seconds before the first retry; retry *n* waits `backoff * 2**(n-1)`, at most an hour |
| `timeout` | `300.0` | seconds a run may take; then it is cancelled and counts as failed (`TimeoutError`) |

`delay` and `actor` are `dispatch`'s own arguments, so a job cannot take inputs with those names
(Bast refuses the class with `ImportCustomers.handle cannot take delay: dispatch() uses those
names`).

### Queueing a job

```python
job_id = await ImportCustomers.dispatch(customers=rows)            # as soon as a worker is free
job_id = await ImportCustomers.dispatch(customers=rows, delay=60)  # not before 60 seconds from now
```

`dispatch` returns the job's id. What happens depends on where you call it:

- **Inside an action** (or `bast.context()`): the inputs are checked now (`InvalidInput`, nothing
  queued) and so is the job's policy, for the caller (`PolicyDenied`, nothing queued). The job
  runs as that same actor, in that same organization, and is queued only after the action
  commits: if the action rolls back, the job never existed. A read-only action (`mutates = False`)
  cannot queue a job that writes: `dispatch` raises `ConfigurationError: lookup_customer is
  read-only: it cannot queue import_customers, which mutates`, nothing is queued, and the action
  is audited `failed` like any refused write. It may queue a job that is itself `mutates = False`.
- **Outside any context** (a script): the job is queued at once and runs as a system actor named
  `dispatch`, in no organization, or as the `actor=` you pass. Its policy is checked when it runs.
- **In an event handler**: handlers run with no context, so a job dispatched there is "outside any
  context": it runs as the system actor `dispatch`, which holds every role, in no organization,
  not as the user whose action raised the event. If the job should act for that user, wrap the
  dispatch in `bast.context(actor=...)` in the handler, or pass `actor=`.

`delay` must be a finite number of seconds, 0 or more (anything else is `InvalidInput`).

If Redis cannot be reached at the moment a committed action tries to queue its job, the failure is
logged (`Could not queue job NAME (id ID) on queue 'default': ConnectionError`) and the job is
lost. The action has already committed.

### Running jobs

```sh
panther worker                          # serves the "default" and "mail" queues, 4 jobs at once
panther worker --queue emails --queue default --concurrency 8
```

With no `--queue` a worker serves `default` and `mail` (the queue of the `mail` feature); `--queue`
can be repeated (earlier queues are served first) and replaces both; `--concurrency` is 1 to 256 (default
4). The worker prints `Worker serving default, mail (concurrency 4)` to stderr, then one line per
finished job on stdout:

```text
import_customers 7rQ2xk0V3m9uYb1HcPzE_A succeeded attempts=1
```

`SIGTERM` or `SIGINT` stops it: it stops taking jobs and waits for the running ones. A second
signal quits at once. If Redis cannot be reached at start, it stops with `Could not reach Redis:
ConnectionError (details withheld: they may contain the Redis URL)`. If Redis goes away while it
is running, it logs the error by class name and keeps trying.

Run as many workers as you like, on as many hosts as you like: a job is handed to one worker at a
time. A job handed to a worker that dies or hangs is handed out again once its `timeout` plus
`JOB_VISIBILITY_MARGIN` has passed.

Before each run, the worker looks the actor up again. If the user was deleted, deactivated or has
left the organization, the job does not run.

### What becomes of a job

| Outcome | State | Retried? |
|---|---|---|
| it returns | `succeeded` | |
| it raises an error (a timeout too) | `retrying`, then `failed` once the retries are used | yes, with backoff |
| its policy refuses the actor, or the actor is gone | `denied` | no |
| its inputs no longer validate, or a record it names is gone | `failed` | no |
| it hits a configuration error (for example a job that is `mutates = False` writes), or the actor cannot be looked up in this app | `failed` (`ConfigurationError`) | no: retrying cannot fix configuration |
| a feature it `requires` is off in the worker's app | `failed` (`ConfigurationError`), never run; audited as the system actor `jobs` | no: retrying cannot fix configuration |
| its signature is missing or wrong | `failed` (`EnvelopeRejected`) | no, and it is never run |

A job that is `failed` or `denied` is **parked**: set aside, not run again. List the parked jobs
and queue one again once the cause is fixed:

```sh
panther jobs:failed [--limit N]     # ID NAME STATE ERROR ATTEMPTS FINISHED, or "No parked jobs"
panther jobs:retry JOB_ID           # "Queued JOB_ID again with its attempts reset"
```

`jobs:retry` of an id that is not parked says `No parked job with that id`. An id that starts with `-`
(about 1 in 64 do) is passed as it is, with no `--` needed. Both commands read the
Redis queue, so they refuse `QUEUE_DRIVER=memory`.

The `ERROR` is always the class name (`TimeoutError`, `PolicyDenied`), never the message, since a
message can hold anything the job saw.

### Progress and status

Inside a job, `await ctx.progress(done, total=None, note=None)` records how far it has got.
Anywhere else it raises `ConfigurationError: progress is only available inside a running job`.

Anyone who may read a job can ask for its status with its id:

```sh
curl -s localhost:8000/api/jobs/status -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"job_id": "7rQ2xk0V3m9uYb1HcPzE_A"}'
```

```graphql
{ jobStatus(jobId: "7rQ2xk0V3m9uYb1HcPzE_A") }
```

```json
{"id": "7rQ2xk0V3m9uYb1HcPzE_A", "name": "import_customers", "state": "running", "attempts": 1,
 "done": 40, "total": 100, "note": "imported Grace", "error": null,
 "created_at": "2026-12-03T10:00:00Z", "finished_at": null}
```

`state` is `queued`, `running`, `retrying`, `succeeded`, `failed` or `denied`. The status never
shows the job's inputs, its queue or who queued it. Over GraphQL the whole status comes back as one
JSON value.

Who may read it:

- **without `auth`**: anyone who holds the job id;
- **with `auth`**: the actor that queued it (same type, id and organization), unless a system or
  anonymous actor queued it;
- **with `organizations`**: also an owner or admin of the job's organization (policy `jobs.view`).
  `jobs.view` is built in and cannot be overridden by your own policies.

Every refusal, an unknown id and an expired status all answer the same `not_found`, so nobody
learns which ids exist. A finished status can be read for `JOB_STATUS_RETENTION` seconds.

### Tests and scripts

With `QUEUE_DRIVER=memory` the queue lives in the process that dispatches, and nothing runs until
you say so:

```python
from bast.jobs import run_pending

await ImportCustomers.dispatch(customers=rows)
ran = await run_pending()          # runs every due job, returns how many
```

`run_pending` raises `QueueUnavailable` when the queue keeps failing, rather than answering "0 jobs"
for a queue it could not reach.

### Signed jobs, and rotating `APP_KEY`

With `APP_KEY` set, every queued job is signed (HMAC-SHA256, with a key derived from `APP_KEY`), and
the worker refuses a job whose signature is missing or wrong. Someone who can write to your Redis
but does not hold `APP_KEY` cannot change who a job runs as or what it is given. They can still
copy a job they have seen and queue it again (there is no nonce or expiry), and it runs again as
the same actor, as long as that actor is still valid.

**Rotating `APP_KEY` invalidates every job still waiting.** Each one is refused and parked as
`EnvelopeRejected`. Let the queue drain before you change the key, or queue the jobs again after.
`jobs:retry` does not help: the stored signature is for the old key.

Without `APP_KEY` (no `auth`), jobs are not signed and only system and anonymous actors exist.
**Anyone who can write to your Redis can then queue any job by hand and have it run as a system
actor, which holds every role** (the worker rebuilds a stored `system` actor without any check).
Keep that Redis private, or set `APP_KEY`. Job statuses are never signed, with or without it: they
tell `job_status` who may read a status, so write access to Redis already means reading every job
and its inputs.

### Retries, redelivery and time limits

A job is run at most `retries` + 1 times. A run that raises an ordinary error or times out is retried with backoff (a refused policy, a
missing record, invalid input or a configuration error parks it at once, as the table above says);
a worker that dies or hangs without settling the job gets it delivered again after its time limit
plus `JOB_VISIBILITY_MARGIN`, and that counts too: past the limit the job is parked as `failed`
with the error `AttemptsExhausted`, without running (see `panther jobs:failed`), and audited once:
a worker that hung on it and wakes after another worker parked it writes nothing. A failing run is
logged with its traceback at ERROR on the `bast.jobs` logger (the traceback can hold values, as
in the REST log; the job's inputs are never logged by Bast itself).

Delivery is at least once, so write jobs that can safely run twice. In particular, a job cancelled
at its time limit while its transaction is committing may already have committed: its attempt is
recorded as failed and the job is retried.

### Recurring jobs

Declare them in `config/schedule.py`, next to `config/app.py`, as a list named `schedule`.
The schedule is read from the same package as the features: `config` by default, or the one given
as `Bast(config_package="myshop.config")`. An app given `features=[...]` in code reads no schedule
unless it also passes `config_package` (so no `config/schedule.py` is imported from whatever
directory the process happens to start in).

```python
# config/schedule.py
from bast import Schedule, every_minutes, weekly

from myshop.jobs import SendWeeklySales, SweepExpired

schedule = [
    Schedule("weekly-sales", SendWeeklySales, weekly("mon", "07:00"), timezone="Europe/London"),
    Schedule("sweep", SweepExpired, every_minutes(10), inputs={"older_than_days": 30}),
]
```

Run `panther scheduler` next to the workers. It queues each entry's job whenever its cron matches;
a worker runs it like any other job. Each time an entry matches is a **fire**.

| Field | Meaning |
|---|---|
| `name` | unique; lowercase letters, digits, `_`, `.`, `-` (at most 64). Names the entry, its claims and its actor |
| `job` | the `Job` class |
| `cron` | five fields (minute hour day-of-month month day-of-week; `*`, lists, ranges and steps; `mon` and `jan` names; Vixie rules for day-of-month and day-of-week together), or a helper |
| `inputs` | the job's inputs, checked when the app starts (default none) |
| `timezone` | an IANA name such as `Europe/London` (default `UTC`) |
| `organization` | queue the job in this organization (needs `organizations`) |
| `per_organization` | queue one job in every organization (needs `organizations`); not together with `organization` |

The helpers return a cron string: `every_minutes(n)`, `hourly(minute=0)`, `daily(at="00:00")`,
`weekly(day, at="00:00")` (`"mon"` to `"sun"`) and `monthly(day=1, at="00:00")`. A bad entry (an
unknown job, a cron that does not parse, an unknown time zone, inputs the job refuses, a name
used twice, a field of the wrong type such as a helper passed uncalled (`daily` for `daily()`),
`inputs` that are not a mapping, an `organization` that is not a positive id, or a
`per_organization` that is not `True` or `False`) stops the app at start-up with a message naming
the entry, not at the first fire. `panther scheduler` also refuses to start when an entry's
`organization` does not exist, naming the entry and the id.

`panther scheduler` needs `QUEUE_DRIVER=redis`, like the worker, and refuses the memory driver. On
start it prints one line per entry (name, cron, time zone, next fire in UTC; `-` when it has none
within a year) and `Scheduler serving N entries` (`1 entry`) to stderr, then `queued NAME as job
ID` for each job it queues, as it queues it. With no entries it stops with `config/schedule.py has no entries: nothing to
schedule`; in an app that gives its features in code without a `config_package`, no schedule is
read, and it says so (`config/schedule.py was not read: ...`). `SIGTERM` or `SIGINT` stops it after
the current pass, or while it is still connecting to Redis at start (exit 0); a second signal quits
at once (exit 130). If Redis cannot be reached at start it stops with the same withheld-details
message as the worker.

**Once per fire.** The scheduler wakes every minute. For each fire it first claims it in Redis,
under the entry name and the fire's UTC minute (and the organization, for `per_organization`),
and only the scheduler that wins the claim queues the job. So running more than one scheduler is
safe, and is the way to keep fires going when one host is down: each fire is normally queued by
one of them. Claims last three hours: the 60-minute catch-up below plus two hours of allowance
for the schedulers' clocks to disagree. Keep the clocks of the hosts running schedulers within two
hours of each other (NTP does far better); further apart, a fire could be queued twice.

That is at most once, not exactly once:

- A scheduler that dies between claiming a fire and queuing it loses that fire.
- A queue that fails is logged and its claim released, and the next pass of the same scheduler
  tries that fire again (a minute later, and on each pass after, for as long as the fire is within
  the 60-minute catch-up); another scheduler may queue it first.
- If the queue fails after the job was in fact written (a timeout, for example), the claim is
  released too and the fire is tried again, but it is not queued twice: a fire's job id is derived
  from its claim (with a key derived from `APP_KEY`), and the queue refuses an id it already holds
  (waiting, running, parked, or finished with its status kept). Without an `APP_KEY` of at least
  32 bytes the ids are random, and in rare cases such a fire is queued again. The id is refused
  only while the job or its finished status is kept, so with a schedule `JOB_STATUS_RETENTION`
  must be at least `3600` (the catch-up hour): the app refuses to start with less. The retry is
  printed as `already queued NAME as job ID`. Write scheduled jobs so that a repeat is
  harmless, as with any job.
- Fires missed while no scheduler runs are not made up. A scheduler that starts part-way through a
  minute queues that minute's fires (it counts as running then), but none from before it started.
  A running scheduler that slept through some minutes (a stalled host, failed passes) catches up on
  at most the last 60 minutes, and logs a warning naming each entry and how many older fires it
  dropped (only fires that were never queued are counted).

**One entry never holds up another.** Each pass runs the entries side by side, each with up to 50
seconds of its own. An entry whose organizations cannot be read, or whose claims or queue fail, is
logged (`schedule entry 'NAME': skipped this pass`, with the error's class only) and tried again
next pass; the other entries carry on. Each read of organization ids is bounded by the time left in
the entry's 50 seconds: a read that hangs is logged as `skipped this pass (TimeoutError)`, and the
scheduler keeps its once-a-minute passes (the hung read gets half a second to clean up, then
finishes in the background, so even a database that stops answering cannot hold the pass). A `per_organization` entry reads the organization ids 1,000
at a time and queues up to 32 of its jobs at once; if it runs out of time it logs that and the next
pass carries on where the claims show it stopped.

**Daylight saving.** Fires follow the entry's time zone. A local time that does not exist (clocks
going forward) never fires: in `Europe/London`, `30 1 * * *` skips the March night the clocks jump
from 01:00 to 02:00. A local time that happens twice (clocks going back) fires once if the hour is
fixed (the same entry fires once the October night 01:30 comes round twice), and in both passes if
the hour field starts with `*` (`hourly`, `every_minutes`, `*/15 * * * *`), so a frequent entry
never goes quiet for an hour. Use `UTC` when a schedule must not move.

**Who runs it.** A scheduled job runs as the system actor `schedule:<name>` (`schedule:weekly-sales`),
which holds every role, so the job's policy passes; the audit trail names it. With `organization`
or `per_organization` it runs in that organization (a job per organization, for the second);
otherwise in none. Nobody queued it, so with `auth` on its status is readable only by owners and
admins (holders of `jobs.view`) of the job's organization. A scheduled job that has no organization
therefore has no reader through `job_status`; have it write what you need to read.

## `mail`

**Gives you:** outgoing mail through named mailers: invitations and password resets, and
`bast.mail.send` for your own messages. Your code never names a provider; configuration does.

**Needs:** nothing to start: `MAIL_MAILER` defaults to `console`, which records messages and logs
their recipients and subject (never the body) and delivers nothing. Real delivery needs a mailer
(below) and a from address. With `jobs` on as well, it needs `APP_KEY` (at least 32 bytes): queued
mail is signed and encrypted with it (see [Retries](#retries-jobs-and-the-mail-queue)).

### Sending

```python
from bast.mail import Attachment, send

await send("ada@example.com", "Welcome", "Hello Ada")
await send(
    ["a@example.com", "b@example.com"],
    "Your receipt",
    "Thanks for your order.",             # the text body; html="<p>..</p>" for an HTML one, or both
    html="<p>Thanks for your order.</p>",
    cc=["accounts@example.com"], bcc=[], reply_to=["help@example.com"],
    attachments=[Attachment("receipt.pdf", pdf_bytes, "application/pdf")],
    headers={"X-Order": "1042"}, tags={"campaign": "receipts"},   # tags: provider metadata, may be ignored
    mailer="billing",                      # a named mailer; the default (MAIL_MAILER) without it
    sender="Shop <orders@example.com>",    # overrides the mailer's from address
)
```

A message needs a recipient and at least one body. `send` raises `InvalidInput` (naming the field,
never the value) for a bad address, a line break in a header or no body, and `ConfigurationError`
for an unknown mailer; both before anything is sent. Inside an action `send` returns at once and the
message goes out once the action commits: never for a rolled-back action, never while it holds a
database transaction. Outside an action it goes out now.

### Mailers

A mailer is a transport plus its default from address. Without `config/mail.py`, `MAIL_MAILER`
names one built-in transport, configured from the environment:

| `MAIL_MAILER` | Needs | Optional |
|---|---|---|
| `console` (default) | nothing | |
| `memory` | nothing (keeps messages for tests) | |
| `smtp` | `MAIL_HOST`, `MAIL_FROM_ADDRESS` | `MAIL_PORT` (587), `MAIL_USERNAME`, `MAIL_PASSWORD` |
| `mailgun` | `MAILGUN_DOMAIN`, `MAILGUN_SECRET`, `MAIL_FROM_ADDRESS`; `pip install "Bast[mailgun]"` | `MAILGUN_ENDPOINT` (`https://api.mailgun.net`; the EU is `https://api.eu.mailgun.net`) |
| `resend` | `RESEND_KEY`, `MAIL_FROM_ADDRESS`; `pip install "Bast[resend]"` | |
| `ses` | `SES_REGION`, `MAIL_FROM_ADDRESS`; `pip install "Bast[ses]"`; credentials: `SES_KEY` + `SES_SECRET` (both), or AWS's credential chain (see below) | `SES_PROFILE` (an `~/.aws` profile for the chain) |

`MAIL_FROM_ADDRESS` is the default from address. A delivering mailer with no from address, a
from address that is not an address (`shop@example.com` or `Shop <shop@example.com>`; checked by
the same rule as every recipient), a missing credential or a missing extra stops startup with a
message naming what to set or install. An empty value counts as unset.

For several mailers, a custom one, or per-mailer options, add `config/mail.py`. It defines
`mailers`, a dict of name to options; `transport` is required, `from` is that mailer's from address
(else `MAIL_FROM_ADDRESS`), and the rest are the transport's options. `MAIL_MAILER` then names the
default among them.

```python
from bast.settings import get_settings

settings = get_settings()   # the environment and .env (os.environ alone would miss .env)

# Pass the SecretStr settings as they are: a missing required one is a startup error naming it.
mailers = {
    "console": {"transport": "console"},
    "mailgun": {"transport": "mailgun", "domain": "mg.example.com", "secret": settings.mailgun_secret,
                "from": "Shop <shop@example.com>"},
    "smtp": {"transport": "smtp", "host": "smtp.example.com", "port": 587,
             "username": "shop", "password": settings.mail_password, "from": "shop@example.com"},
    "main": {"transport": "failover", "mailers": ["mailgun", "smtp"]},   # try mailgun, then smtp, each from its own address
}
```

Options by transport (each also takes `timeout`, in seconds, default 30, except `console`, `memory` and `failover`):

| Transport | Options |
|---|---|
| `console`, `memory` | none |
| `smtp` | `host` (required), `port` (587), `username`, `password` |
| `mailgun` | `domain`, `secret` (required), `endpoint` |
| `resend` | `key` (required), `endpoint` |
| `ses` | `region` (required); `key` and `secret` (both or neither), `token` (a session token), `profile` (with neither key nor secret), `endpoint` |
| `failover` | `mailers`: the list of mailer names to try, in order |

An `endpoint` (and `MAILGUN_ENDPOINT`) must be an `https://` URL; plain `http://` is accepted only
for this machine (`localhost`, `127.0.0.0/8`, `::1`: a local fake), and anything else stops startup,
since the API key or signature would travel in the clear.

SMTP uses implicit TLS on port 465, STARTTLS whenever the server offers it, and refuses to send
credentials over a connection without TLS. SES is called through the SES v2 API over `httpx`;
signing is Bast's own, and aiobotocore is used only to find AWS credentials (when no static keys are
given). Mailgun and Resend need only `httpx`.

SES credentials: with `SES_KEY` and `SES_SECRET` (a mailer's `key` and `secret`) Bast signs with
those. With neither, it reads AWS's standard credential chain through aiobotocore (installed by
`Bast[ses]`): the `AWS_ACCESS_KEY_ID` family of environment variables, the `~/.aws` profile named
by `SES_PROFILE` (a mailer's `profile`; else `AWS_PROFILE` or `default`), SSO, web-identity roles
(IRSA) and the EC2, ECS or Lambda role. Credentials that expire (roles, SSO) are re-read when they
near expiry, so a long-running app keeps signing with current ones; nothing is cached beyond what
aiobotocore itself refreshes. Precedence: static keys, then `SES_PROFILE` (botocore then ignores
the `AWS_*` key variables for that profile), then the default chain; a profile together with static
keys stops startup. Like the HTTP clients, the SES transport is used from one event loop at a time.
If the chain finds nothing at send time (a metadata lookup that failed quietly) the send is
retryable, not permanent. At startup Bast resolves the chain once and refuses to start,
naming `SES_KEY`/`SES_SECRET` or an AWS profile or role, if it finds nothing; that check gives up
after 10 seconds, so an instance-metadata lookup that stalls off AWS cannot hang startup. Secret
keys and session tokens never appear in an error, a log line or a `repr` (an access key ID may, when
SES quotes it: it identifies the key and is not a secret). A `failover` mailer tries each
listed mailer in turn and moves on after any failure; if all fail, the error is retryable when any
failure was retryable, else permanent. Each member sends from its own mailer's address (its `from`,
else `MAIL_FROM_ADDRESS`), since a backup provider would refuse the first one's verified sender; a
message's own `sender` overrides that for every member. The failover's own `from` (else
`MAIL_FROM_ADDRESS`) is only a fallback for a member without one, so a failover whose members all
have a `from`, as in the example above, needs no `MAIL_FROM_ADDRESS`. A failover that names itself,
an unknown mailer or forms a cycle stops startup.

### Retries: jobs and the `mail` queue

Without the `jobs` feature, mail is sent after the commit, in the request: a slow provider shows up
as request latency, and a failed send is logged (recipient count and subject, never the body), not
raised. With `jobs` on, every message is queued as a `mail.send` job on the `mail` queue and a
worker sends it, so the request never waits on a provider, and a failure is retried with backoff
(up to 5 retries, starting at 30 seconds). `panther worker` serves `default` and `mail` unless you
pass `--queue`, which replaces both: `panther worker --queue default` leaves mail unsent, and
`panther worker --queue mail` runs a worker for mail alone. Nothing sends queued mail but a worker.

A failure is either:

- **Retryable**: a network error, a timeout, HTTP 429 or 5xx, an SMTP 4xx reply (greylisting
  included). The job is tried again, and a failover mailer moves on to the next mailer.
- **Permanent**: a refused recipient or sender, bad credentials, any other HTTP 4xx, an SMTP 5xx
  reply. The job is parked at once, with no retries; `panther jobs:failed` lists it.

A message whose attachments total more than 10 MiB (`MAX_QUEUED_ATTACHMENT_BYTES`) is refused with
`InvalidInput` when `jobs` is on, because it travels base64-encoded in the job. Sent directly, Bast
sets no cap (the provider has its own). If Redis is down at the moment a committed action queues
its mail, the failure is logged and the mail is lost, as for any job.

What is never logged: a body, an attachment, an API key, a password, a secret access key or
session token, a URL holding credentials, or a raw response body. An AWS access key ID can appear
when SES echoes it in an error: it is an identifier, not a secret. A log line holds at most the recipients and the subject, and an HTTP
provider's failure line names the provider, the HTTP status and the provider's error code. It can also carry a short excerpt
of the provider's own JSON error text, capped at 200 characters with known keys and secrets masked.

Three things to know about queued mail. Mail jobs are not audited (`mutates = False`): sending mail
changes no data, the action that sent it is audited, and an audit row would store reset tokens.
The queued message is encrypted: the job's inputs are the mailer's name and the message (body,
addresses, attachments) as AES-256-GCM ciphertext under a key derived from `APP_KEY`, so someone who
can read Redis cannot read a reset token or a body, and a parked mail job keeps only ciphertext. A
ciphertext that does not decrypt parks the job at once, with no retries. And so `mail` with `jobs`
needs `APP_KEY` (at least 32 bytes; `panther generate:key`) and `Bast[jobs]` (which installs
`cryptography`): startup stops without them. Rotating `APP_KEY` leaves queued mail unreadable as
well as unsigned, so drain the `mail` queue first.

### Writing a transport

A transport is one small class (`bast.mail.Transport`): `async send(message, *, sender) -> Sent`
and `async close()`. It returns `Sent(provider_id=...)` on success and raises
`RetryableMailError` or `PermanentMailError` for a failure, never a return value.

```sh
panther create:mailer Postmark
```

writes `mailers/postmark.py`, a `PostmarkTransport` and a `make_postmark_transport(options)`
factory, and `tests/test_postmark_mailer.py` (plus an empty `tests/__init__.py` when there is none,
so plain `pytest` can import `mailers`). The generated transport records messages in memory,
so its test passes as generated; replace the marked TODO in `send` with the provider calls and
keep the test passing. The generated test needs `pytest` and `pytest-asyncio` in the project. The test is a subclass of `bast.mail.testing.TransportContract`, the same
suite the built-in transports pass: it checks every part of a message is delivered, that the two
failure kinds raise the right errors, that the message is not mutated, that ten concurrent sends
work, and that `close` can be called twice. It needs a fake backend for your provider (the
`make_transport`, `make_failing_transport`, `delivered` and `delivered_senders` hooks).
`create:mailer` never overwrites a file, and refuses the built-in names.

To use it, make the name available and name it in `config/mail.py` (`"transport": "postmark"`):

- in your app: `register_transport("postmark", make_postmark_transport)`
  (`from bast.mail import register_transport`), before `Bast(...)` is created: the mailers are built,
  and their transports looked up by name, when the app is; or
- from a package: declare an entry point in the group `bast.mail.transports` in its
  `pyproject.toml`, and installing the package makes the name available with no change to the app:

  ```toml
  [project.entry-points."bast.mail.transports"]
  postmark = "bast_mail_postmark:make_postmark_transport"
  ```

Names resolve in that order: registered, built-in, entry point. An entry point never replaces a
built-in name (a package cannot take over `smtp`); `register_transport` can, since it is your own
code. A transport must work from any event loop, one after another (the app's, a worker's).

### Password reset and unmailable addresses

Mail checks every address by one rule, and the `Email` input type used by registration and
invitations uses it too, so every address Bast accepts can be mailed. See the password reset note
under [`auth`](#auth).

## `storage`

**Gives you:** files on named disks. You put a file, read it, stream it, delete it, and hand a
client an expiring link to download a file or to upload one straight to the disk. There are two
kinds of disk: `local` (a directory, for development and small apps) and `s3` (AWS S3, DigitalOcean
Spaces, Cloudflare R2, MinIO). Your code asks for a disk by name and never cares which kind it got.
Inside an organization, a disk only sees that organization's files.

**Needs:** nothing in `features` beyond `"storage"` (add `organizations` and `auth` if you want
files kept apart per organization). A local disk needs `APP_KEY` (at least 32 bytes): its links are
signed with a key derived from it. An `s3` disk needs `pip install "Bast[s3]"`.

| Setting | Default | Meaning |
|---|---|---|
| `STORAGE_DISK` | `local` | the default disk. Without `config/storage.py` it is `local` or `spaces`; with it, the name of one of its disks |
| `STORAGE_ROOT` | `storage` | the `local` disk's directory (without `config/storage.py`), relative to the working directory of each process when it starts. Empty is refused. Use an absolute path when a worker or scheduler may start somewhere else than the web app |
| `APP_URL` | `http://127.0.0.1:8000` | where the app is reached: local links point here. An absolute `http`/`https` URL with a host and no credentials (`user:pw@`), query or fragment, checked at startup. While it is still the default, startup logs a warning (set it in production, or every link points at 127.0.0.1) |
| `SPACES_KEY`, `SPACES_SECRET`, `SPACES_REGION`, `SPACES_BUCKET` | none | the `spaces` disk (`STORAGE_DISK=spaces`, no `config/storage.py`). All four are required |
| `SPACES_ENDPOINT` | `https://<region>.digitaloceanspaces.com` | the Spaces endpoint, if it is not the usual one |
| `SPACES_PATH_STYLE` | `false` | put the bucket in the URL path instead of the host name (for MinIO standing in for Spaces, see [Testing against MinIO](#testing-against-minio)) |
| `UPLOAD_MAX_BYTES` | `10485760` | the ceiling of every upload link, on every disk: `upload_link(max_bytes=...)` above it is `ValueError`. Must be above zero (checked at startup) |

### Using a disk

```python
from datetime import timedelta

from bast.storage import disk

# in an action or a job, once the app is built (`data` is bytes); scripts and event handlers: see Organization scoping
stored = await disk().put("reports/q1.csv", data, content_type="text/csv")   # bytes, or an async iterator of bytes
stored.size, stored.content_type                                             # a StoredFile

body = await disk().read("reports/q1.csv")           # all of it; FileNotFoundError when there is none
async for chunk in disk().stream("reports/q1.csv"):  # in chunks of at most 64 KiB (chunk_size=...)
    ...
await disk().exists("reports/q1.csv")                # True or False
await disk().size("reports/q1.csv")                  # bytes
await disk().info("reports/q1.csv")                  # a StoredFile: size and content type
await disk().delete("reports/q1.csv")                # a missing file is not an error

url = await disk().download_link("reports/q1.csv", expires_in=timedelta(minutes=5), filename="q1.csv")
link = await disk().upload_link("avatars/ada.png", content_type="image/png", max_bytes=2_000_000)
```

`disk()` is the default disk (`STORAGE_DISK`). `disk("media")` is the disk named `media`. A put
replaces any file at the path, and a put that fails leaves no half-written file. A path is a
relative path like `reports/q1.csv`. Bast refuses `..`, a leading `/`, a backslash, an empty
segment, a control character, a percent-escape (`%2e`), `$`, `{` and `}` (S3 would read `${filename}`
in an upload link as "any key with this prefix"), and a path ending in `.bast-tmp` (the local disk's
in-progress writes), with `ValueError`, on every disk.

The interface every disk implements is the `Disk` protocol in `bast.storage.base`. `bast.storage.disk`
is the `disk()` function (so `from bast.storage import disk` gives you the function, and
`from bast.storage.base import Disk` the type). Your own disk can prove itself with
`bast.storage.testing.DiskContract`, the test suite the built-in disks pass.

Here it is in an action. This one hands back a download link for an order's invoice (the shop
example in [`examples/shop`](https://github.com/moluwole/Bast/blob/main/examples/shop/README.md) has it):

```python
# examples/shop/actions.py (imports left out: Action, Context, NotFound, disk, timedelta)
class OrderInvoiceLink(Action):
    policy = "orders.get"
    mutates = False

    async def handle(self, ctx: Context, order: Order) -> InvoiceLink:
        path = f"invoices/order-{order.id}.pdf"
        if not await disk().exists(path):
            raise NotFound("This order has no invoice")
        url = await disk().download_link(path, expires_in=timedelta(minutes=5))
        return InvoiceLink(url=url, expires_in=300)
```

### Errors in actions and jobs

A disk raises plain Python errors: `FileNotFoundError` for a missing file, `ValueError` for a path
(or content type, or limit) it refuses, `PermissionError` and `OSError` for a provider or disk that
fails. Left alone in an action they are a `500`, and in a job a retry. Say what they mean:

- `FileNotFoundError` is usually **`NotFound`** (`404`; a job that raises it is parked, not retried).
- `ValueError` from a path the caller gave is **`InvalidInput`** (`422`; also parked in a job).
- A job failure that will fail the same way every time (a file that will never be there, a format
  you cannot read) should be **`NotRetryable`**, so the job is parked at once instead of retried.
  `OSError` and `PermissionError` (a provider that is down or throttling) are worth retrying: let
  them through.

```python
from bast import Action, Context, Job
from bast.errors import InvalidInput, NotFound, NotRetryable
from bast.storage import disk


class ReportText(Action):
    policy = "reports.read"
    mutates = False

    async def handle(self, ctx: Context, name: str) -> str:
        try:
            return (await disk().read(f"reports/{name}")).decode()
        except FileNotFoundError:
            raise NotFound("No such report") from None
        except ValueError:
            raise InvalidInput("Not a report name", details={"name": "Not a valid file name"}) from None


class Unreadable(Exception, NotRetryable):
    """The file is not a CSV: no retry will change that."""


class ImportReport(Job):
    policy = "reports.import"

    async def handle(self, ctx: Context, name: str) -> None:
        data = await disk().read(f"imports/{name}")   # OSError: retried with backoff
        if not data.startswith(b"id,"):
            raise Unreadable(name)                     # parked at once as failed
```

### Disks and `config/storage.py`

Without `config/storage.py` you get the `local` disk, plus `spaces` when `STORAGE_DISK=spaces`.
For anything else, add `config/storage.py`. It defines `disks`, a dict of name to options:

```python
# config/storage.py
from bast.settings import get_settings

settings = get_settings()   # the app's settings: the environment and .env

disks = {
    "local": {"driver": "local", "root": "storage"},
    "media": {
        "driver": "s3",
        "bucket": "my-app-media",
        "region": "nyc3",
        "endpoint": "https://nyc3.digitaloceanspaces.com",
        "acl": "private",
        "key": settings.spaces_key,
        "secret": settings.spaces_secret,   # the SecretStr itself (None when unset)
    },
}
```

Read credentials through `get_settings()`, as above, and pass the `SecretStr` as it is: the disk
unwraps it, and a missing one (None) stops startup with a message naming the disk and `secret`
(`.get_secret_value()` on a missing one would fail with an unhelpful AttributeError instead). With
neither `key` nor `secret` set, the disk uses AWS's credential chain. A config file is plain Python
run at startup: `os.environ` there holds only real environment variables, not the values in `.env`,
which Bast's settings read for you.

`STORAGE_DISK` names the default (`STORAGE_DISK=media`). Every disk in the dict is built when the app
starts.

| Driver | Option | Meaning |
|---|---|---|
| `local` | `root` | required: the directory files live in (relative to the working directory at startup) |
| `local` | `url` | where its links point (`APP_URL` by default) |
| `s3` | `bucket` | required |
| `s3` | `region` | for example `nyc3`, or `us-east-1` |
| `s3` | `endpoint` | for a service that is not AWS. It must be `https` (plain `http` only to `localhost`, `127.0.0.1` or `::1`), so credentials never travel in the clear |
| `s3` | `key`, `secret`, `token` | credentials. Give `key` and `secret` together, or neither to use AWS's standard chain (environment, `~/.aws`, instance and container roles, IRSA, SSO). A `SecretStr` works too |
| `s3` | `profile` | an `~/.aws` profile for the chain |
| `s3` | `path_style` | `True` puts the bucket in the URL path (MinIO). Otherwise a custom `endpoint` gets the bucket as a host name prefix, as Spaces and R2 document |
| `s3` | `timeout` | seconds, for connecting and reading (default 30) |
| `s3` | `acl` | a canned ACL every upload link signs, such as `"private"` (Spaces, MinIO, Ceph). Unset by default: leave it unset on AWS and R2 |
| `s3` | `presigned_post` | `True` (default): upload links are presigned POSTs that cap the size. `False` for providers without POST Object (R2): upload links are PUTs of an exact `size` |

A disk name is part of every local link, so it is 1 to 64 ASCII letters, digits, `_` or `-`, starting
with a letter or digit. A bad name, a missing or unknown option, an option of the wrong type, an
unknown driver, a `STORAGE_DISK` that names no disk, the `s3` extra not installed, or a local disk
without a usable `APP_KEY` stops startup with a message naming what to fix. Nothing waits for the first
request.

Two things that surprise people. `STORAGE_DISK=spaces` still builds the `local` disk as well, so it
still needs an `APP_KEY` of at least 32 bytes. And an empty `STORAGE_ROOT` is refused (it would
otherwise mean the working directory).

### Local disk

Files live under `root/files/`, and each file's content type next to them in `root/meta/`. Writes
are atomic for anyone reading at the same time, but not crash-durable (no fsync). Keep `root`
somewhere only your app can write.

Bast serves local links itself, on `GET` and `PUT` `/storage/<disk>/<path>`. These routes need no
sign-in and no organization header: the signature in the link is the permission. Anything wrong with
a link (bad signature, expired, another path, another method, unknown disk, a path Bast refuses) is
one and the same `403`, whether or not the file exists. Every answer from these routes, errors
included, sends `X-Content-Type-Options: nosniff` and `Cache-Control: private, no-store`. Rotating
`APP_KEY` makes every outstanding link invalid.

### S3 and compatible services

```python
disks = {
    "files": {"driver": "s3", "bucket": "my-app", "region": "eu-west-1"},   # credentials from AWS's chain
}
```

Each file is one object, stored under its path as the key. A put is atomic per object, so a failed
put leaves the old object in place. A stream bigger than 8 MiB is sent as a multipart upload in
8 MiB parts, which is aborted if anything goes wrong. A process that dies in the middle leaves its
parts behind (and the provider bills for them), so give the bucket a lifecycle rule that aborts
incomplete multipart uploads after a few days.

Errors name only the storage path, never the provider's own message, URL or key: a missing object is
`FileNotFoundError`, a refusal by the provider (403, bad credentials) is `PermissionError`, and
anything else (throttling, a 5xx, a missing bucket, a timeout) is `OSError`.

The IAM permissions the disk uses, on `arn:aws:s3:::BUCKET/*` unless noted:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"],
      "Resource": "arn:aws:s3:::BUCKET/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::BUCKET"
    }
  ]
}
```

- `s3:GetObject` is needed to read, and also on every download link: Bast makes a `HEAD` request
  (`head_object`) to learn the stored content type before it signs the link. Links are signed with
  these credentials, so a link can only do what they can.
- `s3:ListBucket` (on the bucket itself) is what makes a missing object a `404`. Without it S3
  answers `403` for a missing object, and Bast reports `PermissionError` instead of
  `FileNotFoundError`.
- `s3:PutObject` covers a put, an upload link (POST or PUT) and the multipart calls (create, upload
  part, complete). With an `acl` set, add `s3:PutObjectAcl`. `s3:AbortMultipartUpload` lets a failed streamed put clean up after itself.
- `s3:DeleteObject` is for `delete`.

The disk keeps one client per event loop and rebuilds it when the disk is used from another loop (a
worker, a test). The app closes its disks at shutdown: the ASGI lifespan does, and so do the
`panther` commands. A script that builds the app and uses its disks closes them itself when it is
done:

```python
import asyncio

import bast.storage
from myapp.app import app   # building the app builds its disks

async def main() -> None:
    try:
        await bast.storage.disk(unscoped=True).put("exports/all.csv", data, content_type="text/csv")
    finally:
        await bast.storage.close()   # every disk of the app, as the app's shutdown does

asyncio.run(main())
```

Close a disk only after every use of it has finished. A closed S3 disk stays closed: using it again
raises `RuntimeError` ("the s3 disk 'media' has been closed") rather than quietly opening a new
connection that nothing would close. If you build an `S3Disk` yourself, `await disk.close()` it
the same way.

### DigitalOcean Spaces

1. Create a Space in the region you want (say `nyc3`). Leave **File Listing** on *Restricted*.
2. Make an access key for Spaces in the control panel. Prefer a key limited to this one Space, with
   read, write and delete.
3. Install the extra: `pip install "Bast[s3]"`.
4. Set the environment (or `.env`):

   ```sh
   STORAGE_DISK=spaces
   SPACES_KEY=...
   SPACES_SECRET=...
   SPACES_REGION=nyc3
   SPACES_BUCKET=my-app-media
   # SPACES_ENDPOINT=https://nyc3.digitaloceanspaces.com    (this is the default for the region)
   APP_KEY=...          # still needed: the local disk is built as well
   ```

   Or use `config/storage.py` as above, which lets you have several disks.
5. Add a lifecycle rule on the Space that deletes incomplete multipart uploads after a few days.
6. If browsers will upload straight to the Space with an upload link, add a CORS rule that allows your
   site's origin and the `POST` method (upload links are presigned POSTs).

Keep the files private. The `spaces` disk signs `acl: private` into every upload link, so a client
cannot store a public file (see [Keeping a bucket private](#keeping-a-bucket-private)). Do not make
the Space or its files public: anyone who needs a file gets it through `download_link`.

### Links and lifetimes

A link is a URL that works without signing in, until it expires.

- A **download link** fetches one file. `disk().download_link(path, expires_in=..., filename=...)`.
- An **upload link** sends one file. `disk().upload_link(path, expires_in=..., content_type=...,
  max_bytes=...)` returns an `UploadLink`: the `url`, the `method` (`PUT` or `POST`), the `headers`
  the client must send, the form `fields` (for `POST`; empty for `PUT`), and `expires_at`. A local
  disk gives a `PUT` link; an S3 disk gives a `POST` link (a presigned POST) unless it is set up
  with `presigned_post=False` (see [Uploads](#uploads)).

`expires_in` is 15 minutes unless you say otherwise. It must be more than zero and at most 7 days
(S3's own limit): anything else is `ValueError`. Make them as short as the job allows: five minutes
for a button the user is about to click, an hour for a large upload.

```python
from datetime import timedelta

link = await disk().upload_link(
    "avatars/ada.png", expires_in=timedelta(minutes=10), content_type="image/png", max_bytes=2_000_000
)
return {"url": link.url, "method": link.method, "headers": dict(link.headers), "fields": link.fields}
```

The client uses the link the way its `method` says.

```sh
# PUT (a local disk, or S3 with presigned_post=False): the file is the body, with every header in
# link.headers (x-amz-acl too, when the disk sets an acl)
curl -X PUT -H "Content-Type: image/png" -H "x-amz-acl: private" --data-binary @ada.png "<link.url>"

# POST (S3 by default): a multipart form with every field in link.fields, in order (acl included
# when the disk sets one), then the file last, as `file`
curl -X POST "<link.url>" -F "Content-Type=image/png" -F "acl=private" -F "key=<fields.key>" \
     -F "x-amz-algorithm=<...>" -F "x-amz-credential=<...>" -F "x-amz-date=<...>" \
     -F "policy=<fields.policy>" -F "x-amz-signature=<...>" -F "file=@ada.png"
```

Leave out the `acl` field and the `x-amz-acl` header when the link has none: a field or header the
link did not sign is refused.

In a browser, build a `FormData`, append every field of `link.fields` in order, append the file
last, and `fetch(link.url, {method: "POST", body: form})` without setting `Content-Type` yourself
(the browser adds the multipart boundary). The file must come last: the provider ignores fields
after it.

Links carry their signature in the URL, so treat them as secrets. Your web server, proxy and load
balancer access logs record the full URL, and so can browsers, referrers and chat tools. Keep
lifetimes short, do not paste links into tickets, and do not log them yourself. Bast never logs
one.

### Downloads

Every download, local or S3, is served so that a stored file cannot run script on your site.

- Local downloads always send `X-Content-Type-Options: nosniff`. (S3 cannot add that header to its
  response. Its links instead force a safe `Content-Type` and, for anything not on the inline list, an
  attachment, which is what stops a stored HTML or SVG file running on your origin.)
- The type sent is the stored type, tidied (lowercase `type/subtype`). A `text/*` type keeps its
  `charset` only if it is one of `utf-8`, `us-ascii`, `iso-8859-1`, `utf-16`, `utf-16le` or
  `utf-16be`; any other charset is dropped. A stored type that does not parse, or none, is sent as
  `application/octet-stream`. S3 links go one step further: a type that is not on the inline list
  below is sent as `application/octet-stream` whatever was stored (a `text/csv` file downloads as an
  octet-stream attachment), while a local download keeps the tidied type (and is still an attachment).
- A file is shown **inline** only if its type is on the allowlist: PNG, JPEG, GIF, WebP and AVIF
  images, PDF, `text/plain`, and any audio or video. Everything else (HTML, SVG, XML, JavaScript,
  an unknown type) is an **attachment**: the browser saves it.
- If the link was made with a `filename`, it is always an attachment, with that name (RFC 6266).
  Without one, an attachment is named after the last part of the path.
- Local downloads also send `Referrer-Policy: no-referrer` and `Cache-Control: private, no-store`,
  and every type except `application/pdf` gets `Content-Security-Policy: sandbox; default-src 'none'`
  (so even a file a browser does open runs no script and loads nothing; a PDF is left out because a
  browser's PDF viewer will not show a sandboxed document). A local download opens the file once,
  so a put that replaces it during the download does not change what is sent. S3 links also force
  `Cache-Control: private, no-store` and `Content-Encoding: identity`. `identity` has been checked
  on MinIO only, not yet on AWS, R2 or Spaces: if you use one of those, check that a stored
  `Content-Encoding` does not leak into your downloads.
- Local downloads do not support HTTP `Range` requests: a download is always the whole file.
- A link does not prove the file exists. A local link to a missing file is a `404` when used.

### Uploads

An upload link is for one path, one content type and one size limit.

- **Send exactly the type the link was made for.** The check compares the upload's `Content-Type`
  to the signed one as plain text. A browser or client that adds a charset
  (`text/plain; charset=utf-8` for a link made for `text/plain`) gets `400` from a local link. An S3
  link has the type signed into it, so S3 itself refuses a different one (`403` on MinIO). Either
  way, send exactly the type the link was signed for: set the header from `link.headers` (or the
  `Content-Type` form field from `link.fields`), and do not let the client choose.
- **No quoted parameters.** A content type may be `type/subtype` or `type/subtype; name=value`,
  each part a plain token. A quoted value (`text/plain; charset="utf-8"`), a comma, a space inside a
  part, a control character, or more than 255 characters is refused with `ValueError`. If you take a
  type from a client, normalise it first (strip what you do not want, then check it) before you
  pass it to `put` or `upload_link`.
- **Every upload link has a size limit.** `max_bytes` is required, and it may be at most
  `UPLOAD_MAX_BYTES` (10 MB by default) on every disk: above it, `upload_link` raises `ValueError`.
- **Local links:** the body may not be larger than `max_bytes` (`413`, and nothing is stored; any
  earlier file stays). A folder in the way (the path is a folder, or sits under a file) is `409`,
  and so is a second upload to the same path while one is still in progress (each app process
  keeps its own list). The body must arrive before the link expires: an upload still sending at the
  expiry is ended with `408` (`request_timeout`), nothing is stored, and the path is free for a new
  link. A local upload link **can be used again** until it expires: it is not
  one-shot. Each upload replaces the file. Keep the lifetime short, or delete the file when you are
  done with it.
- **S3 links (default): a presigned POST.** Its signed policy allows from 1 to `max_bytes` bytes,
  exactly the content type, exactly the key, and exactly the ACL when the disk sets one; the
  provider itself refuses anything else (`400 EntityTooLarge` for a body that is too big, `403` for
  a changed field or a field the policy does not name). Allow `POST` in the bucket's CORS rule for
  browser uploads.
- **S3 links with `presigned_post=False`: a presigned PUT** of an exact size. Cloudflare R2 has no
  POST Object, so give an R2 disk `"presigned_post": False`. `upload_link` then needs the file's
  exact size, `size=` (at most `max_bytes`), and signs it as the `Content-Length` together with
  the content type (and the ACL as `x-amz-acl`, which is in `link.headers`): a body of any other
  size is refused by the provider. Other disks check `size` when you give it and otherwise go by
  `max_bytes`.

```python
link = await disk("r2").upload_link("avatars/ada.png", content_type="image/png", max_bytes=2_000_000, size=48_213)
```

#### Keeping a bucket private

Every object should be private; files leave the bucket through `download_link`. Set the bucket up
so that an upload link cannot make a file public:

- **AWS S3:** keep **Block Public Access** on (all four settings) and set **Object Ownership** to
  *Bucket owner enforced*, which turns ACLs off. Leave the disk's `acl` unset.
- **Cloudflare R2:** do not enable public bucket access (no `r2.dev` URL, no custom public domain on
  this bucket). R2 has no ACLs: leave `acl` unset, and set `presigned_post` to `False`.
- **DigitalOcean Spaces:** keep **File Listing** *Restricted*. Spaces honours object ACLs, so the
  `spaces` disk built from the settings signs `acl: private` into every upload link, and a client
  that sends another ACL (`x-amz-acl: public-read`, or an `acl` form field) is refused. A Spaces disk
  in `config/storage.py` should set `"acl": "private"` too. "Another ACL is refused" holds for POST
  links (the default), whose policy names every field allowed. In PUT mode (`presigned_post=False`)
  the `x-amz-acl` header is signed, but whether Spaces refuses *unsigned* ACL grant headers
  (`x-amz-grant-read` and the like) added to a PUT is not verified: keep Spaces on POST links. All
  of this has been checked against MinIO only; behaviour on Spaces itself is not yet verified
  (follow-up 17tnw2bpvu2).
- **MinIO, Ceph and others that honour ACLs:** set `"acl": "private"`.

### Organization scoping

With `organizations` on, `disk()` inside an action (or any context acting in an organization)
returns that organization's view of the disk. Every path is stored under `org-<id>/`, and links go
only to paths under it:

```python
# in organization 7
await disk().put("invoices/1.pdf", pdf)     # stored at org-7/invoices/1.pdf
await disk().read("org-8/invoices/1.pdf")   # reads org-7/org-8/invoices/1.pdf: not found, never organization 8's file
```

The path is cleaned before the prefix is added, so `..`, a leading `/`, backslashes, control
characters and percent-escapes are refused, and no spelling reaches another organization. The
`StoredFile`s you get back, and the paths in them, are in the view's terms (without the prefix).
A local link's URL does contain the full stored path (`/storage/local/org-7/invoices/1.pdf`), which
is fine: it is signed.

A job runs in the organization it was queued in, so `disk()` in a job queued from an action in
organization 7 (or by a `per_organization` schedule entry) is organization 7's view too.

**With `organizations` on, `disk()` fails closed.** Where it cannot tell whose files are meant, it
raises `PolicyDenied` (a `403` in an action) instead of handing out the whole disk:

- with no context at all: an event handler (handlers run after the commit, with no context) or a
  bare script;
- in a context that came through a door (REST, GraphQL, a tool) without an organization, such as a
  public action or a request with no organization header;
- in any context acting as the anonymous actor without an organization: `bast.context(actor=ANONYMOUS)`,
  or a job queued anonymously (from a public action, say) with no organization.

A context your own code opens with `bast.context(...)` (usually with a system actor), and a job
queued with no organization by anyone but the anonymous actor, get the whole disk: paths as given,
every organization's files. Two rules follow:

- **Never take the organization from request input.** The id you pass to `for_organization(id)`, or
  the `org` of a context you open, must come from something your code trusts (a record loaded in
  the caller's organization, an event payload your code built), never from a field or header a
  client sent.
- **A job queued from a request without an organization runs unscoped** (when the caller is signed
  in, but has no organization: a user without one, an API key acting globally). Such a job reaches
  every organization's files, so it must not take paths from client input.
Code that means to reach past the scoping says so:

```python
disk(unscoped=True)                            # the whole disk, paths as given, anywhere
disk(unscoped=True).for_organization(7)        # organization 7's files, from anywhere

@on("order.paid")
async def store_receipt(order):                # an event handler has no context:
    await disk(unscoped=True).for_organization(order.organization_id).put(f"receipts/{order.id}.pdf", pdf)
```

An event handler can instead open a `bast.context(actor=..., org=...)` in the organization and call
`disk()` inside it. A view cannot be switched to another organization: `view.for_organization(7)`
returns itself, and `view.for_organization(8)` raises `ValueError`. `close()` on a view does nothing
(the disks belong to the app, which closes them at shutdown). Without `organizations`, nothing is
scoped and nothing is refused.

### What is never logged

- A key, secret or token, in any log line, error or `repr`. Config errors name the option and the
  disk, never the value. A disk name, driver or `STORAGE_DISK` value is repeated only when it looks
  like a name (letters, digits, `_`, `-`).
- A link's signature or URL. Bast writes neither into a log nor into an error.
- The provider's own error text, URLs or keys. S3 errors say the storage path and a short code,
  and the provider's exception is not chained.
- File contents. A line about a disk (a failed close, an abort that could not be done) names the
  disk or the storage path and the kind of error, nothing else. Local OS errors name the storage
  path, never the server's directory.

**Paths are logged, and they appear in errors.** A storage path is not a secret to Bast: it is in
error messages (`FileNotFoundError: ... 'invoices/order-12.pdf'`), in the lines above, in local link
URLs (and so in access logs), and in S3 keys. Keep personal data out of paths: name files by ids
(`avatars/user-812.png`, `invoices/order-12.pdf`), not by a person's name, email address or
anything else you would not want in a log.

Your own logs and your proxy's are another matter: see [Links and lifetimes](#links-and-lifetimes).

### Testing against MinIO

MinIO is S3 on your laptop. This is the image CI uses (MinIO's own images are archived, so it is
pinned by digest):

```sh
docker run -d --rm --name bast-minio -p 9000:9000 \
  -e MINIO_ROOT_USER=minioadmin -e MINIO_ROOT_PASSWORD=minioadmin123 \
  bitnamilegacy/minio@sha256:451fe6858cb770cc9d0e77ba811ce287420f781c7c1b806a386f6896471a349c
docker exec bast-minio mc alias set local http://localhost:9000 minioadmin minioadmin123
docker exec bast-minio mc mb local/bast-dev
```

Point a disk at it in `config/storage.py`:

```python
disks = {
    "local": {"driver": "local", "root": "storage"},
    "minio": {
        "driver": "s3",
        "bucket": "bast-dev",
        "region": "us-east-1",
        "endpoint": "http://localhost:9000",   # plain http is allowed to localhost only
        "key": "minioadmin",
        "secret": "minioadmin123",
        "path_style": True,
    },
}
```

and set `STORAGE_DISK=minio`. Upload links are presigned POSTs, so `max_bytes` is enforced by MinIO
just as by S3. When you are done, `docker stop bast-minio` removes it (`--rm`).

To try the settings-only `spaces` disk against MinIO instead (no `config/storage.py`), point the
`SPACES_*` settings at it. MinIO answers bucket host names (`bast-dev.localhost:9000`, the virtual-host
style Spaces uses) only when it is started with `MINIO_DOMAIN`, so the simplest is path style:

```sh
STORAGE_DISK=spaces
SPACES_KEY=minioadmin
SPACES_SECRET=minioadmin123
SPACES_REGION=us-east-1
SPACES_BUCKET=bast-dev
SPACES_ENDPOINT=http://localhost:9000     # plain http is allowed to localhost only
SPACES_PATH_STYLE=true                    # or start MinIO with -e MINIO_DOMAIN=localhost and leave this unset
```

The `spaces` disk signs `acl: private` into upload links; MinIO accepts it.
Bast's own S3 tests run against MinIO the same way: set
`TEST_S3_URL=http://minioadmin:minioadmin123@127.0.0.1:9000` and run `pytest -m s3`.

### Limits, in one place

- Paths are logged and appear in errors and link URLs: use ids, not personal data.
- A file and a folder of the same name (`a`, then `a/b`) depend on the disk: S3 keys are flat, so
  both exist; on a local disk the second put fails (`a` is a file, so it cannot be a folder), and an
  upload is a `409`. Do not rely on either.
- Links are secrets; access logs record them.
- Local upload links are reusable until they expire; a second upload to a path while one is in
  progress is a `409` (checked per app process).
- No `Range` requests on local downloads.
- Upload `Content-Type` is compared exactly; quoted parameters are refused.
- Every upload link is held to `max_bytes`, at most `UPLOAD_MAX_BYTES`; S3 enforces it at the provider.
- An ACL signed on Spaces has been checked on MinIO only.
- `Content-Encoding: identity` on S3 links is verified on MinIO only.
- With `organizations` on, `disk()` without an organization is refused in event handlers, scripts and
  door contexts; system contexts and jobs without one get the whole disk.

## `mcp`

**Gives you:** the actions you mark as tools, served to AI clients over
[MCP](https://modelcontextprotocol.io) (the Model Context Protocol) at `/mcp`, next to `/api` and
`/graphql`. A tool call runs through the same pipeline as a REST call: the same caller, organization,
policy, transaction, audit entry and events. An agent that connects acts as exactly the person (or
API key) whose credentials it holds, with no more rights; with `auth` on, a person can give it a
[personal MCP token](#signing-in-an-agent). It works with any MCP client that speaks
Streamable HTTP; none is special-cased. Read [AI safety](ai-safety.md) before you mark anything.

**Needs:** nothing in `features` beyond `"mcp"`. A tool that reads or writes records needs `database`,
and callers other than anonymous ones need `auth` (and `organizations` for tenancy), exactly as on REST.
Personal MCP tokens need `auth` as well, and add one table, `bast_mcp_tokens` (see
[Signing in an agent](#signing-in-an-agent)).
`pip install "Bast[mcp]"` installs the official MCP SDK; without it, startup stops with
`'mcp' needs: pip install 'Bast[mcp]'`. There are no settings. The path, `/mcp`, is fixed.

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "mcp"]
```

With `mcp` off, nothing is imported, mounted or checked.

### Marking tools

**Only actions you mark become tools.** Marking is the only way an action reaches an agent. Set
`tool = True` on an action, and optionally `tool_description`, the text an AI client reads to decide
when to call it:

```python
class ApproveOrder(Action):
    """Approve a pending order."""

    policy = "orders.approve"
    tool = True
    tool_description = "Approve one pending order by its id. The order cannot be un-approved."

    async def handle(self, ctx: Context, order: Order) -> Order:
        ...
```

`tool_description` is the tool's description; when it is not set, or is empty, the action's docstring
is used. Setting `tool_description` without `tool = True` is a startup error, as is `tool = True` on an
`internal` action. An action that is not marked is invisible to the door, and calling its name is a tool
error `not_found`.

Generated CRUD actions are marked per model with `Meta.tools`, a subset of `Meta.expose`:

```python
class Customer(Model):
    name: str
    email: str

    class Meta:
        expose = ["list", "get", "create"]
        tools = ["list", "get", "create"]   # a subset of expose: an operation not exposed cannot be a tool
```

Naming an operation in `Meta.tools` that is not in `Meta.expose` stops startup, and so does an
operation that is not one of `list`, `get`, `create`, `update`, `delete`. Leave an operation out of
`Meta.tools` and it stays a REST and GraphQL operation only.

### Startup refusals

`Bast(...)` checks the tools when the app is built, so a tool is never silently missing:

| Mistake | What Bast says (abridged) |
|---|---|
| A marked action whose feature is off | `Action 'send_receipt' is marked tool = True but is not served: it needs the 'mail' feature (turn 'mail' on or remove tool = True)` |
| A marked action a feature that is on excludes | `... the 'organizations' feature excludes it (turn 'organizations' off or remove tool = True)` |
| A tool name MCP does not allow | `... its name is not a valid tool name: use 1 to 128 characters from A-Z, a-z, 0-9, _, . and - (set a name)` |
| `tool_description` without `tool = True`, or `tool = True` with `internal` | an error naming the action |
| `Meta.tools` outside `Meta.expose` | an error naming the model and the operation |
| `mcp` on without its extra | `'mcp' needs: pip install 'Bast[mcp]'` |

### What a tool looks like

`tools/list` answers every marked action, to every caller, with no credentials needed (a tool's name and
schema are no more secret than a REST route or the GraphQL schema). There is no paging and no hiding of
tools per caller. Each tool has:

- a **name**: the action's name (`approve_order`, `checkout`; generated ones are `list_customers`,
  `get_customer`, `create_customer`, `update_customer`, `delete_customer`);
- a **description**: `tool_description`, else the docstring;
- an **input schema**: the JSON Schema of the action's input, the same validation REST applies. A record
  parameter is an id argument named after the parameter (`order_id` for `order: Order`), where REST puts
  the id in the path. A generated `get`, `update` or `delete` takes the id the same way: `customer_id` for
  a `Customer`, with the fields to change beside it for `update`;
- **hints** for the client, set only where Bast knows: `readOnlyHint: true` for an action with
  `mutates = False`, `destructiveHint: true` for a generated delete, `destructiveHint: false` for a
  generated create, and nothing for any other action. Hints are advice to the client; they enforce nothing.

A tool's **result** is one text item holding exactly the JSON REST would send (`null` when the action
returns nothing).

### Connecting a client

Point any Streamable HTTP MCP client at `https://<host>/mcp`. The URL is exactly `/mcp`, with no trailing
slash: `/mcp/` is a `404`. Send the credentials as on REST, in HTTP
headers on every request:

- `Authorization: Bearer <access token>`, or `Authorization: Bearer <personal MCP token>` (see
  [Signing in an agent](#signing-in-an-agent)), or `X-API-Key: <key>` (never an `Authorization` and an
  `X-API-Key` header together), and
- with `organizations` on, the organization header (`X-Organization` unless `ORGANIZATION_HEADER` changes it).
  A personal token already names its organization, so the header is optional with one.

```sh
curl -s https://shop.example.com/mcp \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"approve_order","arguments":{"order_id":7}}}'
```

Illustrative: an MCP client runs the initialize handshake and builds these calls for you.

- **Only POST is served.** The door is stateless and answers with JSON; there is no event stream and no
  session. Any other method gets `405` with `Allow: POST`.
- **The ASGI lifespan must run.** The door starts the SDK's session manager in the app's lifespan. A server
  started with lifespan events off (`uvicorn --lifespan off`, for instance) answers `/mcp` with `503` and the
  error code `unavailable` ("Service unavailable"), and logs why on the `bast.mcp` logger. Serve the app with
  lifespan events on, which is how ASGI servers run by default.
- **A foreign `Origin` is refused.** A request that carries an `Origin` header which is not the origin of
  `APP_URL` (scheme, host and port; scheme and host compared without case, default ports normalised) gets
  `403` with the error code `forbidden` and the message "Origin not allowed". A request with no `Origin`,
  which is what command-line and desktop MCP clients send, is not affected. Two consequences: a
  browser-based MCP client served from another origin is refused, and an `APP_URL` that is wrong or is not an
  http(s) URL refuses every request that carries an `Origin`. Set `APP_URL` to the address people really use.
- **Host checks are yours.** As with REST, the door does no `Host` header (DNS-rebinding) checking; do it
  where you terminate requests (your reverse proxy or server) if the app can be reached from a browser's
  network. The `Origin` check above is the only request-origin check the door makes.
- **A dropped connection does not cancel the call.** As on REST, a client that disconnects or times out does
  not stop the action: it runs to the end and commits. Treat a timeout as an unknown outcome, not a failure.
  Retrying a call that mutates can repeat its effect (a second order, a second charge), so check the result
  first, or leave retry-unsafe actions off the door.
- Use TLS: the credentials travel in the headers.

### Signing in an agent

With `auth` on, a person can give an AI client a **personal MCP token**. The client then acts as that
person, with exactly their rights, in the organization the token was created in (with `organizations`
off, in no organization), and only through `/mcp`. A token is not a new kind of caller: the
caller is an ordinary user, so every policy, scope and audit rule that applies to the person applies to the
agent. The token has no read-only mode, no per-tool permissions and no organization ceiling; it is the
person's full rights, so [AI safety](ai-safety.md) applies to it as it does to any credential.

**Create a token.** The person signs in as usual and calls `POST /api/auth/mcp-tokens` with their access
token (and, with `organizations`, the organization header, since the token is bound to that organization):

```sh
curl -s localhost:8000/api/auth/mcp-tokens -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H "Content-Type: application/json" -d '{"name": "Claude on my laptop", "expires_in_days": 90}'
```

```json
{"id": 3, "name": "Claude on my laptop", "prefix": "aB3dE5fG", "expires_at": "2027-03-04T09:15:00Z", "organization_id": 1, "token": "bast_mcp_aB3dE5fG_<32 letters and digits>"}
```

Illustrative values. `name` is required (the audit log shows it) and is unique among your own tokens in the
organization (among all your own tokens with `organizations` off): a duplicate is refused with
`validation_error` on `name`, and a name can be reused after its token is revoked. **Every token expires.**
`expires_in_days` is optional: a value from 1 to 3650 sets the lifetime in days, and when it is left out or
`null` the token lasts `MCP_TOKEN_DEFAULT_TTL_DAYS` days (90 unless you change it; the setting must be between
1 and 3650). There is no way to create a token that never expires, and a value outside 1 to 3650 is refused with
`validation_error`. **The `token` is in this response only.** Bast stores a hash and
the first eight characters (`prefix`), so a lost token cannot be shown again: revoke it and create another.
Only a signed-in user can create tokens; an API key cannot. The same action is a GraphQL mutation.

**Give it to the client** as the credential it sends on every request:

```text
Authorization: Bearer bast_mcp_aB3dE5fG_...
```

The token is a secret like a password. A client stores it in its own configuration, in plain text on that
machine; do not paste it into chats or commit it.

**List and revoke.** `POST /api/auth/mcp-tokens/list` (an empty JSON object as the body) returns your own
tokens in the current organization: `id`, `name`, `prefix`, `created_at`, `expires_at`, never the token itself.
`POST /api/auth/mcp-tokens/revoke` with `{"id": 3}` deletes one of them; an id that is not yours (or not in this
organization) is `not_found`. Everyone manages only their own tokens; there is no listing of other people's.
Revoke a token when its client is no longer used, and set a shorter `expires_in_days` for a token you
expect to outgrow. Tokens created before every token had to expire may have no expiry: the list shows them
with `expires_at: null` and they keep working. Revoke and re-create them to give them one.

**What a token can and cannot do.**

- It works on `/mcp` only. Sent to REST or GraphQL it is refused as an invalid credential.
- It is bound to the organization it was created in. If the organization header is sent as well, it must name
  that organization, or the call is refused (`forbidden`, "This token belongs to another organization").
- The caller is the token's user (actor type `"user"`) with their role in that organization, read on every
  call: a role change applies on the next call.
- Send it alone: with an `X-API-Key` header as well, the call is refused with `validation_error`.

**What cuts a token off.** On the next call after any of: the token is revoked, it expires, the user is
deactivated, or the user leaves the organization. Leaving means the `Membership` row is deleted: the rule
below relies on that. Bast has no built-in remove-member action, so an app that "removes" a member by changing
their role or by soft-deleting the row leaves that person's tokens working. Leaving cuts a token off for good: a token counts only for a
membership no newer than the token, so when the user rejoins, their old tokens stay refused and they must
create new ones. The caller then gets `unauthenticated` ("Invalid MCP token";
nothing says whether the token was unknown, expired or its user inactive) or, for a former member, `forbidden`.
**Signing out everywhere does not cut a token off**, by design: a password reset or refresh-token reuse
invalidates the person's access and refresh tokens, but a personal token is a named, long-lived credential
revoked one by one. After a suspected compromise, revoke the person's tokens as well as resetting the password.

**Remaining risk.** Creating a token needs only a valid access token, not the password. Someone holding a stolen
short-lived access token can therefore create a personal MCP token without knowing the password. That token stays
valid until its expiry (90 days by default), survives a password reset, and nobody is notified. The person
creating the token picks its lifetime, up to 3650 days, so someone holding a stolen access token can choose the
maximum. To cut it off,
revoke the token. This is a deliberate decision: there is no password re-check when a token is created, and a
password reset does not revoke personal tokens.

**Which clients this suits.** A personal token connects any MCP client that lets you set the `Authorization`
header yourself, such as desktop and command-line clients and hosted MCP connectors that accept a custom
header. A client that can only sign in with OAuth, such as one shared across a team or a workspace, cannot
use a personal token. OAuth sign-in is the next unit and is not built yet. For
a machine or partner agent that is not a person, use an [API key](#auth) with a narrow role, as before.

**Using an outside identity provider.** The personal-token check is the MCP door's caller step, and an app can
replace it: `Bast(..., mcp_caller_steps=[...])` gives the door your own steps, and personal tokens are then
not accepted (Bast's own check is gone with them). With `organizations` on, Bast
always runs an organization guard after your steps, so a custom step cannot put a user in an organization
they do not belong to:

- A user acting in an organization must be an active member of it, and gets that membership's role. A
  deactivated user is refused.
- A user identity that is not a local user (an identity provider's subject such as `auth0|abc`) is refused
  inside an organization. An actor id of 1 to 18 digits and nothing else is always treated as a local user's id, so give
  an outside identity an id with a letter or a prefix in it; outside any organization it runs as your step returned it, with the roles your step
  gave it.
- An API key your step puts in an organization is trusted, as on REST.

Without `organizations` there is no guard: the caller your steps return is used exactly as returned, so your
step must check the account itself (that the user exists and is active).

`mcp_caller_steps` needs the `mcp` feature, or startup stops with a `ConfigurationError`.

**Writing your own caller step.** A step refuses a call by raising `Unauthenticated`, `PolicyDenied` or
`InvalidInput` from `bast.hooks`. Two details matter for the audit log:

- `CallerDenied` is a `PolicyDenied` for a caller whose credentials were valid. It takes the `actor` and an
  optional keyword `credential`, the name of the credential the caller presented.
- `CredentialRefused` is an `Unauthenticated` for a named credential that was found and whose secret matched
  but may not be used (expired, or its user inactive). It takes the credential's name. The client sees the
  same message as for an unknown credential.

Neither the actor nor the credential name reaches the client. A refusal with no credential name records none.

### Errors

A client error comes back as a **tool error** (`isError: true`) whose text is the REST error body, with
REST's code and safe details: `validation_error` for a bad argument, `not_found` (also for an unknown tool
name or another organization's record), `forbidden`, `unauthenticated`, and the rest. `busy` is returned
as it is, with `{"retry_after": N}` in `details` (the seconds REST sends as `Retry-After`), so a client may retry. Any other server-side error is `internal_error` with the message
"Internal server error": its real message is logged on the `bast.mcp` logger and never sent. A request that
is not valid MCP at all is the SDK's protocol error, not a tool error. Two of those the door answers itself,
with fixed bodies that never echo what the client sent:

- A body that is a JSON-RPC envelope but malformed (not an object, a batch, a `method` that is not a string,
  an `id` that is not a string or integer, a `jsonrpc` other than `"2.0"`, `params` that are not an object)
  gets `400` with `{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid Request"}}`.
- A body that is not parsable JSON (including JSON nested deeper than 1024 levels) gets `400` with
  `{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"Parse error"}}`.

A body over 4 MiB gets `413`.

### Audit

An audited tool call is an audit entry like any other, with `via = "tool"`, so an agent's changes are told
apart from a person's REST calls. A refused caller (bad credentials) is audited too. The actor is the
caller's own: the user or API key, never a separate "agent" actor (for an expired token or an inactive user
the actor is anonymous). For a call made with a personal MCP token,
the entry's `credential` column holds the token's name ("Claude on my laptop"), so you can tell which
client acted, including for public actions when `audit` is on; for any other call `credential` is empty. A refused call records the token's name once the token's secret
matched: an expired token, an inactive user, the wrong organization header, or a user who is not a member.
A refusal where no token matched (an unknown token, a wrong secret) records no credential.
Revoking a token deletes it, but its name stays in the entries it already wrote, and so is subject to your
audit retention. Name tokens after the client, and avoid personal data in a name where you can, since the audit
log shows only the name.

### Not built yet

A mutating tool runs straight away: there is **no approval step** and no pending requests, and no
read-only or per-tool permission on a credential. MCP resources and prompts are not served, only tools.
OAuth sign-in for MCP clients is the next unit; until then a client needs a personal MCP token, an access
token or an API key. See [AI safety](ai-safety.md) for what to
mark and what to keep off the door.

## The `panther` command

| Command | Does | Needs |
|---|---|---|
| `panther new NAME` | create a project (no features on, a fresh `APP_KEY` in `.env`) | |
| `panther generate:key [--force]` | write a new `APP_KEY` into `.env` | |
| `panther create:model NAME` | write `models/<name>.py` | |
| `panther create:action NAME` | write `actions/<name>.py` and its policy stub | |
| `panther create:policy NAME` | write `policies/<name>.py` | |
| `panther create:mailer NAME` | write `mailers/<name>.py` (a mail transport) and its test | |
| `panther migration:create -m MSG` | write a migration for the model changes | `database` |
| `panther migration:run [--to REV]` | apply migrations | `database` |
| `panther migration:rollback` | undo the latest migration | `database` |
| `panther migration:reset [--yes]` | undo every migration | `database` |
| `panther run [--host H] [--port P] [--reload]` | serve with Granian | |
| `panther users:grant EMAIL ROLE [--organization SLUG]` | give a user a role | `auth` |
| `panther worker [--queue NAME ...] [--concurrency N]` | run queued jobs until stopped | `jobs`, `QUEUE_DRIVER=redis` |
| `panther scheduler` | queue the recurring jobs of `config/schedule.py` until stopped | `jobs`, `QUEUE_DRIVER=redis` |
| `panther jobs:failed [--limit N]` | list parked jobs | `jobs`, `QUEUE_DRIVER=redis` |
| `panther jobs:retry JOB_ID` | queue a parked job again | `jobs`, `QUEUE_DRIVER=redis` |
| `panther organizations:backfill --name NAME [--slug SLUG]` | migration for turning organizations on with data | `organizations` |

The app comes from `--app module:attr` or the `APP_MODULE` environment variable, default
`app:app` (`attr` may be a `Bast` instance or a factory that returns one). A command whose
feature is off exits with code 2 and says which feature to add to `config/app.py`. `bast` is a
deprecated alias of `panther`.

## Not here yet

Only the eight features above exist. Notifications and reports are planned but not built.
