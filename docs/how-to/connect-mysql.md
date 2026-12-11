# Connect MySQL or MariaDB

MySQL and MariaDB share one driver (`asyncmy`) and one set of rules in Bast. This page points an app at
either, creates its tables and lists what to know before you rely on it. MySQL 8.4 and MariaDB 11.4 are
tested on every change; the oldest supported are MySQL 8.0.24 and MariaDB 10.6. A weekly workflow runs the suite on the oldest ones.

## Before you start

- An app with the `database` feature on.
- A MySQL or MariaDB server, an empty database, and a user that can create tables in it.

## Steps

1. **Install the driver** with the Bast version you use:

    ```sh
    pip install "Bast[mysql]==2.0.0a1"
    ```

    In a checkout of Bast: `pip install -e ".[mysql]"`.

    The `mysql` extra installs `asyncmy` and `cryptography`. MySQL 8's default login
    (`caching_sha2_password`) needs `cryptography`.

2. **Set `DATABASE_URL`** in `.env`. The scheme names the database you run:

    ```sh
    # MySQL
    DATABASE_URL=mysql+asyncmy://notes:change-me@localhost:3306/notes?charset=utf8mb4

    # MariaDB
    DATABASE_URL=mariadb+asyncmy://notes:change-me@localhost:3306/notes?charset=utf8mb4
    ```

    Use `mariadb+asyncmy://` for MariaDB. `charset=utf8mb4` is the only charset Bast accepts. Leave it
    out and Bast adds it; name another (`utf8`, `latin1`) and Bast stops at start-up:

    ```text
    DATABASE_URL names a charset other than utf8mb4; Bast needs utf8mb4 on MySQL and MariaDB: use charset=utf8mb4, or leave it out
    ```

    `mysql+aiomysql://` also works, but the test suite runs on asyncmy only, so treat it as best-effort.

3. **Create the tables:**

    ```sh
    panther migration:create -m "start"
    panther migration:run
    ```

    On MySQL and MariaDB the migration prints a warning first:

    ```text
    WARNING: mysql commits each DDL statement: if this migration fails part-way, the tables are left half-migrated and Alembic cannot roll them back. Back up the database first.
    ```

    (`mariadb` in place of `mysql` on MariaDB.) It is accurate: unlike PostgreSQL and SQL Server, these
    databases commit after each DDL statement, so a failed migration cannot be rolled back. Take a backup
    before a migration that touches data you cannot recreate.

4. **Bound lock waits.** Set `DATABASE_LOCK_TIMEOUT` (seconds) in production. Bast sets
   `innodb_lock_wait_timeout` on every new connection, in whole seconds, rounded up to at least 1. Unset,
   MySQL's own limit applies (50 seconds by default), and Bast does not warn about it as it does on
   PostgreSQL and SQL Server. A request that hits the limit is answered as `busy` (`503` over REST), as
   described in [Connect PostgreSQL](connect-postgres.md#steps).

5. **Start the app:** `panther run`.

## Verify

```sh
mysql -h 127.0.0.1 -u notes -p notes -e "SHOW TABLES"
curl -s localhost:8000/health
```

The tables you declared are there, plus `alembic_version`, and `/health` answers `{"status":"ok"}`.
Then make a real call: `GET /api/<plural>` for an exposed model.

## What Bast does for you

Bast sets things so that text behaves the same as on PostgreSQL where it can:

- Text columns are `utf8mb4` with the `utf8mb4_bin` collation, so comparisons are case-sensitive, as on
  PostgreSQL. The `contains` filter is case-insensitive on every database.
- Timestamps are stored as naive UTC in `DATETIME(6)` columns.
- A unique or indexed `str` needs `max_length`. MySQL's index key limit (3072 bytes, four bytes a
  character) caps it at 768 characters. Bast checks that on every database so a project can move here
  later. See [what differs between databases](connect-postgres.md#what-differs-between-databases).

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `'database' needs: pip install 'Bast[mysql]' ...` | The driver is not installed |
| `Could not reach the database: ... (details withheld: ...)` | Bast names the error class and hides the text, because it can hold the URL. Try the same credentials with the `mysql` client |
| `names a charset other than utf8mb4` | Remove the `charset=` option or set it to `utf8mb4` |
| A migration stops half-way | DDL is not transactional here. Restore the backup, or finish the remaining steps by hand, then run `panther migration:run` again |
| A value with a trailing space matches one without | MySQL and MariaDB ignore trailing spaces when comparing. PostgreSQL does not |

## Related

- [Connect PostgreSQL](connect-postgres.md), for the settings table that applies to every database
- [Connect SQL Server](connect-sql-server.md)
- [The database feature](../features/database.md)
- [Known limitations](../limitations.md)
