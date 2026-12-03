# 0002 — Opt-in modules, background jobs and the `panther` CLI

- **Status:** Accepted
- **Date:** 2026-12-03
- **Builds on:** [0001 — Bast 2.0 Core](0001-core.md). Where this document and 0001 disagree, this one wins (see "What changes in 0001").

## Context

Core (0001) shipped a working async framework: models, actions, policies, REST + GraphQL, auth, organizations and audit, all through one pipeline. Two things surfaced once it existed:

1. **Everything in Core is always on.** Auth, organizations and audit are fused into the pipeline, a database is required, and a project pays for all of it even when it needs none of it. The owner wants Bast to be **flexible** (switch a feature on when a project needs it) and **lean and fast** (a feature that is off costs nothing). Some projects will need only the AI capabilities, with **no database at all**.
2. **Sub-project 2 is due.** The owner's team uses Celery in every Django project for **sending email, scheduled reports and long-running imports — anything slow enough to freeze the UI**. They have rebuilt notifications in 4 projects and dashboards/reports in 4. Core's mail sender is console or a single SMTP host, sent inside the request with no retry; its events are in-process and lost if the process dies.

The owner also set a speed bar: **Bast must be faster than FastAPI**, measured fairly.

Two departures from Bast 1.x went in with Core without being discussed, and this document reverses them: 1.x loaded settings from a `.env` file with plain names (`APP_NAME`, `APP_KEY`, `DB_HOST`) plus a `config/config.py`, and its CLI was `panther` with `create:*` and `migration:*` commands. Core shipped `BAST_*` environment variables only and a `bast` command with Django-style names.

## Goals, non-goals, anti-goals

**Goals**
- A small **kernel** plus **opt-in modules**, every module **off by default**. A module that is off does no work and creates no tables.
- Bast runs with **no database**: a plain action server over REST and GraphQL.
- **Background jobs** and a **scheduler** on Redis, built by Bast.
- **Mail** through named mailers with **no provider lock-in**: application code never names a provider; Mailgun, Resend, Amazon SES and SMTP are built in, and any other provider plugs in as a first-class transport. Retried as jobs.
- **Storage** for uploads, report files and expiring download links: local disk and S3-compatible (the team uses **DigitalOcean Spaces**).
- **Notifications** over **email** and **in-app**.
- **Reports** as **dashboard data and files**, on demand or scheduled.
- **Settings** the 1.x way: `.env` plus `config/` files, plain names.
- The **`panther`** CLI, with 1.x's command style.
- A **benchmark ladder** that shows Bast faster than FastAPI at every feature level.

**Non-goals** (each gets its own design later)
- **Search** (full-text and vector) as a module with Postgres / Elasticsearch-OpenSearch / RediSearch backends. The owner needs both in-app search and AI retrieval. This design only makes sure jobs can keep an index up to date.
- **Live push** (server-sent events / websockets). Built once with the AI module's streaming, then reused by notifications.
- Per-user notification preferences, SMS and mobile push channels, an admin UI, rate limiting.
- Built-in transports beyond Mailgun, Resend, SES and SMTP (others plug in through the public transport interface or a provider package).

**Anti-goals** (failure even if it technically works)
- A module that is off still costing time per request, opening connections, or needing its dependencies installed.
- A switched-on module silently half-working because something it needs is missing. Bast refuses to start instead.
- A job that runs for a change that was rolled back.
- A job lost silently: a failing job is parked where someone can see and re-run it, never dropped.
- A scheduled job firing twice because two schedulers are running.
- Depending on a small, single-maintainer library for a load-bearing layer (the Orator lesson, carried from 0001).
- Users writing Redis, boto or provider-SDK code to do ordinary things.
- **Mail provider lock-in:** switching provider must never require changing application code.
- A benchmark that flatters Bast by making FastAPI do less work.

## Approaches considered

**Job engine** (everything else in this design sits on it)

| Approach | Trade-off | Decision |
|---|---|---|
| A. Wrap Celery | Team knows it, very mature; predates asyncio (async jobs need workarounds), heavy, works against the speed bar | Not chosen |
| B. Wrap a smaller async library (arq, SAQ, Taskiq) behind Bast's API | Quickest; async-native; but small projects (arq in maintenance mode, SAQ mostly one maintainer): the Orator anti-goal | Not chosen |
| **C. Bast's own engine on Redis** | More to build and test; no third-party risk, async throughout, tuned for the speed bar, fits the pipeline exactly | **Chosen by owner** |

