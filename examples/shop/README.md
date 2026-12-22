# The reference shop

A small multi-tenant shop: customers, orders with lines, an approval step and a checkout. It is
Bast's reference app, with every feature switched on (jobs and storage included): every guarantee Bast makes (tenancy, policies, scopes, audit, events)
is exercised through it, end to end, over both REST and GraphQL (`tests/e2e/test_shop.py`).

```
examples/shop/
  models.py    Customer, Order, OrderItem
  policies.py  who may do what, and what a clerk can see
  actions.py   ApproveOrder, Checkout, OrderInvoiceLink, QueueCustomerImport and the ImportCustomers and CountPendingOrders jobs
  app.py       app = create_app()  (and the create_app factory)
  config/app.py   features = ["database", "auth", "organizations", "audit", "jobs", "mail", "storage", "mcp", "realtime"]
  config/schedule.py   one recurring job: CountPendingOrders, hourly in each organization
  .env.example    the settings it reads
```

The shop uses all eight features (see [Features](../../docs/features/index.md)); `create_app`
reads them from this package's `config/app.py`, so it behaves the same from any working directory.
The [quickstart](../../docs/quickstart.md) runs it end to end.

## Run it

```sh
pip install -e ".[sqlite,auth,jobs,mcp]"     # from the repository root
export DATABASE_URL=sqlite+aiosqlite:///shop.db
export APP_KEY=change-me-to-at-least-32-random-bytes
export QUEUE_DRIVER=memory                # or redis with REDIS_URL: see Background jobs below
export REALTIME_BROKER=memory             # the WebSocket door, one process; redis with REDIS_URL for more
export APP_MODULE=examples.shop.app:app
export APP_ENV=local                      # your machine: skips the sign-in protections check deployments get
panther migration:create -m initial
panther migration:run
panther run
```

(Or copy `.env.example` to `.env`, add `APP_ENV=local` to it, and run `panther generate:key`.)

`examples.shop.app:create_app` works wherever `:app` does (the CLI builds the app by calling it).

## The model

| Model       | Fields                                                                 | Exposed                         |
|-------------|------------------------------------------------------------------------|---------------------------------|
| `Customer`  | `name`, `email`                                                        | list, get, create               |
| `Order`     | `customer` (belongs-to), `total`, `status` (`pending`/`approved`/`rejected`, default `pending`, read-only), `items` (has-many `OrderItem`) | list, get, create, update |
| `OrderItem` | `order` (belongs-to), `sku`, `quantity`, `unit_price`                  | not exposed (created by `Checkout`) |

All three are tenant models: every row belongs to one organization, and every query and save is
confined to the caller's organization (the `X-Organization` header). Another organization's
record is `not_found`, never `forbidden`: its existence is not revealed.

## Roles and policies

`owner` is the role of whoever registers the organization; `admin` is Bast's other managing role.
`manager` and `clerk` are the shop's own roles: an owner or admin grants them by inviting someone
(`POST /api/auth/invitations`, `inviteMember`) or by creating an API key with that role.

| Policy             | Used by                          | Allowed                                             |
|--------------------|----------------------------------|-----------------------------------------------------|
| `customers.list`   | `list_customers`                 | owner, admin, manager, clerk                        |
| `customers.get`    | `get_customer`                   | owner, admin, manager, clerk                        |
| `customers.create` | `create_customer`                | owner, admin, manager, clerk                        |
| `orders.list`      | `list_orders`                    | owner, admin, manager, clerk                        |
| `orders.get`       | `get_order`, `order_invoice_link` | owner, admin, manager, clerk                        |
| `orders.create`    | `create_order`, `checkout`       | owner, admin, manager, clerk                        |
| `orders.update`    | `update_order`                   | owner, admin (a raw edit of customer and total)     |
| `orders.approve`   | `approve_order`                  | manager, and only while the order is `pending`      |

**Scope:** a clerk (who holds no other managing role) sees only orders with `total < 1000`, in
lists and everywhere else: a larger order is `not_found` for them, so they cannot read or act on
it either.

