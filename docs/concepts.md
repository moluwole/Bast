# Concepts

What a Bast app is made of, shown on the reference shop. Each feature has its own section in
[Features](features/index.md); the [quickstart](quickstart.md) runs the shop end to end.

## Define once

This is the whole reference shop ([`examples/shop`](https://github.com/moluwole/Bast/tree/main/examples/shop)): data, rules and one custom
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

<!-- skip: next "needs the shop project (examples/shop)" -->
```python
# shop/app.py (which features are on comes from config/app.py, next section)
from bast import Bast

# config_package says where this app's config/ lives: here, inside the shop package. A project
# with config/ at its top level leaves it out and uses Bast(modules=[...]), as the notes app does.
app = Bast(
    modules=["shop.models", "shop.policies", "shop.actions"],
    config_package="shop.config",
)
```

The real file is [`examples/shop/app.py`](https://github.com/moluwole/Bast/blob/main/examples/shop/app.py).
It wraps the same call in a `create_app()` function, so tests and scripts can build an app from
explicit settings.

From that, with no further code:

- REST: `GET/POST /api/orders`, `GET/PATCH /api/orders/{id}`, `POST /api/orders/{id}/approve`, the
  same for customers; and GraphQL at `POST /graphql` (`orders`, `order { customer { name } }`,
  `createOrder`, `approveOrder(orderId: ...)`).
- Every request acts as one user (or API key) inside one organization; another organization's
  records are `not_found`, never `forbidden`.
- The same policies and scopes apply through every door.
- One transaction per action, one audit entry per mutating call (succeeded, denied, failed or unknown),
  and events delivered after the commit.
- Built-in accounts: register, login with rotating refresh tokens, invitations, API keys.
- `panther migration:create`, `panther migration:run` and `panther run` (Granian) from the command line.

That list is the shop with every feature switched on (the jobs feature is in [Features](features/jobs.md)). Each of those pieces is optional.

Each building block has its own guide: [Models](models.md) (and in depth, [Models and data](orm/index.md)), [Actions](actions.md) and
[Policies](policies.md).

## Features are opt-in

Bast is a small kernel (actions, policies, the pipeline, REST and GraphQL, events) plus feature
modules, **all off by default**. You switch on the ones a project needs in `config/app.py`:

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "jobs", "mail", "storage", "mcp", "rate_limits", "cache", "reports", "ai", "search"]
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
| `notifications` | tell users that something happened, by mail and in an in-app list their client polls | `database`, `auth`; a notification that sends mail needs `mail` |
| `mcp` | the actions you mark as tools, served to AI clients at `/mcp` under the caller's own rights | `Bast[mcp]` |
| `rate_limits` | limits on how often an action may be called, refused with a 429; login and registration are limited out of the box | `RATE_LIMIT_STORE=redis` (the default) needs `REDIS_URL` and `Bast[rate-limits]`; `memory` needs nothing |
| `cache` | a cache scoped to the organization, tag invalidation, cached read actions, `ETag` and `304` on REST reads | `CACHE_STORE=redis` (the default) needs `REDIS_URL` and `Bast[cache]`; `memory` needs nothing |
| `reports` | dashboard data: report classes that answer with rows or series, grouped counts and sums with `aggregate()` | `database` |
| `ai` | named models from `config/ai.py`, each behind a provider's driver | `config/ai.py`; a driver for its provider (from a package, until the built-in ones ship) |
| `search` | full-text search of the models that declare what to search, on the app's own database | `database` |

With no features Bast is a plain action server: no database, nobody signed in. A feature that is
off costs nothing (it is not even imported). A feature that is missing something it needs stops
the app at start-up with a message naming the fix, never at the first request. Settings are plain
environment variables (`DATABASE_URL`, `APP_KEY`, ...) read from the environment and a `.env` file.
Each feature, its settings and the `panther` commands are in [Features](features/index.md); how features and
settings fit together is in [Configuration](configuration.md).

(Snippets are abridged from the real files in [`examples/shop`](https://github.com/moluwole/Bast/tree/main/examples/shop), which also hold
the role table and the checkout action.)

## Outside actions: `bast.context`

Scripts, seeds, event handlers and tests use the database (the `database` feature) through an
explicit context: who is acting, in which organization. There is no unscoped way around it, and it is audited too: a
context that writes anything records one audit entry when it ends, named by its `label`
(succeeded on commit, failed with the error's class name on rollback, unknown when a
[cancelled commit](features/database.md#cancelled-during-the-commit) got no answer). A context that only reads
records nothing.

```python
import bast
from shop.models import Customer

async with bast.context(org=1, actor=bast.system("seed"), label="seed"):
    await Customer(name="Ada", email="ada@example.com").save()
```

Secrets stay in the database: mark a field `field(hidden=True)` and it is never in any output
(REST, GraphQL) and cannot be used as a list filter. It is also read-only, so the generated create
and update refuse it. The built-in password, API key and token hashes are hidden.