**Queue store:** Postgres (enqueue in the same transaction), Redis, or in-memory. **Owner chose Redis**, as with Celery today. In-memory is kept for development and tests.

**In-app delivery:** live push vs polling. **Owner asked for a recommendation; polling chosen** (Claude's recommendation): business-app notifications don't need sub-second delivery, polling needs nothing extra to run, and live push arrives later with the AI module's streaming.

**Benchmark comparison:** typical-team FastAPI vs hand-tuned FastAPI. **Owner chose typical-team** as the target.

## Decisions made by the owner

- Modules are optional and **off by default**: auth, audit, background tasks and the rest. Reasons: flexibility and lean/fast.
- Bast must run with **no database** (AI-only projects).
- Mail must support **providers other than SMTP**, with **no lock-in to any provider**. The team uses **Mailgun** and **Resend**; **AWS SES** and others must be possible.
- Jobs: **Redis** is the queue. **Own engine** (approach C).
- Celery use today: email, scheduled reports, long-running imports.
- Notifications: **email and in-app**.
- Reports: **both** dashboard data and files.
- File storage: **DigitalOcean Spaces**.
- Search is needed for **both** in-app search and AI retrieval (separate design).
- CLI name: **`panther`**. The Wakandan theme stays in tooling; public API names stay plain, and no Marvel-owned names are used.
- Settings: `.env` + `config/` files with plain names (shape approved).
- Benchmark: whatever is switched on in Bast is implemented in FastAPI too; target is **typical-team FastAPI**.

## Design

### 1. Kernel and modules

**The kernel** is always present: settings, actions, the pipeline, the REST and GraphQL doors, input/output validation, errors, in-process events, and the CLI.

**Modules**, each off until listed in `config/app.py`:

| Module | Needs | Gives |
|---|---|---|
| `database` | `DATABASE_URL` | models, query API, migrations, a session per action |
| `auth` | `database` | users, login/refresh, API keys, password reset; actors in the pipeline |
| `organizations` | `auth` | tenancy, per-org roles, invitations |
| `audit` | `database` | one audit entry per mutating action (0001's rules, when on) |
| `jobs` | `REDIS_URL` (or `memory` driver) | queue, worker, scheduler, durable events |
| `mail` | — (jobs optional) | named mailers, providers |
| `storage` | — | disks, uploads, expiring links |
| `notifications` | `mail` for email; `database` + `auth` for in-app | notification classes, channels, in-app API |
| `reports` | `database`; `jobs` + `storage` for files | report classes, dashboard data, exports, scheduled reports |

```python
# config/app.py
features = ["database", "auth", "jobs", "mail"]
```

Rules:
- **Startup check.** Missing dependencies, missing settings or a missing optional package (for example `mail` with a Resend mailer but `bast[resend]` not installed) stop startup with a message naming what to add. Never a failure at the first request.
- **Off costs nothing.** No middleware, no per-request lookup, no import of the module's heavy dependencies, no tables in migrations.
- **The pipeline stays one pipeline.** Its steps are fixed in order (authenticate → organization → policy → transaction → audit → events → jobs queued). Each step runs only when its module is on. The same action behaves identically through every door, as in 0001.
- **Without `database`:** no session is opened; actions take and return plain typed values (Pydantic models, primitives). `Model` subclasses and migrations are unavailable and refuse with a clear error.
- **Without `auth`:** every call is anonymous. Policies still run and see an anonymous actor, so they can allow everyone or no one; public-action behaviour from 0001 is the norm.
- **Contexts:** `bast.context(...)` keeps its 0001 contract when `database` is on. Without it, a context still carries actor, organization and settings but no session.

### 2. Settings

- **`.env` is loaded automatically** from the project root. Real environment variables override it. `panther new` writes `.env.example` and copies it to `.env`; `panther generate:key` writes `APP_KEY`.
- **Plain names, no prefix** (1.x and Laravel style): `APP_NAME`, `APP_KEY` (replaces `BAST_SECRET_KEY`), `DEBUG`, `DATABASE_URL`, `REDIS_URL`, `MAIL_MAILER`, `MAILGUN_DOMAIN`, `MAILGUN_SECRET`, `RESEND_KEY`, `SPACES_KEY`, `SPACES_SECRET`, and so on.
- **`config/` holds the structured parts**, one Python file per area: `app.py` (features), `mail.py` (mailers, default), `queue.py` (connections, queues, retry defaults), `schedule.py` (recurring jobs), `storage.py` (disks). Values in these files read from the environment; secrets never live in code.
- **Validated at startup** with the same typed settings as Core, per module: a module's settings are only required when it is on.
- `BAST_*` names are removed (2.0 is still a dev release; the quickstart and docs are updated).

### 3. The `panther` CLI

The 1.x command style comes back. `bast` stays as an alias for one release.

| Command | Does |
|---|---|
| `panther new <name>` | create a project (layout, `config/`, `.env.example`, `.env`) |
| `panther generate:key` | write a new `APP_KEY` to `.env` |
| `panther create:model / create:action / create:policy / create:job / create:notification / create:report / create:mailer` | generate a file from a template, in the project's layout |
| `panther migration:create [-m]` | write a migration (today's `makemigrations`, same drop-table guard) |
| `panther migration:run [--to]` | apply migrations (today's `migrate`) |
| `panther migration:rollback` | undo the last migration |
| `panther migration:reset` | undo all migrations |
| `panther run` | serve with Granian |
| `panther worker [--queue]` | run job workers |
| `panther scheduler` | run the scheduler |
| `panther jobs:failed` / `jobs:retry <id>` | list parked jobs / re-run one |

Commands that need a module (migrations, worker) say which module to switch on when it is off.

### 4. Jobs and the scheduler (Bast's own engine on Redis)

**A job is an action.** `class ImportCustomers(Job)` declares typed inputs and `handle()` like an action, and runs through the same pipeline (policy, organization, audit when on). Its context records the actor and organization that queued it.

**Queueing:** `ImportCustomers.dispatch(file_id=...)` from an action, event handler or another job. Inside an action, the job is **queued only after the action's transaction commits**; on rollback it is never queued. If the push to Redis fails after a commit, the failure is logged with the job's name and inputs (an outbox for a stronger guarantee is a later option). Outside an action it is queued immediately.

**Engine requirements:**
- **Reliable delivery:** a job taken by a worker that crashes returns to the queue after a visibility timeout. A job may run more than once in that case, so jobs are documented as at-least-once; handlers should be safe to re-run.
- **Named queues** (`default`, `mail`, `reports`...), with workers choosing which to serve.
- **Delays** (`dispatch(..., delay=60)`), **retries** with per-job count and backoff, and a **time limit** per job.
- **Failed jobs are parked** with the error class and attempts, listable and re-runnable from the CLI.
- **Progress:** a running job calls `ctx.progress(done, total, note)`. Progress and status are readable over REST and GraphQL by whoever queued the job, so a UI shows "4,000 of 20,000 rows" instead of freezing.
- **Drivers:** `redis` (works with Valkey) and `memory` (development and tests; runs jobs in-process).

**Scheduler:** recurring jobs are declared in `config/schedule.py` (cron expressions or helpers such as daily at 06:00). `panther scheduler` enqueues them; a Redis lock per tick makes sure a schedule fires once even with several schedulers running.

**Durable events:** with `jobs` on, event handlers registered as queued run as jobs, so they survive a process crash. Without `jobs`, events behave as in 0001.

### 5. Mail

- **Named mailers** in `config/mail.py`, each with a transport and its credentials; `MAIL_MAILER` picks the default.
- **Transports built in:** `mailgun`, `resend`, `ses` (each an optional extra: `bast[mailgun]`, `bast[resend]`, `bast[ses]`, called over their HTTP APIs), `smtp` (0001's TLS rules), `console`, `memory`, and `failover` (an ordered list of other mailers, tried in turn).
- **Sending code never names a provider:** `send(to, subject, body, mailer=None)`; a message can pick a mailer by name.
- **No lock-in.** The transport interface is **public and stable** (one small class: send a message, report success or a retryable/permanent failure). A custom transport is configured exactly like a built-in one, and Bast ships a **transport test suite** any transport can run to prove it behaves like the built-ins.
- **Provider packages:** a separate package (for example `bast-mail-postmark`) registers a transport name through a Python entry point; installing it makes `transport: "postmark"` available with no change to Bast.
- **With `jobs` on,** mail goes out as a job on the `mail` queue and is retried on provider failure. Without it, mail is sent after commit as in 0001.
- Mailgun and Resend are tested against their sandboxes; SES against its sandbox mode.

### 6. Storage

- **Disks** in `config/storage.py`: `local` (development) and `s3` (S3-compatible: DigitalOcean Spaces, AWS S3, Cloudflare R2, MinIO) via an optional extra.
- Put, read, delete, and **expiring download links**. Uploads are accepted by actions as files and stored on a disk; imports read them in jobs.
- Files are scoped per organization when `organizations` is on.

### 7. Notifications

- **A notification is a class** with its message and its channels (`mail`, `in_app`). Sent to one or more users from an action, event or job. Each channel delivers as a job when `jobs` is on.
- **Email** renders the notification's mail version and goes through the mailers.
- **In-app** notifications are stored per user (and organization). Bast serves, over REST and GraphQL: list, unread count, mark one read, mark all read. Clients **poll** (for example every 30 s and on page load); live push comes later without changing these endpoints.

### 8. Reports

- **A report is a class:** its parameters (date range, branch, status), its query, and its columns or figures. It runs through the pipeline, so policy and organization scoping apply.
- **Dashboard data:** served over REST and GraphQL as rows or series for the frontend to chart (Bast stays headless). Optional short-lived caching per report.
- **Files:** requesting an export queues a job that writes **CSV**, **Excel** or **PDF** (Excel and PDF are optional extras) to storage, reports progress, and notifies the requester with an expiring link.
- **Scheduled reports:** a schedule entry plus recipients ("weekly sales, Mondays 07:00, to managers").

### 9. Performance: the benchmark ladder

- **Parity rule (owner):** at every level, the FastAPI app implements exactly the features switched on in the Bast app, no more, no less. Today's gaps (audit input redaction, events) are closed on the FastAPI side.
- **FastAPI style (owner):** written the way a typical team writes FastAPI: SQLAlchemy ORM, `Depends` for auth and organization, Pydantic responses. Today's hand-tuned version is kept as a **stretch line** in the results, not the target.
- **Ladder:** (1) bare action, no database; (2) + database; (3) + auth; (4) + organizations; (5) + audit; (6) + a queued job.
- **Target:** Bast is **faster at every level** on requests per second and p99, over several runs, on Linux (not a shared laptop), with Redis and Postgres on the same network as the apps.
- **In CI:** the ladder runs on every PR that touches the kernel or a module and fails on a regression beyond a set tolerance against the last recorded results.
- **How:** profile each rung, fix what profiling shows; the kernel split is expected to deliver most of the bare-level win. Rust (PyO3) only for hot spots profiling identifies, behind the same public API.

### 10. Settled after builder review (Claude's calls, owner may override)

**Auth without organizations.**
- With `auth` on and `organizations` off, roles are **global**: a user has a set of roles that apply everywhere (a `user_roles` table owned by `auth`), and API keys are global keys carrying one role.
- With `organizations` on, roles come from memberships exactly as in 0001, and global roles are not used.
- Tenant-scoped models only get an `organization_id` column when `organizations` is on.
- Turning `organizations` on later is a migration: `panther migration:create` adds the columns, and a documented backfill command (`panther organizations:backfill --name ...`) creates one organization, assigns every existing row to it, and turns each user's global roles into a membership in it.

**Who a job runs as.**
- Jobs are **internal by default**: not served over REST or GraphQL. A project can expose a separate action whose only work is to queue the job; that action is the door, with its own policy.
- The job's **policy is checked twice**: when it is queued (by the queuing actor, refusing early) and again when each attempt runs.
- At run time the **actor is looked up again** from the stored reference (user id or API key id, plus organization). A user who has been deactivated, has lost a role, or whose key was revoked between queueing and running is denied, and the attempt is parked as denied, not retried. This applies to retries and to `jobs:retry` too.
- **Scheduled jobs** run as a system actor named after the schedule entry (`system("schedule:weekly-sales")`). An entry may name an organization; one that needs to run per organization says so, and the scheduler queues one job per organization.

**Transactions in jobs.**
- By default a job is one transaction, like an action.
- A job can opt into **chunked commits** (`async for batch in ctx.chunks(rows, size=500)`). Each chunk commits on its own, progress reflects committed work, and a retry resumes from the last committed chunk (the job records a checkpoint).
- Audit writes **one entry per attempt**, with the chunk count in its outcome.
- A job queued from inside a chunk is queued when that chunk commits.

**Job status access and storage.**
- Job ids are random and unguessable.
- Status and progress can be read by the actor who queued the job. With `organizations` on, members of that organization holding the `jobs.view` permission can read it too. Scheduled jobs are readable only by `jobs.view` holders.
- Without `auth`, anyone holding the id can read it; the id is the secret, and the docs say so.
- Status lives in Redis and is kept 7 days after a job finishes (`config/queue.py`).

**What a mail message carries (fixed before the transport interface is published).**
- One or more `to` recipients, plus `cc`, `bcc` and `reply_to`.
- `from`: a per-mailer default, which a message can override.
- A text body, an HTML body, or both.
- Attachments, given as bytes or as a storage file.
- Headers, plus provider tags/metadata as a plain mapping that transports may ignore.

**Benchmark rung 6.**
- The FastAPI app queues with **Celery on Redis**: what the owner's team uses, and durable like Bast's queue. In-process `BackgroundTasks` would be a different, non-durable feature, so it is not a fair match.
- Two numbers are recorded: the request's own latency and throughput (queueing included), and **job throughput**, measured as jobs completed per second by one worker process on each side.

**Uploads.**
- **Direct upload is the main path.** An action issues a pre-signed upload link (`storage.upload_link(...)`), the client uploads straight to Spaces/S3, and the action that uses the file receives a typed file reference that Bast checks exists and belongs to the caller's organization. This keeps large import files out of the app's memory, so the storage module issues upload links as well as download links.
- **Small uploads through the app** are also accepted: REST takes multipart, and GraphQL follows the multipart request convention. These are capped by a size limit in `config/storage.py`, 10 MB by default.

### 11. What changes in 0001

- Its always-on guarantees (auth, organizations, audit) become **"when the module is on"**. With each module on, 0001's guarantees and tests stand unchanged.
- The anti-goal "an action that mutates data without an audit entry" now reads "…when `audit` is on".
- `BAST_*` settings, `BAST_SECRET_KEY` and the `bast makemigrations / migrate` command names are replaced as above.
- 0001's status becomes "Accepted, partly superseded by 0002".

## Phases

Each phase gets its own implementation plan and ends usable.

1. **Kernel and tooling:** kernel/module split (including no-database mode), settings (`.env`, `config/`), `panther` CLI, benchmark ladder rungs 1–5 with the parity FastAPI apps.
2. **Background work:** job engine and scheduler, durable events, mail (named mailers, Mailgun, Resend, SES, failover, public transport interface and provider packages), storage (local, S3-compatible), ladder rung 6.
3. **On top of jobs:** notifications (email, in-app), reports (data, files, schedules), `create:*` templates for both.

## Claude's calls (owner may override)

- Jobs are actions and go through the pipeline; jobs are at-least-once.
- Queue-after-commit with logging (no outbox yet).
- Failed jobs parked, re-run from the CLI; Valkey compatibility.
- Mailgun/Resend/SES over HTTP, not SDKs (SES signing may reuse the S3 client library's signer); `failover` mailer included; `memory` mailer for tests; provider packages via entry points.
- An existing async S3 client library for storage (S3 request signing is not worth owning).
- Polling for in-app notifications; per-user preferences deferred.
- Excel and PDF as optional extras.
- `bast` kept as a CLI alias for one release; `BAST_*` names removed outright (pre-release).
- Benchmark runs in CI with a regression tolerance; hand-tuned FastAPI kept as a stretch line.

## Left to the builder

- Exact public API names (job dispatch, progress, report and notification classes) within the shapes above.
- Redis data structures for the queue, delays, parking and locks; visibility timeout and retry defaults.
- The S3 client library and the PDF/Excel libraries (maintained, async-friendly where possible).
- `panther new` project layout and file templates.
- The benchmark regression tolerance and CI runner setup.
- The polling interval recommended in docs.

## Verification

- **Modules:** a project with no features starts and serves an action with no database configured; each module's dependency and settings checks stop startup with a named message; a module that is off adds no middleware, queries or tables (asserted).
- **0001 regression:** with database + auth + organizations + audit on, the existing Core suite passes unchanged.
- **Settings:** `.env` loaded, environment overrides it, per-module required settings enforced.
- **CLI:** every `panther` command tested; `bast` alias works.
- **Jobs:** queued after commit only; rollback queues nothing; crash mid-job re-delivers; retries and backoff; time limit; parking and re-run; progress readable over both doors; two schedulers fire a schedule once; durable event handler survives a worker restart.
- **Mail:** each transport against a fake; Mailgun, Resend and SES against sandboxes; the transport test suite passes for every built-in and for a sample custom transport; a transport registered by an installed package is usable by name; switching the default provider changes no application code; failover order; retry as job.
- **Storage:** local and S3-compatible (MinIO in CI); expiring links expire; per-org scoping.
- **Notifications:** both channels; in-app list, unread count, mark read via REST and GraphQL; organization isolation.
- **Reports:** dashboard data through both doors with policy scoping; CSV/Excel/PDF export job with progress and notification; scheduled report delivered.
- **Performance:** the ladder's six rungs recorded against parity FastAPI apps; Bast ahead on RPS and p99 at every rung before the 2.0 release.