`checkout` and `create_order` share `orders.create`. `create_order` is the raw CRUD create (an
import, a correction); `checkout` is how orders are normally placed, with the total computed from
the lines.

**Status only changes through actions.** `Order.status` is declared
`field(read_only=True, default="pending")`: it is in every response but in no create or update
input, so no role can send it (REST answers `validation_error`; in GraphQL `createOrder` and
`updateOrder` have no `status` argument). Every order starts `pending`, and the only way to approve
one is `ApproveOrder`, guarded by `orders.approve`. Use `read_only` for any field whose changes
must go through an action and its policy; a policy sees the record, not the input, so it cannot
guard individual fields of a generated create or update.

## Actions

| Action         | REST                                   | GraphQL                                         |
|----------------|----------------------------------------|-------------------------------------------------|
| `ApproveOrder` | `POST /api/orders/{id}/approve`        | `approveOrder(orderId: Int!): Order`            |
| `Checkout`     | `POST /api/checkout`                   | `checkout(customerId: Int!, items: [CheckoutItemInput!]!): Order` |
| `OrderInvoiceLink` | `POST /api/orders/{id}/invoice-link` | query `orderInvoiceLink(orderId: Int!): JSON` (`mutates = False`) |
| `QueueCustomerImport` | `POST /api/customers/import`    | `queueCustomerImport(customers: [NewCustomerInput!]!): JSON` |
| `job_status`   | `POST /api/jobs/status`                | `jobStatus(jobId: String!): JobStatusOut`       |

`Checkout` takes a customer and 1 to 100 lines (`{"sku": "TEA", "quantity": 3, "unit_price":
"4.50"}`; quantity above 0, price at least 0 with two decimals). In one transaction it creates the
order and its lines, sets the total to the sum of `quantity * unit_price`, and emits
`order.created`, delivered to `@on("order.created")` handlers after the commit. `ApproveOrder`
sets the status to `approved` and emits `order.approved`. Over GraphQL a line is a
`CheckoutItemInput` (`unitPrice` instead of `unit_price`, sent as a string such as `"4.50"`, not a
number). A constraint failure (such as quantity 0) is a `validation_error` with the same details as
REST; a missing or unknown field or a wrong scalar type is refused by the schema as `bad_request`.

The generated CRUD routes are `GET/POST /api/customers`, `GET /api/customers/{id}`,
`GET/POST /api/orders`, `GET/PATCH /api/orders/{id}`; in GraphQL `customers`, `customer`,
`orders`, `order`, `createCustomer`, `createOrder`, `updateOrder`. `order { customer { ... } }`
loads the customer through the same organization scope and policies as a top-level query.

## Background jobs

Importing customers is the shop's example of the `jobs` feature (full reference:
[Jobs](../../docs/features/jobs.md)). `QueueCustomerImport` is a normal action: it
checks the list (1 to 500 `{"name", "email"}` objects) and the `customers.import` policy (owners
and admins), queues an `ImportCustomers` job and answers at once with `{"job_id": "..."}`. The job
is queued after the action commits, and a worker runs it later as the same person, in the same
organization, creating the customers and reporting progress after each one
(`ctx.progress(done, total, note)`). If it fails it is tried again twice (waiting 5, then 10
seconds), then parked.

To run it for real you need Redis (7 or later) and a worker. In one terminal, from the repository
root, with `DATABASE_URL`, `APP_KEY` and `APP_MODULE` set as above and the tables created:

```sh
docker run -d --rm --name bast-shop-redis -p 6379:6379 redis:7
export QUEUE_DRIVER=redis
export REDIS_URL=redis://localhost:6379/0
panther run                 # the app
```

In a second terminal (same environment variables):

```sh
panther worker              # "Worker serving default, mail (concurrency 4)"
```

