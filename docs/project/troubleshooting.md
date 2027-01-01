# Troubleshooting

Problems that cut across features, with the exact messages Bast gives. For the messages the
`panther` command prints, see [Troubleshooting the CLI](../cli/troubleshooting.md). Messages here
were produced by running a small app unless a section says otherwise.

## The app will not start

Bast checks its configuration when the app is built, before it serves a request, and stops with a
`ConfigurationError` that names the fix. Under `panther`, the error arrives as
`Error: Importing app module 'app' failed: ConfigurationError: ...`. Under another ASGI server,
it is the exception itself.

| Message | Cause and fix |
|---|---|
| `Note needs the 'database' feature: add it to features in config/app.py` | A model exists and `database` is off. Add `"database"` to `features`. |
| `DATABASE_URL is not set: the 'database' feature needs it (set it in the environment or .env)` | Set `DATABASE_URL`. |
| `DATABASE_URL could not be read as a database URL (dialect+driver://...)` | The URL is malformed. See [Connect PostgreSQL](../how-to/connect-postgres.md) for the shape. |
| `'auth' needs 'database': add it to features in config/app.py` | A feature needs another. Add the one named. |
| `APP_KEY must be at least 32 bytes long` | Run `panther generate:key`, or set a longer `APP_KEY`. A shorter key is not accepted. |
| `'jobs' needs REDIS_URL (or QUEUE_DRIVER=memory): set it in the environment or .env` | Set `REDIS_URL`, or use `QUEUE_DRIVER=memory` for tests and scripts. |
| `invalid settings for database_lock_timeout (values withheld)` | A setting has an invalid value. The message names the setting and never the value. |
| `Unknown feature 'databse': the features are observability, database, auth, organizations, audit, jobs, mail, storage, notifications, mcp, oauth, realtime, views, rate_limits, cache, reports, ai, search` | A misspelled feature name. (From the source; not run.) |
| `'auth' needs: pip install 'Bast[auth]'` | The feature's packages are not installed. Install the extra it names. (From the source; not run.) |

Things to check when none of those match:

- **Wrong folder.** Bast reads `config/app.py` from the working directory. Start the app from the project
  directory. If it cannot find the file it logs
  `No config/app.py found (searched <dir> and sys.path): every feature is off` and starts with every
  feature off. Models then fail with the first message in the table.
- **A copied `.env`.** `DATABASE_URL` set while `database` is not in `features` is only a warning:
  `DATABASE_URL is set but the 'database' feature is off: nothing will use it`.
- **A database that is down does not stop the app.** `panther run` starts with an unreachable
  database. The failure appears per request, as a 500 and a log line from `bast.rest`. Check the logs
  rather than `/health`, which does not test the database (or, with the `observability` feature on,
  `/ready`, which does). See
  [Observability](../deployment/observability.md).
- **SQL Server.** The server settings are checked at start; a database without
  `READ_COMMITTED_SNAPSHOT ON` is refused. See [Connect SQL Server](../how-to/connect-sql-server.md).

## A stale server still answers

You changed the code and restarted, but the API behaves as before, or a new route is a 404. Bast does
not check that the port is free: a second `panther run` on a port that is already in use starts
without an error and prints its normal start-up lines (checked with two servers on one port: `lsof`
showed both listening on it). Requests then go to either server.

- Stop every old server (++ctrl+c++ in its terminal, or find it with `lsof -nP -iTCP:8000 -sTCP:LISTEN`)
  and start one.
- To run a second app beside the first, give it its own port: `panther run --port 8100`. With the
  `storage` feature, set `APP_URL` to match (`APP_URL=http://127.0.0.1:8100`), because file links are
  built from it.

## 401, 403 or 404

The three mean different things in Bast. Read the `code` in the response body, not only the status.
Every REST error has this shape:

```json
{"error": {"code": "forbidden", "message": "You are not allowed to do this", "details": null}}
```

| Status | `code` | Meaning |
|---|---|---|
| 401 | `unauthenticated` | The credentials were present and bad: a wrong or malformed token. |
| 401 | `session_expired` | The token was valid and has expired: sign in again. |
| 403 | `forbidden` | A policy said no. The caller may be signed in or not. |
| 404 | `not_found` | No such route, or no such record (or, with organizations, none the caller can see). |
| 422 | `validation_error` | The input is invalid; `details` lists the fields. |
| 429 | `rate_limited` | The caller is over a [rate limit](../features/rate-limiting.md); `Retry-After` says how many seconds to wait. |
| 503 | `busy` | A lock wait or a database statement timed out, or the rate-limit store is unreachable and a limit fails closed; the response has a `Retry-After` header. |
| 500 | `internal_error` | A server error; the message is always `Internal server error`. The cause is in the log. |

