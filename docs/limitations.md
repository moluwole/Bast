# Known limitations

Bast 2 is a first release. Know these before you depend on it:

- Eight features exist (`database`, `auth`, `organizations`, `audit`, `jobs`, `mail`, `storage`, `mcp`).
  Notifications and reports are planned, not built.
- The `mcp` tool door has no approval step (a mutating tool runs straight away), serves tools only (no resources
  or prompts), and has no OAuth sign-in for MCP clients yet: see [`docs/modules.md`](modules.md#mcp) and
  [AI safety](ai-safety.md).
- Storage links are secrets that access logs record, and local upload links can be reused until they
  expire: see [`docs/modules.md`](modules.md#storage).
- Turning `organizations` on in a project that already has rows needs
  `panther organizations:backfill --name NAME` (`panther migration:create` refuses and says so);
  it puts every row and user in one organization.

- GraphQL requests are bounded by depth (10), by root fields per operation (20, aliases and root
  fragments included; `GRAPHQL_MAX_ROOT_FIELDS`), by relation loads per request (2000, past
  which relation fields fail with `bad_request`; `GRAPHQL_MAX_RELATION_LOADS`) and by the
  has-many cap (100 records). There is no finer cost analysis, and a query's root fields still run
  concurrently, so lower the root-field limit if your connection pool is small.
- `field(hidden=True)` keeps a field out of outputs and list filters only; a model exposed for
  `create`/`update` still accepts it as input.
- GraphQL object inputs (a Pydantic model or `TypedDict`, alone or in a list, such as a checkout's
  `items`) are typed as `<Class>Input` with camelCase fields. Their constraints are still checked by
  the action, with the same errors as REST. A value the schema rejects (wrong type, unknown field,
  missing required field) is `bad_request`; a Decimal field is a `String` there, so a JSON number such as
  `1.5` is refused while REST accepts it. A model with `extra="allow"`, or a before-validator that
  accepts other shapes, only receives the declared shape over GraphQL. A few aliasing configurations
  keep the field as `JSON`, and so does the field closing a cycle of required object fields (such
  as `next: "Chain"` on `Chain`, which GraphQL cannot type): its value is written with REST keys.
  A string forward reference is resolved when the schema is built, as Pydantic resolves it at the
  model's first validation (rebuilding the model). If any of a model's references cannot be
  resolved, all of its references not resolved yet stay `JSON` (Pydantic cannot validate that model
  either). A model defined in a function that names a local class defined after it stays `JSON`
  for that field, unless a class of that name exists at module level, which is then used.
- Mail is sent through named mailers (`config/mail.py`, `MAIL_MAILER`). Without the `jobs` feature it is
  sent in the request after the commit: a slow provider shows up as request latency, and a failed
  send is logged, not raised. With `jobs` it is queued on the `mail` queue (which `panther worker`
  serves by default) and retried; the queued message is encrypted with a key from `APP_KEY` (which
  `mail` with `jobs` therefore requires), and mail jobs are not audited. A queued message's attachments are capped at 10 MiB. See
  [`docs/modules.md`](modules.md#mail).
- Jobs: rotating `APP_KEY` invalidates every job still queued (each is refused and parked as
  `EnvelopeRejected`); drain the queue first. Delivery is at least once: a job whose worker dies is
  run again, so write jobs that can safely run twice. A job queued from an action is queued after
  the commit; if Redis is down at that moment the job is lost and the failure is logged. A read-only
  action (`mutates = False`) cannot queue a job that writes (`ConfigurationError`, audited like a
  refused write); it may queue a job that is itself `mutates = False`. Jobs are
  signed, not encrypted (mail jobs excepted): their inputs sit in Redis as plain JSON, and the status records are not
  signed (only the jobs themselves are). Without `APP_KEY` nothing is signed: anyone who can write to Redis can run any job as a system actor with every role, so keep Redis private. A job queued from an event handler runs as the system actor `dispatch` (every role, no organization), not as the user whose action raised the event. `QUEUE_DRIVER=memory` keeps jobs in the process that queued
  them and runs nothing by itself: only `run_pending()` (tests and scripts) runs them. It is not for production, and `panther worker` refuses it. The Redis
  queue needs one Redis or Valkey 7+ server, not a cluster, and the clocks of worker hosts must
  agree to well within `JOB_VISIBILITY_MARGIN` (30 seconds). There are no job priorities.
  Recurring jobs are queued at most once per fire (see
  [`docs/modules.md`](modules.md#recurring-jobs)); the hosts running `panther scheduler` must
  keep their clocks within two hours of each other.
- There is no rate limiting and no CORS handling; put them in front (a proxy) or add them
  yourself.
- Four databases are tested on every change: PostgreSQL, MySQL/MariaDB, SQL Server and SQLite. Oracle,
  CockroachDB and other SQLAlchemy async databases are best-effort: nothing tests them. SQLite is for
  development and tests (a single writer); use a server database in production. String equality, trailing
  spaces and sort order follow each database's own rules in a few places, DDL is not transactional on
  MySQL, MariaDB and Oracle, and an existing database needs a few hand steps to move to this release:
  see [`docs/modules.md`](modules.md#database).