In a third, with `TOKEN` and the organization from the
[quickstart walk-through](../../docs/quickstart.md) (an owner's token):

```sh
curl -s localhost:8000/api/customers/import -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' \
  -d '{"customers": [{"name": "Ada", "email": "ada@example.com"}, {"name": "Grace", "email": "grace@example.com"}]}'
# -> {"job_id": "..."}
curl -s localhost:8000/api/jobs/status -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"job_id": "<job_id>"}'
# -> {"id": "...", "name": "import_customers", "state": "succeeded", "done": 2, "total": 2, ...}
```

The worker prints `import_customers <job_id> succeeded attempts=1` when it finishes. A manager or
clerk who tries to queue an import gets `forbidden`; another member of the organization asking for
the job's status gets `not_found` (only whoever queued it, and the organization's owners and
admins, can read it). Stop the worker with Ctrl-C, and the container with
`docker stop bast-shop-redis`.

With `QUEUE_DRIVER=memory` the job is queued in the app's own process and nothing runs it (a
worker is a separate process that cannot see it): that setting is for tests, where
`bast.jobs.run_pending()` runs what is due (`tests/e2e/test_shop.py` does).

## Invoices: the storage feature

An order's invoice is a file on the default disk, at `invoices/order-<id>.pdf`. `OrderInvoiceLink`
turns it into a download link (full reference: [Storage](../../docs/features/storage.md)).
It is a normal action: the order is loaded in the caller's organization (another organization's
order is `not_found`), `orders.get` applies (so a clerk can ask only for orders below the clerk
limit), and the answer is `{"url": "...", "expires_in": 300}`. If the order has no invoice yet the
answer is `not_found` too. The call is not a mutation, but it is audited: handing out access to a
file is worth a record.

`disk()` inside the action is the organization's view of the disk, so the invoice is really stored
at `org-<id>/invoices/order-<id>.pdf` and one organization's link can never name another's file.
Nothing in the shop uploads invoices: in a real shop your billing code would write them with
`disk().put(...)`. To try the action, put one there by hand. With the app running as in "Run it"
(the default disk is `local`, files in `./storage`; `APP_URL` is where the link points), and
`TOKEN` and organization 1 from the [walk-through](../../docs/quickstart.md), for an order `1`:

```sh
mkdir -p storage/files/org-1/invoices
printf '%s' '%PDF-1.4 test invoice' > storage/files/org-1/invoices/order-1.pdf
curl -s -X POST localhost:8000/api/orders/1/invoice-link -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1"
# -> {"url": "http://127.0.0.1:8000/storage/local/org-1/invoices/order-1.pdf?expires=...&signature=...", "expires_in": 300}
curl -s "<that url>"          # the file; after five minutes, a 403
```

(A file written straight into the directory has no content type, so it downloads as an attachment.
`disk().put("invoices/order-1.pdf", data, content_type="application/pdf")` in organization 1's
context (or `disk(unscoped=True).for_organization(1).put(...)` from a script, where there is none)
stores the type, and a PDF is then shown in the browser.) Links are secrets: they carry their signature in the URL, so keep
lifetimes short and do not log them. The local disk signs them with `APP_KEY`, so set a real one.

## Mail

