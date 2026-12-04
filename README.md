# Bast

Bast 2 is an async Python framework. You define your models, actions and policies once, and Bast
serves them as a REST API and a GraphQL API through one pipeline (an AI tool surface for agents
is coming). Tenancy, authentication, authorization, audit and events are part of that pipeline, so
every door enforces the same rules without you wiring them up again.

**Status:** `2.0.0.dev0`, under active development. The 1.x series is tagged `v1-final`.

## Define once

This is the whole reference shop ([`examples/shop`](examples/shop)): data, rules and one custom
action. The next section shows what that gives you.

```python
# models.py
from decimal import Decimal
from typing import Literal
from bast import HasMany, Model, field

class Customer(Model):
    name: str
    email: str

    class Meta:
        expose = ["list", "get", "create"]

class Order(Model):
    customer: Customer
    customer_id: int
    organization_id: int
    total: Decimal
    # read-only: never client input; only actions change the status
    status: Literal["pending", "approved", "rejected"] = field(read_only=True, default="pending")
    items: HasMany["OrderItem"]

    class Meta:
        expose = ["list", "get", "create", "update"]
```

```python
# policies.py (abridged: the full file also covers customers, creating and updating orders)
from bast import Actor, Query, policy, scope
from .models import Order

STAFF = ("owner", "admin", "manager", "clerk")

def is_staff(actor: Actor, record=None) -> bool:
    return any(actor.has_role(role) for role in STAFF)

policy("orders.list")(is_staff)

@policy("orders.approve")
def can_approve(actor: Actor, order: Order | None) -> bool:
    """Managers approve orders that are still pending."""
    return actor.has_role("manager") and order is not None and order.status == "pending"

@scope(Order)
def clerks_see_small_orders(actor: Actor, query: Query[Order]) -> Query[Order]:
    """A clerk sees (lists, reads, acts on) only orders below 1000."""
    if actor.has_role("clerk") and not any(actor.has_role(r) for r in ("owner", "admin", "manager")):
        return query.where(total__lt=1000)
    return query
```

```python
# actions.py
from bast import Action, Context
from .models import Order

class ApproveOrder(Action):
    """Approve a pending order."""

    policy = "orders.approve"

    async def handle(self, ctx: Context, order: Order) -> Order:
        order.status = "approved"
        await order.save()
        ctx.emit("order.approved", order)
        return order
```

```python
# app.py (which features are on comes from config/app.py, next section)
from bast import Bast

app = Bast(modules=["shop.models", "shop.policies", "shop.actions"])
```

From that, with no further code:

- REST: `GET/POST /api/orders`, `GET/PATCH /api/orders/{id}`, `POST /api/orders/{id}/approve`, the
  same for customers; and GraphQL at `POST /graphql` (`orders`, `order { customer { name } }`,
  `createOrder`, `approveOrder(orderId: ...)`).
- Every request acts as one user (or API key) inside one organization; another organization's
  records are `not_found`, never `forbidden`.
- The same policies and scopes apply through every door.
- One transaction per action, one audit entry per mutating call (succeeded, denied or failed),
  and events delivered after the commit.
- Built-in accounts: register, login with rotating refresh tokens, invitations, API keys.
- `panther migration:create`, `panther migration:run` and `panther run` (Granian) from the command line.

That list is the shop with every feature switched on (the jobs feature is shown below). Each of those pieces is optional.

## Features are opt-in

Bast is a small kernel (actions, policies, the pipeline, REST and GraphQL, events) plus feature
modules, **all off by default**. You switch on the ones a project needs in `config/app.py`:

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "jobs", "mail", "storage"]
```

| Feature | Gives you | Needs |
|---|---|---|
| `database` | models, queries, migrations, a transaction per action, on PostgreSQL, MySQL/MariaDB, SQL Server or SQLite (others best-effort) | `DATABASE_URL`, `Bast[database]` and a driver (`Bast[postgres]`, `Bast[mysql]`, `Bast[mssql]` or `Bast[sqlite]`) |
| `auth` | users, login, API keys, roles | `database`, `APP_KEY` (32+ bytes), `Bast[auth]` |
| `organizations` | tenancy: every record and role belongs to an organization | `auth` |
| `audit` | one audit entry per mutating action | `database` |
| `jobs` | background jobs: queue an action, run it in a worker, read its progress, run it on a schedule | `QUEUE_DRIVER=redis` (the default) needs `REDIS_URL` and `Bast[jobs]`; `memory` needs nothing |
| `mail` | outgoing mail through named mailers (console, SMTP, Mailgun, Resend, SES, failover, or your own transport), retried as jobs on the `mail` queue | nothing for the console mailer; a from address and the mailer's credentials to deliver (`MAIL_MAILER`, `MAIL_FROM_ADDRESS`) |
| `storage` | files on named disks (local, or S3, DigitalOcean Spaces, R2, MinIO) with expiring download and upload links, kept apart per organization | `APP_KEY` (32+ bytes) for the local disk; `Bast[s3]` for S3-compatible disks |

With no features Bast is a plain action server: no database, nobody signed in. A feature that is
off costs nothing (it is not even imported). A feature that is missing something it needs stops
the app at start-up with a message naming the fix, never at the first request. Settings are plain
environment variables (`DATABASE_URL`, `APP_KEY`, ...) read from the environment and a `.env` file.
Each feature, its settings and the `panther` commands are in [`docs/modules.md`](docs/modules.md).

(Snippets are abridged from the real files in [`examples/shop`](examples/shop), which also hold
the role table and the checkout action.)

## Background jobs

With the `jobs` feature, an action can hand slow work to a worker and answer at once. The job is
checked and queued as the person who asked, and runs later with their rights:

```python
class ImportCustomers(Job):
    policy = "customers.import"
    timeout = 600

    async def handle(self, ctx: Context, customers: list[NewCustomer]) -> None:
        for done, new in enumerate(customers, start=1):
            await Customer(name=new.name, email=new.email).save()
            await ctx.progress(done, len(customers))

