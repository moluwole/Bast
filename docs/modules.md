# Features (opt-in modules)

Bast is a small kernel plus feature modules. The kernel is always there: settings, actions,
policies, the pipeline, the REST and GraphQL doors, validation, errors, in-process events and the
`panther` command. Everything else is **off until you list it** in your project's `config/app.py`:

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "mail"]
```

A project with no `config/app.py` (or an empty list) is a kernel-only app: plain actions that take
and return typed values, no database, no accounts. A feature that is off is not imported, adds no
middleware or routes, runs no queries and creates no tables.

`Bast(...)` checks the list when the app is built, before anything is imported, and refuses to
start with a message naming the fix. It never waits for the first request:

| Mistake | What Bast says (abridged) |
|---|---|
| A misspelled feature | `Unknown feature 'databse': the features are database, auth, organizations, audit, jobs, mail` |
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
| `database` | `DATABASE_URL` | `Bast[database]`, plus a driver: `Bast[postgres]` or `Bast[sqlite]` | `DATABASE_URL` |
| `auth` | `database` | `Bast[auth]` | `APP_KEY` (at least 32 bytes), `ACCESS_TOKEN_TTL`, `REFRESH_TOKEN_TTL` |
| `organizations` | `auth` | none beyond `auth` | `ORGANIZATION_HEADER` |
| `audit` | `database` | none beyond `database` | none |
| `jobs` | nothing (`database` for jobs with record parameters) | `Bast[jobs]` with `QUEUE_DRIVER=redis` (the default); none with `memory` | `QUEUE_DRIVER`, `REDIS_URL`, `JOB_STATUS_RETENTION`, `JOB_VISIBILITY_MARGIN` |
| `mail` | nothing | none | `MAIL_MAILER`, `MAIL_HOST`, `MAIL_PORT`, `MAIL_USERNAME`, `MAIL_PASSWORD`, `MAIL_FROM_ADDRESS` |

The kernel's own settings (`APP_NAME`, `DEBUG`, `DEFAULT_PAGE_SIZE`, `MAX_PAGE_SIZE`,
`GRAPHQL_MAX_DEPTH`, `GRAPHQL_MAX_ROOT_FIELDS`, `GRAPHQL_MAX_RELATION_LOADS`, `GRAPHQL_IDE`) apply
whatever is on; `.env.example` lists them with their defaults.

## `database`

**Gives you:** models (`bast.Model`), the query API, a session and one transaction per action,
record parameters on actions (an action that takes an `Order` is handed the loaded, policy-checked
record), and `panther migration:*`.

**Needs:** `DATABASE_URL`, `pip install "Bast[database]"` and the driver for your URL:

- `postgresql+asyncpg://user:password@host/dbname` with `pip install "Bast[postgres]"`
- `sqlite+aiosqlite:///app.db` with `pip install "Bast[sqlite]"` (development and tests: one writer)

Migrations: `panther migration:create -m "message"` writes a migration for the difference between
your models and the database, `panther migration:run` applies it, `migration:rollback` undoes the
latest and `migration:reset` undoes all of them (it asks first).

## `auth`

**Gives you:** users, register, login with rotating refresh tokens, API keys, and an actor on every
request, so policies can ask who is calling and which roles they hold.

**Needs:** `database`, `APP_KEY` (at least 32 bytes; it signs access tokens; `panther generate:key`
writes one), `pip install "Bast[auth]"`. `ACCESS_TOKEN_TTL` (default 900 seconds) and
`REFRESH_TOKEN_TTL` (default 2592000) are the token lifetimes.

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

## `audit`

**Gives you:** one audit entry for every mutating action (create, update, any custom action),
whether it succeeded, was denied or failed, with the door (`rest` or `graphql`), the actor and the
record, in the `bast_audit_entries` table. Reads are not audited.

**Needs:** `database`. No settings.

## `mail`

**Gives you:** outgoing mail (invitations, password resets, and `bast.mail` for your own
messages), sent after the action that queued it commits.

**Needs:** nothing to start: `MAIL_MAILER` defaults to `console`, which prints messages to the
process output. With `MAIL_MAILER=smtp` it needs `MAIL_HOST` and `MAIL_FROM_ADDRESS`; `MAIL_PORT`
(default 587), `MAIL_USERNAME` and `MAIL_PASSWORD` are optional.

Mail is sent in the request, after the commit: a slow SMTP server shows up as request latency, and
a failed send is logged, not raised.

## The `panther` command

| Command | Does | Needs |
|---|---|---|
| `panther new NAME` | create a project (no features on, a fresh `APP_KEY` in `.env`) | |
| `panther generate:key [--force]` | write a new `APP_KEY` into `.env` | |
| `panther create:model NAME` | write `models/<name>.py` | |
| `panther create:action NAME` | write `actions/<name>.py` and its policy stub | |
| `panther create:policy NAME` | write `policies/<name>.py` | |
| `panther migration:create -m MSG` | write a migration for the model changes | `database` |
| `panther migration:run [--to REV]` | apply migrations | `database` |
| `panther migration:rollback` | undo the latest migration | `database` |
| `panther migration:reset [--yes]` | undo every migration | `database` |
| `panther run [--host H] [--port P] [--reload]` | serve with Granian | |
| `panther users:grant EMAIL ROLE [--organization SLUG]` | give a user a role | `auth` |
| `panther organizations:backfill --name NAME [--slug SLUG]` | migration for turning organizations on with data | `organizations` |

The app comes from `--app module:attr` or the `APP_MODULE` environment variable, default
`app:app` (`attr` may be a `Bast` instance or a factory that returns one). A command whose
feature is off exits with code 2 and says which feature to add to `config/app.py`. `bast` is a
deprecated alias of `panther`.

## Not here yet

Only the five features above exist. Background jobs, a scheduler, mail transports other than
console and SMTP, file storage, notifications and reports are planned but not built.