The shop mails password resets and invitations through the `mail` feature (full reference:
[Mail](../../docs/features/mail.md)). `config/mail.py` defines one mailer, `console`,
which is the default (`MAIL_MAILER` unset) and delivers nothing: it records each message and logs
its recipients and subject at INFO level (not shown by default: Bast sets up no log handler, and Python's default shows only warnings). To see
it, put `import logging` and `logging.basicConfig(level=logging.INFO)` at the top of
`examples/shop/app.py`, which both the app and the worker import, then restart them. The file also
holds a commented failover example (Mailgun, then SMTP) for a real shop.

With `QUEUE_DRIVER=redis` and the worker from "Background jobs" above running, a password reset
is queued as a `mail.send` job on the `mail` queue (the worker serves it by default) and the
worker prints it:

```sh
curl -s localhost:8000/api/auth/password-reset/request -H 'content-type: application/json' \
  -d '{"email": "ada@example.com"}'
# -> {"ok": true}                                  (the same answer for any address)
# worker output:  mail.send <job_id> succeeded attempts=1
# worker output:  Mail is not being delivered: the console mail transport only records messages ...   (the one warning shown by default)
```

Without the worker the job waits in Redis: nothing sends queued mail but a worker.

## Recurring jobs

`config/schedule.py` has one entry: `CountPendingOrders`, a small job that counts the orders still
waiting for approval, queued at the top of every hour in each organization (full reference:
[Scheduling](../../docs/features/scheduling.md#recurring-jobs)). `panther scheduler` queues it and a
worker runs it, as the system actor `schedule:pending-orders`.

`create_app` reads the schedule from the shop's own `config` package (`examples/shop/config`),
as it reads the features, so nothing needs to be on `PYTHONPATH`. With the Redis, environment
variables and tables from Background jobs above, and the app running, start a worker in one
terminal and the scheduler in another (same environment variables, from the repository root):

```sh
panther worker              # terminal 2 (APP_MODULE=examples.shop.app:app, as above)
panther scheduler           # terminal 3
# pending-orders 0 * * * * UTC 2026-12-04T10:00:00Z
# Scheduler serving 1 entry                      (stderr)
# queued pending-orders as job <job_id>          (at the top of each hour, once per organization)
```

The first line is the entry: name, cron, time zone and its next fire (UTC). The worker prints
`count_pending_orders <job_id> succeeded attempts=1` for each. Place an order (see the
[quickstart walk-through](../../docs/quickstart.md)), wait for the next hour, then read the job's
status as an owner of that organization:

```sh
curl -s localhost:8000/api/jobs/status -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"job_id": "<job_id from the scheduler>"}'
# -> {"id": "...", "name": "count_pending_orders", "state": "succeeded", "done": 1, "total": 1, "note": "1 orders waiting for approval", ...}
```

Nobody queued a scheduled job, so only owners and admins of its organization can read its status;
a manager or clerk gets `not_found`. A second `panther scheduler` in another terminal changes
nothing: each hour's job is queued once in each organization. Stop each process with Ctrl-C.

## Audit

Every mutating call (create, update, approve, checkout, queueing an import, every attempt of a job (via `job`), and the auth actions) writes exactly one
`AuditEntry`, whether it succeeded, was denied or failed, recording the door (`via`: `rest` or
`graphql`) and the actor type (`user`, or `api_key` for a machine). For an action, `record_id` is
its first record parameter: the order for `approve_order`, the customer for `checkout`. Reads are
not audited, except `order_invoice_link`, which opts in. Requests refused before the action runs leave no entry: input that fails validation
(a missing field, a read-only field, a bad checkout line) and ids that are not found while loading
(including other organizations' ids). A request refused once the action is running is audited:
`denied` for a policy refusal, `failed` otherwise, e.g. a `create_order` whose `customer_id` names
another organization's customer, rejected when the order is saved (`validation_error`, audited as
`failed` with error `InvalidInput`).

## A walk through

```sh
# Register: an account and its organization (you are its owner).
curl -s localhost:8000/api/auth/register -H 'content-type: application/json' \
  -d '{"email": "ada@example.com", "password": "correct horse battery", "name": "Ada", "organization_name": "Acme"}'
# -> {"access_token": "...", "refresh_token": "...", "organization_id": 1, ...}

TOKEN=<access_token>
curl -s localhost:8000/api/customers -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"name": "Grace", "email": "grace@example.com"}'
curl -s localhost:8000/api/checkout -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' \
  -d '{"customer_id": 1, "items": [{"sku": "TEA", "quantity": 3, "unit_price": "4.50"}]}'
# The same checkout over GraphQL: object inputs are typed (CheckoutItemInput), with camelCase fields.
curl -s localhost:8000/graphql -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' \
  -d '{"query": "mutation($items: [CheckoutItemInput!]!) { checkout(customerId: 1, items: $items) { id total } }", "variables": {"items": [{"sku": "TEA", "quantity": 3, "unitPrice": "4.50"}]}}'
curl -s localhost:8000/graphql -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' \
  -d '{"query": "{ orders { items { id total status customer { name } } } }"}'
```