job_id = await ImportCustomers.dispatch(customers=rows)   # inside an action
```

Run `panther worker` to run the queue, and ask `POST /api/jobs/status` (or the GraphQL query
`jobStatus`) how far a job has got. Failed jobs are parked: `panther jobs:failed` lists them and
`panther jobs:retry JOB_ID` queues one again. Retries, backoff, time limits and signed jobs are in
[`docs/modules.md`](docs/modules.md#jobs).

Recurring jobs go in `config/schedule.py` (`Schedule("weekly-sales", SendWeeklySales, weekly("mon", "07:00"))`)
and `panther scheduler` queues them, each fire at most once even with several schedulers running.

## File storage

With the `storage` feature, an action puts and reads files on a named disk, and hands a client a link
that works for a few minutes. Inside an organization, a disk sees only that organization's files:

```python
from bast.storage import disk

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

The `local` disk needs only an `APP_KEY`; `STORAGE_DISK=spaces` (or a disk in `config/storage.py`)
uses DigitalOcean Spaces or any S3-compatible service. Disks, links, lifetimes and what to watch
out for are in [`docs/modules.md`](docs/modules.md#storage).

## Outside actions: `bast.context`

Scripts, seeds, event handlers and tests use the database (the `database` feature) through an
explicit context: who is acting, in which organization. There is no unscoped way around it, and it is audited too: a
context that writes anything records one audit entry when it ends, named by its `label`
(succeeded on commit, failed with the error's class name on rollback). A context that only reads
records nothing.

```python
import bast
from shop.models import Customer

async with bast.context(org=1, actor=bast.system("seed"), label="seed"):
    await Customer(name="Ada", email="ada@example.com").save()
```

Secrets stay in the database: mark a field `field(hidden=True)` and it is never in any output
(REST, GraphQL) and cannot be used as a list filter. The built-in password, API key and token
hashes are hidden.

## Try it

The [quickstart](docs/quickstart.md) installs Bast, starts a project with `panther new`, runs the
shop on SQLite and walks through register, create, checkout, approve (denied, then allowed) and a
GraphQL query with `curl`.

## Where to read more

- [`docs/quickstart.md`](docs/quickstart.md): install, run and call the shop.
- [`docs/modules.md`](docs/modules.md): the features (jobs and workers included), what each needs and gives, and the `panther` commands.
- [`examples/shop`](examples/shop): the reference app, with its own README (model, roles, policies, audit).
- [`design/`](design/): the design documents: what Core guarantees and why.
- [`bench/RESULTS.md`](bench/RESULTS.md): a first performance baseline against FastAPI, with how it was measured.

## Known limitations

Bast 2 is a first release. Know these before you depend on it:

- Seven features exist (`database`, `auth`, `organizations`, `audit`, `jobs`, `mail`, `storage`).
  Notifications and reports are planned, not built.
- Storage links are secrets that access logs record, and local upload links can be reused until they
  expire: see [`docs/modules.md`](docs/modules.md#storage).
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
- GraphQL inputs that are lists of objects (such as a checkout's `items`) are untyped JSON; they
  are validated by the action, but the schema does not describe their shape.
- Mail is sent through named mailers (`config/mail.py`, `MAIL_MAILER`). Without the `jobs` feature it is
  sent in the request after the commit: a slow provider shows up as request latency, and a failed
  send is logged, not raised. With `jobs` it is queued on the `mail` queue (which `panther worker`
  serves by default) and retried; the queued message is encrypted with a key from `APP_KEY` (which
  `mail` with `jobs` therefore requires), and mail jobs are not audited. A queued message's attachments are capped at 10 MiB. See
  [`docs/modules.md`](docs/modules.md#mail).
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
  [`docs/modules.md`](docs/modules.md#recurring-jobs)); the hosts running `panther scheduler` must
  keep their clocks within two hours of each other.
- There is no rate limiting and no CORS handling; put them in front (a proxy) or add them
  yourself.
- Four databases are tested on every change: PostgreSQL, MySQL/MariaDB, SQL Server and SQLite. Oracle,
  CockroachDB and other SQLAlchemy async databases are best-effort: nothing tests them. SQLite is for
  development and tests (a single writer); use a server database in production. String equality, trailing
  spaces and sort order follow each database's own rules in a few places, DDL is not transactional on
  MySQL, MariaDB and Oracle, and an existing database needs a few hand steps to move to this release:
  see [`docs/modules.md`](docs/modules.md#database).

## History

Bast started in 2018 as a Laravel-inspired Python framework built on Tornado and Orator, with the `panther` CLI. Bast 2 is a rewrite. The last 1.x release is preserved at the [`v1-final`](https://github.com/moluwole/Bast/tree/v1-final) tag.

Thanks to Bast 1.x's contributors: abiodun_solomon (the migration generator), eltNEG and Wisdom Anthony.

## License

MIT. See [LICENSE](LICENSE). To contribute, read [CONTRIBUTING.md](CONTRIBUTING.md).
