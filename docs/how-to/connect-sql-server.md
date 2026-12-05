# Connect SQL Server

Bast reaches SQL Server through `aioodbc` and Microsoft's ODBC driver. This page installs the driver,
sets the URL, turns on the isolation level Bast requires and starts the app. SQL Server 2022 is tested on
every change; 2017 is the oldest supported.

## Before you start

- An app with the `database` feature on.
- A SQL Server database and a login that can create tables in it.
- Microsoft's ODBC Driver 18 for SQL Server (`msodbcsql18`) installed on every machine that runs the
  app, the worker or the scheduler. Install it from Microsoft's instructions for your operating system.
- Rights to alter the database, once, to set `READ_COMMITTED_SNAPSHOT` (step 3).

## Steps

1. **Install the Python driver:**

    ```sh
    pip install -e ".[mssql]"
    ```

    The `mssql` extra installs `aioodbc`. It does not install the ODBC driver, which is a system
    package. `Bast[all]` leaves `mssql` out for the same reason.

2. **Set `DATABASE_URL`:**

    ```sh
    DATABASE_URL=mssql+aioodbc://notes:Change-me-1@localhost:1433/notes?driver=ODBC+Driver+18+for+SQL+Server
    ```

    - Percent-encode the password (`urllib.parse.quote_plus`). A raw `&`, `;` or `#` in it is refused at
      start-up, because the URL and the ODBC driver would read it differently.
    - ODBC Driver 18 encrypts the connection and verifies the server's certificate by default. A server
      with a certificate the machine trusts needs nothing more. A **local development container**, whose
      certificate is self-signed, needs `&TrustServerCertificate=yes` on the URL. That turns the check
      off, so never use it in production. Without it the connection fails, and Bast adds this hint:

        ```text
        SQL Server's TLS certificate could not be verified (ODBC Driver 18 encrypts and verifies it by default). Give the server a certificate the machine trusts. For a local development container only, add TrustServerCertificate=yes to DATABASE_URL: it turns the verification off, so never in production
        ```

3. **Turn on `READ_COMMITTED_SNAPSHOT`.** Bast requires it. Without it a read waits for another
   transaction's uncommitted write, and a request can end up waiting on itself. Run once, naming your
   database:

    ```sql
    -- run once, as a login that can alter the database
    ALTER DATABASE [notes] SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE;
    ```

    `WITH ROLLBACK IMMEDIATE` needs exclusive access: it rolls back transactions that are open on that
    database, so do it before the app is in use. Bast checks the setting when a process first connects,
    and refuses to go on when it is off:

    ```text
    SQL Server database notes has READ_COMMITTED_SNAPSHOT off; Bast requires it on (...)
        ALTER DATABASE [notes] SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE
    ```

    The check runs for `panther run`, `panther worker` and `panther scheduler`, not for the
    `migration:*` commands, so migrations succeed on a database the app will later refuse. In tests the check is made when
    the engine first connects, so a run on SQL Server (see
    [the test database](../testing/index.md#the-test-database)) meets it too.

4. **Create the tables:**

    ```sh
    panther migration:create -m "start"
    panther migration:run
    ```

    SQL Server's DDL is transactional, so a failed migration rolls back whole, and there is no warning.

5. **Start the app:** `panther run`.

## Verify

```sh
curl -s localhost:8000/health
```

`{"status":"ok"}` shows the app started. To confirm the setting itself:

```sql
SELECT name, is_read_committed_snapshot_on FROM sys.databases WHERE name = 'notes';
```

`is_read_committed_snapshot_on` is `1`.

## Notes

- Text columns are `NVARCHAR`, so text outside Latin-1 survives. Timestamps are `DATETIME2(6)` in UTC.
- Like MySQL, SQL Server ignores trailing spaces when comparing strings. See
  [what differs between databases](connect-postgres.md#what-differs-between-databases).
- ODBC calls block, so Bast runs them on a thread pool of `DATABASE_POOL_SIZE` plus
  `DATABASE_MAX_OVERFLOW` plus 4 threads. Raising the pool settings raises the thread count.
- `DATABASE_LOCK_TIMEOUT` is applied as `SET LOCK_TIMEOUT` on every connection, and Bast warns while it
  is unset, as on PostgreSQL.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `Can't open lib 'ODBC Driver 18 for SQL Server'` | The system driver is not installed, or the `driver=` value does not match its name. Install `msodbcsql18` |
| `SQL Server's TLS certificate could not be verified ...` | See step 2: trust the certificate, or add `TrustServerCertificate=yes` in development only |
| `the SQL Server password has an unencoded '&', ';' or '#'` | Percent-encode the password |
| `SQL Server database ... has READ_COMMITTED_SNAPSHOT off` | Run the `ALTER DATABASE` statement in step 3 |
| `Could not reach the database: ... (details withheld: ...)` | Wrong host, port, login or database. Try the same login with `sqlcmd` |

## Related

- [Connect PostgreSQL](connect-postgres.md), for the settings table that applies to every database
- [Connect MySQL or MariaDB](connect-mysql.md)
- [The database feature](../features/database.md)
- [Deploy with Docker](docker.md)