### I sent no token and got 403, not 401

This is how Bast works. A request with **no** credentials is an anonymous caller. A policy that
refuses anonymous callers answers 403 `forbidden`, the same as for a signed-in user who lacks a role.
401 is for credentials that were sent and failed. Seen when no token was sent to a route whose policy
needs a signed-in user:

```text
$ curl -s -w ' [%{http_code}]\n' localhost:8124/api/notes
{"error":{"code":"forbidden","message":"You are not allowed to do this","details":null}} [403]
```

If you need a client to know when to log in, send it to the login route when it gets 401 (an expired
token), and treat a 403 on a route that needs sign-in as "not signed in or not allowed".

### I sent a token and got 401

```text
{"error":{"code":"unauthenticated","message":"Invalid or expired access token","details":null}} [401]
```

The access token is wrong, or `APP_KEY` changed since it was issued. Log in again. A token that was valid and
has expired (it lives `ACCESS_TOKEN_TTL` seconds, 900 by default) is `401` `session_expired`, "Your session has
expired; sign in again": refresh it with the refresh token, or log in again. A header
that is not in the form `Authorization: Bearer <token>` gets this 401 message:

```text
Authorization must be `Bearer <access token>`
```

### I am signed in and got 403

Your policy refused. Read the policy the action names. A signed-in user who has no roles (registering
creates a user with **no roles**) fails every policy that asks for a role. Give the first owner a
role with `panther users:grant EMAIL owner`. See [Manage API keys and roles](../how-to/api-keys-and-roles.md).

With the `organizations` feature, two more messages explain a 403 for a caller whose credentials are valid:

```text
You are not a member of this organization
This API key belongs to another organization
```

A request that names an organization with no credentials gets a 401, `Authentication is required to act in an organization`, and an organization header that is not an integer is refused with `X-Organization must be an organization id` (the header name is your `ORGANIZATION_HEADER`). See
[Organizations](../features/organizations.md).

### I got 404 for a record that exists

```text
{"error":{"code":"not_found","message":"Note not found","details":null}} [404]
```

`Note not found` means the lookup found no record the caller may see: the id is wrong, the record was
deleted, or (with `organizations`) it belongs to another organization. A route that does not exist at
all answers `{"error":{"code":"not_found","message":"Not found",...}}`. Check the URL against your
model's `Meta.plural` and `Meta.expose`: an operation that is not listed has no route.

## GraphQL says `bad_request` for a field that exists

GraphQL field and input names are camelCase. A snake_case name is refused with code `bad_request`,
over a normal HTTP 200:

```text
{"data":null,"errors":[{"message":"Cannot query field 'due_date' on type 'Note'. Did you mean 'dueDate'?","locations":[{"line":1,"column":22}],"extensions":{"code":"bad_request"}}]}
```

The "Did you mean" part is there with `DEBUG` on; with it off the message stops after the type. Write `dueDate`.
The same goes for input fields in a mutation. REST keeps the Python names
(`due_date`). `bad_request` is also what you get for a query past the limits: depth 10, 20 root
fields (fixed) and 2000 relation fields resolved (`GRAPHQL_MAX_RELATION_LOADS`).

GraphQL answers HTTP 200 even when a field failed: look at the `errors` array and its
`extensions.code`. A policy refusal is there too:

```text
{"data":{"notes":null},"errors":[{"message":"You are not allowed to do this","locations":[{"line":1,"column":3}],"path":["notes"],"extensions":{"code":"forbidden"}}]}
```

`GET /graphql` is a 405 unless GraphiQL is on (`DEBUG=true`, or `GRAPHQL_IDE=true`); queries are `POST`.

## Migrations refuse to run or to be written

| Message | Fix |
|---|---|
| ``Target database is not up to date. Run `panther migration:run` first.`` | `migration:create` needs an up-to-date database. Apply what is waiting, then create. |
| ``No migrations directory here; run `panther migration:create` first.`` | Run from the project root, or create the first migration. |
| `Turning on organizations for existing tables needs a backfill: run 'panther organizations:backfill --name <organization name>'` | Follow [Add organizations to an existing app](../how-to/add-organizations.md). |
| `No changes detected` | Not an error. The models match the database, or a model is outside the packages Bast imports. |
| `Could not reach the database: OSError (details withheld: they may contain the database URL)` | The database is down or `DATABASE_URL` is wrong. |

