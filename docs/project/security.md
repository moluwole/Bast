# Security

This page says how to report a vulnerability, which versions get fixes, and what Bast does for
security by itself. It also says what it leaves to you. The policy itself is
[`SECURITY.md`](https://github.com/moluwole/Bast/blob/main/SECURITY.md) in the repository.

## Supported versions

| Version | Supported |
|---|---|
| 2.x | Yes. Until 2.0.0 is released, fixes go to the `main` branch. |
| 1.x (`v1-final`) | No |

## Report a vulnerability

Do not report a security vulnerability in a public issue, pull request or discussion.

Report it privately through GitHub: open the repository's **Security** tab and choose **Report a
vulnerability**. If that option is missing, open an issue that asks for a private way to send a
security report, and leave every detail of the vulnerability out of it. In the private report,
include:

- what the vulnerability is and what an attacker could do with it;
- the Bast version or commit, and which features are switched on;
- the smallest steps or code that reproduce it.

Do not include real secrets (`APP_KEY`, database passwords, tokens) in the report.

You will get an acknowledgement, and the report stays private until a fix is released. Bast is
maintained by volunteers, so there is no fixed response time.

## What Bast does for you

These behaviours are built in. They are facts about this version, not settings.

- **Policies guard every action, through every door.** An action names a policy, and every door (REST, GraphQL, MCP, WebSocket)
  applies it before the action runs. See [Policies](../policies.md).
- **Organizations are isolated.** With `organizations` on, every record and role belongs to one
  organization, and data does not cross between them. See
  [Tenant isolation](../architecture/tenant-isolation.md).
- **Passwords are hashed** with Argon2 (the `auth` feature depends on `argon2-cffi`), and refresh
  tokens and API keys are stored as hashes. Refresh tokens rotate, and reusing a rotated one
  signs the user out everywhere. See [Auth](../features/auth.md).
- **Server errors hide their cause.** An error answered with a 5xx status always says
  `Internal server error` (code `internal_error`). The real error goes to the log. Errors below 500, such as a
  refusal or a validation failure, say what is wrong.
- **Hidden fields stay out of outputs.** A model field declared `hidden=True` is left out of the
  fields an action returns and out of list filters. It is also read-only, so the generated create
  and update refuse it as input, unless you declare it `read_only=False` for a write-only value.
  See [Models](../models.md).
- **The audit log redacts secrets, before any audit sink sees them.** With `audit` on, the inputs
  of an action, as stored and as passed to a custom audit sink, replace the value of any key whose
  name contains `password`, `passwd`, `secret`, `token`, `authorization`, `api_key`
  (`api-key`, `apikey`), `credential`, `cookie`, `private_key` (`private-key`, `privatekey`) or
  `session` (in any case) with `[redacted]`, and do the same for every hidden field of the action's
  models.
- **An app that builds its own audit record must redact its inputs** before handing the record to
  a sink. Secrets written inside free text are not redacted. See [Audit](../features/audit.md).
- **Errors from the command line and the database never hold URLs or passwords.** `panther` withholds
  details of database, Redis and settings errors, and replaces a configured URL or password that
  appears in other text with `***`.
- **Jobs and queued mail are protected from a writer to Redis who lacks `APP_KEY`.** Jobs are signed
  with a key derived from `APP_KEY`, and queued mail is encrypted with one. See
  [Configuration and secrets](../deployment/configuration.md#app_key).
- **Storage links are signed, expire and do not leak.** Local links carry a signature from `APP_KEY`;
  the routes that serve them send `X-Content-Type-Options: nosniff` and
  `Cache-Control: private, no-store`. Bast does not write a link or a signature into a log or error.
- **GraphQL is bounded.** Query depth (10), root fields (20) and relation fields (2000) are limited.
  `GRAPHQL_MAX_DEPTH`, `GRAPHQL_MAX_ROOT_FIELDS` and `GRAPHQL_MAX_RELATION_LOADS` set them. Before a document
  is validated on the event loop, its shape is bounded on both doors: tokens (`GRAPHQL_MAX_TOKENS`, 5000),
  selections once fragments are expanded (`GRAPHQL_MAX_SELECTIONS`, 1000) and overlapping pairs validation would
  compare (`GRAPHQL_MAX_OVERLAPS`, 2000), so a small crafted document cannot hold the loop. One request
  holds at most `GRAPHQL_MAX_CONNECTIONS` (1) database connections at once, so a query with many root
  fields cannot take the connection pool from other requests (keep `GRAPHQL_MAX_CONNECTIONS` below the
  pool size). The GraphiQL page is on when `DEBUG` is on, unless `GRAPHQL_IDE=false`, or when
  `GRAPHQL_IDE=true`; leave both off in production. By default it keeps nothing typed in its headers editor, where
  the credential goes, in the browser's storage ([GraphiQL](../features/graphql-subscriptions.md#graphiql)). [GraphQL
  subscriptions](../features/graphql-subscriptions.md) are bounded per connection (`GRAPHQL_MAX_SUBSCRIPTIONS`,
  20), their documents by the same depth and shape limits and by size (`GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES`,
  8 KiB, refused before it is parsed or validated), and each event by the relation-load limit and a 5-second run
  time; every record event is read again as the subscriber and checked with their `get` policy before it is
  sent, and a JSON event's declared policy is checked again per receiver group. A re-check that cannot run
  ends the subscription (fails closed), and a subscription to one record ends with `not_found` once an update
  shows the subscriber can no longer see it. A subscription sent over HTTP is refused (`bad_request`).
  These limits bound a document's size, depth and root fields, not the time it takes to validate: a crafted
  document of a few kilobytes can still hold the event loop for seconds, on `POST /graphql` and on a
  subscribe alike ([Known limitations](../limitations.md#graphql)). Rate-limit `/graphql` at your proxy.

## What Bast leaves to you

- **`APP_KEY`.** Generate it, keep it secret, and rotate it with `APP_KEY_NEXT` and `APP_KEY_PREVIOUS`, so a planned
  rotation breaks nothing and a leak has a plan.
  [Configuration and secrets](../deployment/configuration.md).
- **TLS.** Bast has none; do it at your proxy. Turn on [rate limiting](../features/rate-limiting.md), and keep a limit at the proxy too.
  [Reverse proxy and HTTPS](../deployment/reverse-proxy.md).
- **Which origins may call the API from a browser.** CORS is closed until you set `CORS_ALLOWED_ORIGINS`.
  Name exact origins; `*` allows every origin. [Call Bast from a browser](../how-to/cors.md).
- **Redis.** Keep it private and password-protected. Jobs are signed, not encrypted (mail jobs
  and [secret inputs](../features/jobs.md#secret-inputs) excepted): their inputs sit in it as plain JSON. Without an `APP_KEY`, nothing is signed, and anyone who
  can write to Redis can run any job as a system actor with every role.
- **The realtime broker is inside your trust boundary.** With `REALTIME_BROKER=redis`, broker messages are
  neither signed nor encrypted. A model change carries only the model and id (each receiver reads the record
  again), but a JSON event of a [GraphQL subscription](../features/graphql-subscriptions.md), and a
  `/realtime` topic message, carries its data in clear, and anyone who can publish to the channel can send an
  event to any organization's subscribers. Use Redis with a password (or ACL user) and TLS (`rediss://`),
  reachable only from your app.
- **Introspection.** GraphQL introspection is always on: treat your schema as public.
- **Logs.** Tracebacks can hold details of your environment, and access logs record storage links.
  Keep logs private. [Observability](../deployment/observability.md).
- **Your policies.** The stub `panther create:action` writes lets any signed-in caller in. Tighten it.
- **Paths of stored files.** They appear in errors and logs. Name files by id, not by a person's name.

See also [Known limitations](../limitations.md).

## Related

- [Production checklist](../deployment/checklist.md)
- [Troubleshooting](troubleshooting.md)
- [`SECURITY.md` on GitHub](https://github.com/moluwole/Bast/blob/main/SECURITY.md)
