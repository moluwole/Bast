# The reference shop

A small multi-tenant shop: customers, orders with lines, an approval step and a checkout. It is
Bast Core's reference app: every guarantee Core makes (tenancy, policies, scopes, audit, events)
is exercised through it, end to end, over both REST and GraphQL (`tests/e2e/test_shop.py`).

```
examples/shop/
  models.py    Customer, Order, OrderItem
  policies.py  who may do what, and what a clerk can see
  actions.py   ApproveOrder, Checkout
  app.py       app = create_app()  (and the create_app factory)
```

## Run it

```sh
export BAST_DATABASE_URL=sqlite+aiosqlite:///shop.db
export BAST_SECRET_KEY=change-me-to-at-least-32-random-bytes
bast --app examples.shop.app:app makemigrations
bast --app examples.shop.app:app migrate
bast --app examples.shop.app:app run
```

`examples.shop.app:create_app` works wherever `:app` does (the CLI builds the app by calling it).

## The model

| Model       | Fields                                                                 | Exposed                         |
|-------------|------------------------------------------------------------------------|---------------------------------|
| `Customer`  | `name`, `email`                                                        | list, get, create               |
| `Order`     | `customer` (belongs-to), `total`, `status` (`pending`/`approved`/`rejected`, default `pending`), `items` (has-many `OrderItem`) | list, get, create, update |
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
| `orders.get`       | `get_order`                      | owner, admin, manager, clerk                        |
| `orders.create`    | `create_order`, `checkout`       | owner, admin, manager, clerk                        |
| `orders.update`    | `update_order`                   | owner, admin (a raw edit of any field, status too)  |
| `orders.approve`   | `approve_order`                  | manager, and only while the order is `pending`      |

**Scope:** a clerk (who holds no other managing role) sees only orders with `total < 1000`, in
lists and everywhere else: a larger order is `not_found` for them, so they cannot read or act on
it either.

`checkout` and `create_order` share `orders.create`. `create_order` is the raw CRUD create (an
import, a correction); `checkout` is how orders are normally placed, with the total computed from
the lines. Because it is a raw create it accepts any `total` and `status` (even `approved`):
narrow `orders.create` or drop `create` from `Order.Meta.expose` if that is too much trust.

## Actions

| Action         | REST                                   | GraphQL                                         |
|----------------|----------------------------------------|-------------------------------------------------|
| `ApproveOrder` | `POST /api/orders/{id}/approve`        | `approveOrder(orderId: Int!): Order`            |
| `Checkout`     | `POST /api/checkout`                   | `checkout(customerId: Int!, items: [JSON!]!): Order` |

`Checkout` takes a customer and 1 to 100 lines (`{"sku": "TEA", "quantity": 3, "unit_price":
"4.50"}`; quantity above 0, price at least 0 with two decimals). In one transaction it creates the
order and its lines, sets the total to the sum of `quantity * unit_price`, and emits
`order.created`, delivered to `@on("order.created")` handlers after the commit. `ApproveOrder`
sets the status to `approved` and emits `order.approved`.

The generated CRUD routes are `GET/POST /api/customers`, `GET /api/customers/{id}`,
`GET/POST /api/orders`, `GET/PATCH /api/orders/{id}`; in GraphQL `customers`, `customer`,
`orders`, `order`, `createCustomer`, `createOrder`, `updateOrder`. `order { customer { ... } }`
loads the customer through the same organization scope and policies as a top-level query.

## Audit

Every mutating call (create, update, approve, checkout, and the auth actions) writes exactly one
`AuditEntry`, whether it succeeded, was denied or failed, recording the door (`via`: `rest` or
`graphql`) and the actor type (`user`, or `api_key` for a machine). For an action, `record_id` is
its first record parameter: the order for `approve_order`, the customer for `checkout`. Reads are
not audited. Invalid input and ids that are not found (including other organizations' ids) are
refused before anything runs, so they leave no entry.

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
curl -s localhost:8000/graphql -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' \
  -d '{"query": "{ orders { items { id total status customer { name } } } }"}'
```
