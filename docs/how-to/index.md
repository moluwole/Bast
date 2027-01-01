# How-to guides

Each guide does one task from start to finish: what you need first, the steps, how to check it worked,
and what to do when it does not. They assume you have an app running. If you do not, start with the
[Quickstart](../quickstart.md) or the [tutorial](../tutorial/index.md). To learn why something works the
way it does, read the [feature pages](../features/index.md) and the
[architecture](../architecture/index.md) instead. Testing has its own section:
[Testing a Bast app](../testing/index.md).

Bast 2 is a pre-release (2.0.0a1), so every `pip install` from PyPI here names the version, as in
[Installation](../get-started/installation.md). In a checkout of Bast, use `pip install -e ".[EXTRAS]"`.

## Databases

- [Connect PostgreSQL](connect-postgres.md): the URL, the pool and lock settings, and where databases differ.
- [Connect MySQL or MariaDB](connect-mysql.md): the `utf8mb4` rule, and migrations that cannot roll back.
- [Connect SQL Server](connect-sql-server.md): ODBC Driver 18 and the required `READ_COMMITTED_SNAPSHOT`.

Oracle, CockroachDB and other SQLAlchemy databases are best-effort and have no guide: nothing tests them.
See [the database feature](../features/database.md).

## Access control

- [Protect an action](protect-an-action.md): a policy by role or ownership, a scope, and 401 versus 403 versus 404.
- [Manage API keys and roles](api-keys-and-roles.md): the first owner, creating, using, listing, revoking and rotating a key.
- [One action, REST and GraphQL](rest-and-graphql.md): how one action becomes a route and a field.
- [Call Bast from a browser (CORS)](cors.md): let a front end on another origin read responses.
- [Refuse cross-site requests (CSRF)](csrf.md): the guard on by default, trusting another origin, and turning it off.

## Organizations

- [Add organizations to an existing app](add-organizations.md): the backfill migration for data you already have.

## Data

- [Soft delete and stamps](soft-delete-and-stamps.md): mark rows deleted, read and restore them, what happens to unique fields, record who created or changed a row, and soft-delete users, organizations and memberships.
- [Keep rows that never change](append-only.md): an append-only model for ledgers and other records, and how to correct its rows in a migration.

## Mail and jobs

- [Send an email](send-email.md): `send`, a mailer, and what happens when delivery fails.
- [Write a mail transport](mail-transport.md): add a provider Bast does not support, and test it.
- [Run a background job](background-job.md): a job, a worker, its status, and retrying a failure.
- [Schedule a recurring job](recurring-job.md): `config/schedule.py` and the scheduler.

## Files

- [Upload and download files](files.md): signed links on the local disk.
- [Use S3, Spaces or MinIO](s3.md): the same links on an S3-compatible service, and testing with SeaweedFS.

## Money and input

- [Store and check money](money.md): amounts as whole minor units, the ISO 4217 table, the currencies an app supports, and checking a currency code in an action.

## Operations

- [Write scripts and seeds](scripts-and-seeds.md): use your models outside a request, safely.
- [Deploy with Docker](docker.md): `panther docker` writes a hardened Dockerfile and a development Compose stack for the features you use, and the page covers building and running the image.

## Not here yet

Rate limiting has a [feature page](../features/rate-limiting.md) rather than a guide. Missing a guide you need? Open an issue
on the [repository](https://github.com/moluwole/Bast/issues).
