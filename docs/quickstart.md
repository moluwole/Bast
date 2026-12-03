# Quickstart

Ten minutes from a checkout to a running multi-tenant API: REST and GraphQL, auth, policies and
audit included. Every command below was run, in order, in a fresh directory, and its output
checked. You need Python 3.12+ and `curl`; `jq` is used to pick values out of responses.

The app is the reference shop in [`examples/shop`](../examples/shop): customers, orders, an
approval step and a checkout. Its README explains the model, roles and policies in full.

Bast 2 is `2.0.0.dev0` and not on PyPI yet, so install it from a checkout of the repository's
default branch. (Until 2.0 is released, its code lives on the integration branch: if the default
branch does not have it yet, check that branch out after cloning.)

## 1. Install

```sh
git clone https://github.com/moluwole/Bast.git
cd Bast
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[sqlite]"   # the sqlite extra brings the SQLite driver used below
panther --help
```

```text
Usage: panther [OPTIONS] COMMAND [ARGS]...

  Bast: migrations and the development server.

Commands:
  migration:create    Write a migration for the changes in your models.
  migration:run       Apply migrations to the database.
  run                 Serve the app with Granian.
  (and migration:rollback, migration:reset, generate:key, users:grant)
```

## 2. Start a project from the shop

Make a directory for your own project and copy the shop into it. It is an ordinary Python
package, so this is also how you would lay out an app of your own.

```sh
mkdir ~/myshop && cd ~/myshop
cp -r /path/to/Bast/examples/shop ./shop
```

Configure it. A SQLite file keeps the quickstart free of setup; use Postgres for anything real
(`pip install "Bast[postgres]"` and `postgresql+asyncpg://user:pass@host/db`).

```sh
export DATABASE_URL=sqlite+aiosqlite:///shop.db
export APP_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")
```

You can put the same two lines (`DATABASE_URL=...`, `APP_KEY=...`) in a `.env` file in the
project directory instead; real environment variables override it.

`APP_KEY` signs access tokens and must be at least 32 bytes; Bast refuses to start
without it.

## 3. Create the database and run

```sh
export APP_MODULE=shop.app:app
panther migration:create -m initial
panther migration:run
panther run
```

```text
Generating .../migrations/versions/20261203_25b2cdc868e8_initial.py ...  done
Created migrations/versions/20261203_25b2cdc868e8_initial.py
Migrated to head
[INFO] Starting granian (main PID: 3238)
[INFO] Listening at: http://127.0.0.1:8000
```

`migration:create` writes a migration for the difference between your models and the database;
`migration:run` applies it. Leave the server running and use a second terminal for the rest (it listens
on port 8000; `--port` changes that).

## 4. Register, and create some data over REST

Registering creates your account and your organization, and you are its owner. Everything after
that acts inside one organization, chosen by the `X-Organization` header.

```sh
H='content-type: application/json'
R=$(curl -s localhost:8000/api/auth/register -H "$H" \
  -d '{"email":"ada@example.com","password":"correct horse battery","name":"Ada","organization_name":"Acme"}')
echo $R
TOKEN=$(echo $R | jq -r .access_token); ORG=$(echo $R | jq -r .organization_id)
```

```json
{"access_token":"eyJhbGciOi...","refresh_token":"...","token_type":"bearer","organization_id":1}
```

```sh
AUTH=(-H "Authorization: Bearer $TOKEN" -H "X-Organization: $ORG" -H "$H")

curl -s localhost:8000/api/customers "${AUTH[@]}" -d '{"name":"Grace","email":"grace@example.com"}'
```

```json
{"id":1,"name":"Grace","email":"grace@example.com","organization_id":1,"created_at":"...","updated_at":"..."}
```

Place an order with the shop's `checkout` action. The total is computed from the lines.

```sh
curl -s localhost:8000/api/checkout "${AUTH[@]}" \
  -d '{"customer_id":1,"items":[{"sku":"TEA","quantity":3,"unit_price":"4.50"}]}'
```

```json
{"id":1,"customer_id":1,"total":"13.50","status":"pending","organization_id":1,"created_at":"...","updated_at":"..."}
```

## 5. A policy in action

Only a manager may approve an order. You are the owner, so you cannot:

```sh
curl -s -w ' [%{http_code}]\n' -X POST localhost:8000/api/orders/1/approve "${AUTH[@]}"
```

```text
{"error":{"code":"forbidden","message":"You are not allowed to do this","details":null}} [403]
```

Create an API key with the `manager` role (an invitation by email does the same for a person;
see the shop README), and approve with it:

```sh
KEY=$(curl -s localhost:8000/api/auth/api-keys "${AUTH[@]}" -d '{"name":"approver","role":"manager"}' | jq -r .api_key)
curl -s -w ' [%{http_code}]\n' -X POST localhost:8000/api/orders/1/approve -H "X-API-Key: $KEY"
```

```text
{"id":1,"customer_id":1,"total":"13.50","status":"approved",...} [200]
```

Both attempts were audited: one `denied` and one `succeeded` entry in the `bast_audit_entries` table,
with the door, the actor and the record.

## 6. The same thing over GraphQL

The GraphQL endpoint is `POST /graphql`, with the same headers, the same policies and the same
organization scoping:

```sh
curl -s localhost:8000/graphql "${AUTH[@]}" \
  -d '{"query":"{ orders { items { id total status customer { name } } } }"}'
```

```json
{"data":{"orders":{"items":[{"id":1,"total":"13.50","status":"approved","customer":{"name":"Grace"}}]}}}
```

```sh
curl -s localhost:8000/graphql "${AUTH[@]}" \
  -d '{"query":"mutation { checkout(customerId: 1, items: [{sku: \"COFFEE\", quantity: 2, unit_price: \"3.00\"}]) { id total status } }"}'
```

```json
{"data":{"checkout":{"id":2,"total":"6.00","status":"pending"}}}
```

Listing is paginated: `GET /api/orders?first=25` returns `{"items": [...], "next_cursor": ...}`
(default 25, at most 100).

## Next

- [`examples/shop/README.md`](../examples/shop/README.md): the model, roles, policies, actions and audit.
- [`design/`](../design/): how it fits together and why.
- [`bench/RESULTS.md`](../bench/RESULTS.md): a first performance baseline.