A table in the database that no model declares is left alone unless you pass `--allow-drop-tables`.
On MySQL, MariaDB and Oracle a migration that fails part-way leaves tables half-migrated: back up first.
See [the CLI troubleshooting](../cli/troubleshooting.md#migrations).

## Jobs do not run

Work down this list:

1. **Is a worker running?** Queued jobs, and queued mail, run only while `panther worker` runs. It
   prints `Worker serving default, mail (concurrency 4)` on start.
2. **Is the queue the memory driver?** `QUEUE_DRIVER=memory` keeps jobs in the process that queued
   them, and runs nothing by itself. `panther worker` refuses it:
   `the memory driver keeps jobs in one process and runs nothing by itself; use QUEUE_DRIVER=redis for a worker`.
3. **Can it reach Redis?** `Could not reach Redis: ConnectionError (details withheld: they may contain the Redis URL)`.
   If Redis was down when an action queued a job after its commit, the job was lost and the failure is
   logged on `bast.jobs`.
4. **Does the worker serve the queue the job is on?** A worker serves `default` and `mail`. Any
   `--queue` option **replaces both**, so `panther worker --queue emails` no longer serves `mail`.
5. **Are the settings the same?** A worker with a different `APP_KEY` refuses every job as
   `EnvelopeRejected` and parks it.
6. **Is it parked?** A job that failed for good or was denied waits for a person:
   `panther jobs:failed`, then `panther jobs:retry JOB_ID`.
7. **Recurring jobs?** They are only queued while `panther scheduler` runs, and a worker still has to
   run them. `config/schedule.py has no entries: nothing to schedule` means the file is missing or empty.

See [Jobs](../features/jobs.md) and [Observability](../deployment/observability.md#failed-jobs).

## Mail is not sent

- **The default mailer only logs.** `MAIL_MAILER` is `console` by default: it records each message
  and logs `Mail to <address>: <subject>` at `INFO` on `bast.mail`. Nothing leaves the machine.
  Set a real mailer; see [Send an email](../how-to/send-email.md).
- **Without `jobs`, mail is sent inside the request**, after the commit. A failed send is logged
  (`Could not send mail ... to N recipient(s)` on `bast.mail`) and not raised, so the request still
  succeeds.
- **With `jobs`, mail is queued** on the `mail` queue and needs a worker serving it (the default worker
  does), and an `APP_KEY` of at least 32 bytes, because queued mail is encrypted with a key from it.
- A password-reset mail that could not be queued is logged on `bast.auth`:
  `Could not queue the password reset mail: <class>`.

Configure logging to see these lines: [Observability](../deployment/observability.md#configure-logging).

## Storage fails closed without an organization

With `organizations` on, files belong to one organization. A request that names none cannot use a
disk, and the action fails with a 403 (`organization_required`):

```text
This action needs an organization: send the X-Organization header
```

A public action, or one with `needs_organization = False`, is not told to send one. It fails with a 403 (`forbidden`):

```text
This needs an organization: files belong to one, and this request names none
```

Send the organization header (`X-Organization` by default) with a member's token. In a script or an
event handler, outside a request:

```text
disk() outside any context cannot tell which organization's files to use: open a context (bast.context), or ask for disk(unscoped=True).for_organization(id)
```

Open a context for the organization, or use `disk(unscoped=True).for_organization(id)`. See
[Storage](../features/storage.md) and [Write scripts and seeds](../how-to/scripts-and-seeds.md).

Other storage start-up errors and warnings:

```text
The local storage disk 'local' signs its links with APP_KEY: set an APP_KEY of at least 32 bytes (run `panther generate:key`, or set it in the environment or .env)
APP_URL is still the default (http://127.0.0.1:8000): the links of local disk 'local' point there. Set APP_URL to where the app is reached
```

The first stops the app; the second is a warning. Links that point at `127.0.0.1` do not work for
anyone else, so set `APP_URL` to the public address.

## Still stuck

1. Run the failing step again with logging on (see
   [Configure logging](../deployment/observability.md#configure-logging)); server errors are logged with
   the real cause, and clients never see it.
2. Search the [CLI troubleshooting page](../cli/troubleshooting.md) for the message.
3. Read [Known limitations](../limitations.md): the behaviour may be documented there.
4. Open an issue at [github.com/moluwole/Bast](https://github.com/moluwole/Bast/issues), with the
   message, the Bast version, the database and what you ran. Leave out secrets. A security problem goes
   through the [private route](security.md).

## Related

- [FAQ](faq.md)
- [Troubleshooting the CLI](../cli/troubleshooting.md)
- [Observability](../deployment/observability.md)
