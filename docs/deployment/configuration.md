# Configuration and secrets

This page covers the settings you must get right before real users reach your app, and how to keep
the secrets among them safe. It is a guide for production. For every setting and its default, see the
[settings reference](../reference/settings.md).

## Where settings come from

Settings are plain environment variables. Bast also reads a `.env` file in the working directory.
When a setting is in both, the real environment variable wins.

| Where | Use it for |
|---|---|
| `.env` | Development. `panther new` creates one, already holding a fresh `APP_KEY`. |
| Real environment variables | Production: set in your process manager, container or platform. |

Three rules for production:

1. **Do not deploy a `.env` that holds secrets.** Put secrets in your platform's secret store and
   pass them to the process as environment variables. `panther new` adds `.env` to the project's
   `.gitignore`; keep it there, and never commit it.
2. **Give every process the same values.** The app, each worker and the scheduler all build the
   same app from the same settings. A worker with a different `APP_KEY` refuses every job the app
   queued.
3. **Expect a bad setting to stop the process at start-up.** A feature that is missing something
   it needs (a key, a URL) refuses to start, with a message that names the fix. That is the point:
   you find out when you deploy, not at the first request. See
   [troubleshooting](../cli/troubleshooting.md#features-and-settings).

A blank variable (empty, or only spaces) means the setting's default, so a platform that passes a declared but
unset variable as an empty string, as Coolify and docker-compose do, gets the default rather than a refusal. A
blank real variable still hides `.env`'s value, so a `.env` left in an image by mistake does not fill it. To mean
an empty list, write `[]`. And a setting Bast refuses never shows its value: the start-up error names the variable
and the rule it broke, so a password in `DATABASE_URL` or `REDIS_URL` does not reach your logs. See
[how settings are loaded](../reference/settings.md#how-settings-are-loaded).

`APP_MODULE` is the exception to the `.env` rule. The `panther` command reads it from the real
environment only, because it needs it before the app (and its settings) is loaded. Set it as an
environment variable or pass `--app`. See [The Panther CLI](../cli/index.md#how-panther-finds-your-app).

## The settings that matter in production

| Setting | In production |
|---|---|
| `APP_KEY` | At least 32 random bytes. Secret. Rotate it with [`APP_KEY_NEXT` and `APP_KEY_PREVIOUS`](#app_key_next-and-app_key_previous), not by replacing it in place. See [below](#app_key). |
| `DATABASE_URL` | A server database (PostgreSQL, MySQL, MariaDB or SQL Server). SQLite allows a single writer and is for development and tests. |
| `DATABASE_LOCK_TIMEOUT` | Set it on PostgreSQL and SQL Server, for example `5`: a statement that waits longer for a lock fails and the request gets a 503, instead of hanging. |
| `QUEUE_DRIVER`, `REDIS_URL` | With `jobs`: `redis`, with a password in the URL. `memory` is for tests and scripts. |
| `RATE_LIMIT_STORE`, `RATE_LIMIT_FAIL`, `TRUSTED_PROXIES` | With `rate_limits`: `redis` (the default; `memory` counts per process, so each worker has its own allowance), the same `REDIS_URL` as `jobs` (a single Redis or Valkey server, not Cluster, when rate limiting uses it; a Redis database of its own per app, since the limiter's key prefix is fixed), and the proxy addresses in `TRUSTED_PROXIES` so limits count clients, not the proxy. See [Rate limiting](../features/rate-limiting.md). |
| `CACHE_STORE`, `CACHE_PREFIX`, `CACHE_MAX_VALUE_BYTES`, `CACHE_TIMEOUT`, `CACHE_LOCK_TIMEOUT`, `CACHE_MEMORY_MAX_ENTRIES` | With `cache`: `redis` (the default; `memory` is one process, so each worker has its own entries and invalidations), and the same `REDIS_URL`. [Cache](../features/cache.md) |
| `STORAGE_ALLOW_HTTP_ENDPOINT` | Leave it unset. It allows a plain-http S3 endpoint to any host, for a development Compose stack, and the app refuses to start with it unless `DEBUG=true`. Production endpoints are `https`. See [Storage](../features/storage.md#a-server-in-a-compose-network). |
| `APP_URL` | With the `storage` feature on a local disk: the public address, such as `https://api.example.com`. Bast warns at start-up while it is still the default. With `oauth`: the public https origin, with no path. |
| `OAUTH_CONSENT_URL` | With the `oauth` feature: the page of your front end where a person approves an MCP client. |
| `CORS_ALLOWED_ORIGINS` | If a browser app on another origin calls the API: its exact origins. Empty means closed. Avoid `*` unless the API is public: `*` makes it public over the internet even when only a private network can reach it. See [Call Bast from a browser](../how-to/cors.md). |
| `CSRF_PROTECTION`, `CSRF_TRUSTED_ORIGINS` | Leave `CSRF_PROTECTION` on (the default). If a page on another origin (a sibling subdomain included) calls public actions without credentials, list its origin in `CSRF_TRUSTED_ORIGINS`. Set `APP_URL` to the address the app is served at: its origin is trusted. See [Refuse cross-site requests (CSRF)](../how-to/csrf.md). |
| `MAIL_MAILER`, `MAIL_FROM_ADDRESS` | With `mail`: a real mailer. The default, `console`, only logs messages. |
| `READY_TIMEOUT` | With `observability`: seconds `GET /ready` waits for each check, `2` by default. Raise it if a healthy database sometimes answers slower than that; see [`READY_TIMEOUT`](#ready_timeout). |
| `LOG_EXCEPTION_MESSAGES` | Leave it unset (`false`): Bast's log formatters then write an exception's class and frames, never its message, which can quote a row, an address or a token. See [Exception messages](observability.md#exception-messages). |
| `SENTRY_DSN`, `SENTRY_RELEASE` | To send errors to Sentry or a tool that takes its events: the project's DSN, and the version you deploy. For an OpenTelemetry backend, set `ERROR_REPORTERS=otel` instead. Leave `ERROR_REPORTS_INCLUDE` unset unless you have decided that the values it adds may go to that tool. See [Error reporting](error-reporting.md). |
| `DEBUG`, `GRAPHQL_IDE` | Leave `DEBUG` unset and `GRAPHQL_IDE` unset or `false`. See [`DEBUG`](#debug) and [`GRAPHQL_IDE`](#graphql_ide). |

Everything else (pool sizes, token lifetimes, page sizes, GraphQL limits, upload size) has a default
you can change when you have a reason. They are in the [settings reference](../reference/settings.md).

## `APP_KEY`

`APP_KEY` is the one secret every Bast app shares. It is used to:

- sign access tokens (the `auth` feature);
- sign queued jobs, and derive the key that encrypts queued mail (the `jobs` and `mail` features);
- sign the links of a local storage disk (the `storage` feature).

Each use gets its own key, derived from `APP_KEY`, so a key made for one is useless for another.

It must be at least 32 bytes. A shorter key is treated as no key, and a feature that needs one
stops at start-up with `APP_KEY must be at least 32 bytes long`.

### Generate one

For development, Panther writes one into `.env`:

```sh
panther generate:key
```

```text
Application key set in .env
```

For production, generate one where you can store it as a secret and put it in your secret store.
Any source of 32 or more random bytes works. This prints a 64-character URL-safe string:

```sh
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Never put a real key in code, in the image, in a log or in the docs of your own project.

### `APP_KEY_NEXT` and `APP_KEY_PREVIOUS`

Two optional settings let you change `APP_KEY` without breaking what the old key already signed. Only
`APP_KEY` ever signs or encrypts. The other two keys can only check a signature or open something
that was already sealed.

| Setting | What it holds | What it is for |
|---|---|---|
| `APP_KEY_NEXT` | One key: the one you are about to switch to. | Every process learns the new key before any process signs with it. |
| `APP_KEY_PREVIOUS` | One or more retired keys, separated by commas, most recent first. | Whatever the old key signed keeps working until you remove it. |

Both use the same format as `APP_KEY`, and the same four uses apply: access tokens, queued jobs,
queued mail and local storage links. Bast tries `APP_KEY` first, then `APP_KEY_NEXT`, then each
previous key in the order you list them.

- **Format.** Each key is at least 32 bytes. Write the previous keys on one line with commas between
  them. Spaces around a key and empty entries are ignored, so a key must not itself contain a comma.
  The keys `panther generate:key` and `panther key:rotate` write never do.
- **No repeats.** A key may appear once across `APP_KEY`, `APP_KEY_NEXT` and `APP_KEY_PREVIOUS`.
- **Needs `APP_KEY`.** Setting either one without an `APP_KEY` is an error.
- **Checked at start-up.** A bad value stops the process before it serves anything, like a bad
  `APP_KEY`. The message names the key by its place and never prints its value:

```text
APP_KEY_PREVIOUS entry 2 must be at least 32 bytes
APP_KEY_NEXT repeats APP_KEY: list each key once
APP_KEY_NEXT or APP_KEY_PREVIOUS is set but APP_KEY is not: they only verify what APP_KEY signs, so set APP_KEY (run `panther generate:key`)
```

Like `APP_KEY`, treat both as secrets, and give every process the same values.

### Rotating `APP_KEY`

Pick the flow that fits why you are rotating.

| | Planned rotation | Leaked key |
|---|---|---|
| Why | Routine hygiene, or a person who knew the key has left. | The key was exposed, or might have been. |
| Disruption | None, if you follow the steps. | Access tokens and storage links stop working. Waiting jobs park until you review them. |
| The old key | Kept in `APP_KEY_PREVIOUS` until you remove it. | Not kept, and neither are the keys in `APP_KEY_PREVIOUS`. Nothing accepts them. |
| Restart | Staggered is fine. | Stop everything, then restart together. |

Run `key:rotate` as the user that owns `.env`: it writes a new file, owned by whoever
runs it. Group and other read access is removed, so an app that reads `.env` through a shared group
needs that access restored.

#### A planned rotation

A planned rotation takes two restarts, one after each phase. That is what makes a staggered restart
safe: by the time any process signs with the new key, every process already knows it.

1. **Stage a new key.** This writes a fresh key to `APP_KEY_NEXT` in `.env`. `APP_KEY` does not
   change.

    ```sh
    panther key:rotate --stage
    ```

    ```text
    New key staged in .env as APP_KEY_NEXT.
    Next: restart every process (staggered is fine), then run `panther key:rotate`.
    ```

2. **Restart every process:** the app, each worker and the scheduler. One at a time is fine. Nothing
   signs with the new key yet, so a process that has not restarted keeps working.
3. **Promote it.** The staged key becomes `APP_KEY`, the old `APP_KEY` goes to the front of
   `APP_KEY_PREVIOUS`, and `APP_KEY_NEXT` is cleared.

    ```sh
    panther key:rotate
    ```

    ```text
    Staged key promoted to APP_KEY in .env; the old key moved to APP_KEY_PREVIOUS.
    Next: restart every process (staggered is fine), then run `panther key:reseal`, then `panther key:status`.
    ```

4. **Restart every process again,** staggered if you like. A process still on the old key can read
   what a restarted one signs (it knows that key as `APP_KEY_NEXT`), and a restarted process can
   read what the old key signed (it is now in `APP_KEY_PREVIOUS`).
5. **Re-sign what is waiting.** Jobs sit in the queue signed with the old key, and queued mail is
   encrypted with it. `panther key:reseal` moves every waiting or parked job to the new key. It
   needs the `jobs` feature and `QUEUE_DRIVER=redis`. See [`key:reseal`](../cli/commands.md#keyreseal).
6. **Check that the old key is no longer needed.** Run `panther key:status`. When no job needs a
   previous key, it says `Safe to remove APP_KEY_PREVIOUS from the queue's side`. A job a worker holds
   at that moment is counted apart and is re-signed when it is retried or finishes, so run it
   again once those jobs are done if it says `Not yet`. It also reminds you of what else to wait for:
   any storage link the old key signed must expire (links last up to 7 days), and, with the `auth`
   feature, so must access tokens it signed (`ACCESS_TOKEN_TTL`, in seconds). See
   [`key:status`](../cli/commands.md#keystatus).
7. **Remove the old key yourself.** Delete it from `APP_KEY_PREVIOUS` in your settings, and restart.
   No command does this for you, and nothing removes it on a timer: the old key stays accepted until
   you take it out. After the last previous key goes, nothing signed with it works.

If you have more than one previous key (you rotated again before removing the first), drop the
oldest first. Each rotation puts the key it replaces at the front of the list.

If the app has no `jobs` feature, there is no queue to re-sign: skip steps 5 and 6, and wait for
access tokens and storage links to expire before step 7. `panther key:rotate` itself does not need
the `jobs` feature.

!!! note "Scheduler ids during the promote restart"
    The scheduler gives each scheduled run an id made from `APP_KEY`, so that a run it tries to queue
    twice is only queued once. The id changes when `APP_KEY` does, and the scheduler never checks
    one, so the old key cannot vouch for it. A run the scheduler was part-way through queueing when
    it restarted on the promoted key can therefore be queued a second time, under a new id. Delivery
    is already at least once, so write the jobs a schedule fires to be safe to run twice.

#### A leaked key

If the key leaked, anyone holding it can forge access tokens and jobs. So the old key must not be
accepted for anything. Whoever saw `APP_KEY` most likely saw the keys beside it in `APP_KEY_PREVIOUS`
too, so `key:rotate --leaked` drops those as well. It does it all in one step:

1. **Save the old key if mail or secret inputs are queued.** Queued mail, and the secret inputs of
   queued jobs, are encrypted with the leaked key, and resealing them later (step 5) needs that key
   once more. If any `mail.send` job or job with secret inputs is waiting, copy the
   current `APP_KEY` from `.env` somewhere safe first. The command says so and asks before it
   changes anything.
2. **Replace the key.** This writes a new `APP_KEY` to `.env`, does not keep the old one, removes
   every key from `APP_KEY_PREVIOUS`, and clears any staged `APP_KEY_NEXT`. It prints how many
   previous keys it removed, never which:

    ```sh
    panther key:rotate --leaked
    ```

    ```text
    Queued mail and the secret inputs of queued jobs were sealed with the current APP_KEY: resealing them later (`panther jobs:reseal`) needs that old key, and this replaces it. If mail or jobs with secret inputs are queued, copy the current APP_KEY from .env somewhere safe first.
    Replace APP_KEY now? [y/N]: y
    APP_KEY replaced in .env; the old key was not kept.
    Removed 1 previous key from APP_KEY_PREVIOUS.
    Next: stop every process and restart them together, then run `panther jobs:failed` and `panther jobs:reseal JOB_ID` to review parked jobs.
    ```

    In a script, pass `--yes`: without a terminal it will not ask, and refuses without it. If you
    are sure the older keys in `APP_KEY_PREVIOUS` were not exposed, `--keep-previous` keeps them.
    Kept keys stay fully trusted: they still verify and decrypt everything they signed. When in
    doubt, leave them out.

3. **Stop every process, then start them together** (the app, every worker and the scheduler).
   Do not stagger: a process still on the leaked key would go on signing with it, and the
   restarted ones would refuse what it signs.
4. **Find the jobs that were refused.** Jobs that were waiting are signed with the leaked key, so a
   worker refuses each one and parks it as `EnvelopeRejected`. List them:

    ```sh
    panther jobs:failed
    ```

    A delayed job is refused only when it comes due. Until then it is not parked, `jobs:failed`
    does not list it and `jobs:reseal` cannot reseal it. `panther key:status` counts it under `Jobs
    no configured key verifies`. Check `jobs:failed` again after the longest delay you queue.

5. **Review each one, and re-sign only the ones you expect.** `panther jobs:reseal JOB_ID` shows the
   job, every field marked unverified, with a digest of each input (`--show-inputs` shows the values),
   and asks you to confirm. Anyone who held the leaked key could have written a job, so Bast does not
   re-sign them in bulk, and [`jobs:retry`](../cli/commands.md#jobsretry) refuses them. Do not script
   `jobs:reseal --yes` over every row of `jobs:failed`: that re-signs, unseen, whatever a forger
   wrote, the bulk re-sign this flow exists to avoid. A queued mail job, or a job with secret inputs, also needs the old key you
   saved in step 1: the command asks for it, hidden, to read a mail job's recipients and subject and seal the
   message or inputs again, and never stores it. See [`jobs:reseal`](../cli/commands.md#jobsreseal).
6. **Delete the parked mail or jobs with secret inputs you will not reseal.** A parked `mail.send`
   job still holds its message, and a parked job with secret inputs still holds them, encrypted with
   the leaked key, so anyone with that key and access to Redis can read them. No command deletes a
   parked job yet. With the default key prefix, remove each one from Redis by hand:

    ```sh
    redis-cli ZREM bast:jobs:parked JOB_ID
    redis-cli DEL bast:jobs:job:JOB_ID
    ```

If it was an earlier key that leaked, not the current one, you do not need `--leaked`: delete that
key from `APP_KEY_PREVIOUS` and restart, and whatever it signed is refused.

`key:rotate` refuses, and changes nothing, when it cannot be sure its edit will take effect: when
any of the three keys is also set as a real environment variable (which wins over `.env`), or when
`.env` sets one twice or in a form it does not edit (`export APP_KEY=...`, spaces around `=`).
Fix the line by hand and run it again; do not run `generate:key` to fix it, since that adds another
line. See [`key:rotate`](../cli/commands.md#keyrotate).

#### What stays invalid on purpose

Rotation never revives something a key you no longer list signed.

- **After a leak, access tokens and storage links signed with the leaked key.** Clients get a 401
  and ask for a new access token with their refresh token, so nobody has to log in again. Re-issue
  the storage links people were holding. There is no bulk way back for either.
- **Jobs and mail the leaked key signed,** until you review each one with `jobs:reseal`.
- **Anything signed with a key that is in neither `APP_KEY`, `APP_KEY_NEXT` nor `APP_KEY_PREVIOUS`.**
  That includes everything signed before you removed a previous key.

Some things are never affected by a rotation, because `APP_KEY` does not sign them: **refresh tokens,
password-reset tokens, invitation tokens, API keys, and the codes and tokens of
[OAuth sign-in](../features/mcp-oauth.md).** They are random strings that Bast stores as hashes. A rotation does not invalidate them, and it does not protect you from a stolen one. A
password reset signs one user out everywhere: see [Auth](../features/auth.md).

#### When the keys are real environment variables

`panther key:rotate` edits `./.env`, and nothing else. If `APP_KEY`, `APP_KEY_NEXT` or
`APP_KEY_PREVIOUS` is set in the real environment, as it should be in production, the command
refuses and changes nothing: a variable set there wins over `.env`, so the edit would not take
effect. It names the variable, never its value:

```text
Error: APP_KEY is set in the environment, which wins over .env: key:rotate cannot rotate it. Set APP_KEY, APP_KEY_NEXT and APP_KEY_PREVIOUS where the environment is set, or unset them there and keep the keys in .env
```

Do the same steps by hand in your secret store or process manager. Make a key with
`python -c "import secrets; print(secrets.token_urlsafe(48))"`, then:

| Step | Set |
|---|---|
| Stage | `APP_KEY_NEXT` to the new key. Restart every process. |
| Promote | `APP_KEY` to the value that was in `APP_KEY_NEXT`. `APP_KEY_PREVIOUS` to the old `APP_KEY`, then a comma and any keys it already held. Remove `APP_KEY_NEXT`. Restart every process. |
| Leaked | Save the old `APP_KEY` first if mail is queued. `APP_KEY` to the new key. Remove `APP_KEY_PREVIOUS` (keep an older key only if you are sure it was not exposed) and `APP_KEY_NEXT`. Stop everything and restart together. |

The rest is the same: `panther key:reseal`, `panther key:status` and `panther jobs:reseal` read the
keys from the environment, so run them with the same settings as your workers.

!!! warning "Without an `APP_KEY`, jobs are not signed"
    If the `jobs` feature runs without an `APP_KEY` (an app without `auth`), nothing in the queue
    is signed. Anyone who can write to your Redis can queue any job by hand and have it run as a
    system actor, which holds every role. Keep Redis private and password-protected, and set an
    `APP_KEY`. See [Deploying](../deploying.md#workers).

## Database roles for the change log

The `audit` feature's change log (`bast_changes`, see [Record changes in the change log](../how-to/change-log.md)) is
append-only: Bast refuses to change or delete an entry, and two triggers refuse a raw `UPDATE` or `DELETE`. That
protects the log from the app, not from whoever administers the database: `TRUNCATE`, `DROP TABLE` and
`DROP TRIGGER` skip the triggers. Run the app as a role that cannot do those:

- **The runtime role** (the user in `DATABASE_URL`) gets `SELECT` and `INSERT` on `bast_changes`, and must not own
  it. It must not have `TRIGGER`, `ALTER`, `DROP` or `TRUNCATE` on it either: each one lets a role get past the
  triggers.
- **The migration role** owns the tables and runs `panther migration:run`. Bast has one `DATABASE_URL`, so run the
  migration step with `DATABASE_URL` set to the migration role's URL, and the app with the runtime role's. Give the
  migration role to your deploy step only.
- **SQLite** has no roles: whoever can write the database file can change the log. Keep the file readable and
  writable by the app's user alone.
- **MySQL and MariaDB with binary logging on**: creating the triggers needs `log_bin_trust_function_creators=1`,
  or a migration user with `SUPER`.

Each database grants differently:

- **PostgreSQL.** Grant `SELECT` and `INSERT`, and `USAGE` on the id sequence. Check that no
  `ALTER DEFAULT PRIVILEGES ... GRANT ALL` gives the runtime role `TRUNCATE` on new tables, and never run the app as
  a superuser: a superuser can turn every trigger off for its session.

    ```sql
    REVOKE ALL ON bast_changes FROM app_runtime;
    GRANT SELECT, INSERT ON bast_changes TO app_runtime;
    GRANT USAGE ON SEQUENCE bast_changes_id_seq TO app_runtime;
    ```

- **MySQL and MariaDB.** There is no table owner: a user with `TRIGGER` on the table can drop its triggers, and one
  with `DROP` can `TRUNCATE` it. The usual `GRANT ALL ON app.* TO app` gives both, so grant the runtime user the
  other tables by name, and this one only:

    ```sql
    GRANT SELECT, INSERT ON app.bast_changes TO 'app_runtime'@'%';
    ```

- **SQL Server.** `ALTER` on the table allows `DISABLE TRIGGER` and `TRUNCATE TABLE`. The runtime user must not be
  in `db_owner` or `db_ddladmin`, and gets only:

    ```sql
    GRANT SELECT, INSERT ON dbo.bast_changes TO app_runtime;
    ```

A model of your own that is [append-only](../how-to/append-only.md) is protected the same way: grant the runtime role only
`SELECT` and `INSERT` on its table too.

To trim or erase entries, see [Retention and erasure](../how-to/change-log.md#retention-and-erasure).

## `READY_TIMEOUT`

`READY_TIMEOUT` applies to the `observability` feature (install the `otel` extra: `pip install "Bast[otel]"`). `GET /ready` runs the database check and, with `jobs` on Redis, the Redis check, and gives each this many seconds. A check that has not answered by then counts as failed and `/ready` answers `503`. The setting is checked for every app, with or without the feature: `READY_TIMEOUT=0` stops an app from starting even when `observability` is off. It is a number of seconds above 0 and the default is `2`; `0`, a negative number, `nan` and `inf` stop the app from starting. Keep it below your readiness probe's own timeout, so `/ready` answers before the probe gives up. See [Observability](observability.md#the-health-and-ready-endpoints).

## `DEBUG`

`DEBUG` is for local development (default `false`). It turns on the GraphiQL playground at
`GET /graphql` (see [below](#graphql_ide)); it changes nothing else. `panther new` writes `DEBUG=true`
into the project's `.env`, which is the developer's own file and is not meant to be deployed. In
production leave `DEBUG` unset, so that a copied `.env` cannot turn the playground on.

What does change what a client can see is built in, not a setting: a server error (5xx) is always
answered with `Internal server error` and no detail, and the full error goes to the log. See
[security](../project/security.md).

## `GRAPHQL_IDE`

With GraphiQL on, `GET /graphql` serves the GraphiQL page, an interactive query editor, and `POST
/graphql` still serves queries. With it off, only `POST /graphql` exists (a `GET` gets a 405).
`GRAPHQL_IDE` has no fixed default: unset or empty, it follows `DEBUG`; `true` or `false` overrides
`DEBUG`. In production, leave both unset, or set `GRAPHQL_IDE=false` to make it certain.

Turning it off does not hide your schema. GraphQL introspection is always on, because Bast does not
let you switch it off. Treat the schema as public.

## Keeping secrets out of places

- **Logs.** `APP_KEY`, `REDIS_URL` and the passwords and secrets of mail and storage providers are
  secret strings in Bast, so they do not appear when settings are printed, and Panther's errors name a setting but never its value. A
  traceback can still hold details of your environment, so treat logs as sensitive. Your own code
  and your proxy are another matter: do not log request headers (`Authorization`) or bodies.
- **Database and Redis URLs.** Both carry passwords. Panther and the app withhold them from errors,
  but an operator pasting a URL into a ticket does not. Keep them in the secret store.
- **Storage links.** A signed storage link is a secret until it expires, and access logs record
  URLs. See [Storage](../features/storage.md).
- **Backups.** A database backup holds hashed passwords, refresh tokens' hashes and your audit log.
  Protect it as you protect the database.
- **The reference app and examples.** Copy the placeholder style used in these docs
  (`change-me-to-at-least-32-random-bytes`) and never reuse an example value.

## A production environment, as an example

This is an illustration of the variables a small app with every feature on might set. Every value
is a placeholder.

```sh
# Example only: set these in your process manager or platform, not in a deployed .env.
APP_MODULE=app:app
APP_KEY=change-me-to-at-least-32-random-bytes
DATABASE_URL=postgresql+asyncpg://bast:change-me@db.internal:5432/bast
DATABASE_LOCK_TIMEOUT=5
QUEUE_DRIVER=redis
REDIS_URL=redis://:change-me@redis.internal:6379/0
RATE_LIMIT_STORE=redis
TRUSTED_PROXIES=10.0.0.0/8
# TRUSTED_PROXY_HEADER=forwarded   # only if your proxy writes Forwarded, not X-Forwarded-For
APP_URL=https://api.example.com
MAIL_MAILER=smtp
MAIL_HOST=smtp.example.com
MAIL_FROM_ADDRESS=app@example.com
```

## Related

- [Deploying](../deploying.md)
- [Production checklist](checklist.md)
- [Reverse proxy and HTTPS](reverse-proxy.md)
- [Settings reference](../reference/settings.md)
- [Security](../project/security.md)
