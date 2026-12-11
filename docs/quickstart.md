# Quickstart

Ten minutes from a checkout to a running multi-tenant API: REST and GraphQL, auth, policies and
audit included. Every command below was run, in order, from a fresh virtual environment, and its
output checked. You need Python 3.12+ and `curl`; `jq` is used to pick values out of responses.

The app is the reference shop in [`examples/shop`](https://github.com/moluwole/Bast/tree/main/examples/shop): customers, orders, an
approval step and a checkout. Its README explains the model, roles and policies in full.

Bast 2 is `2.0.0.dev0` and not on PyPI yet, so install it from a checkout of the repository's
default branch. (Until 2.0 is released, its code lives on the integration branch: if the default
branch does not have it yet, check that branch out after cloning.)

## 1. Install

```sh
git clone https://github.com/moluwole/Bast.git
cd Bast
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[sqlite,auth,mcp]"   # kernel + the SQLite driver + the auth and MCP packages
panther --help
```

```text
Usage: panther [OPTIONS] COMMAND [ARGS]...

  Panther: migrations, keys, roles and the development server.

Options:
  --app TEXT  The app as module:attr (or set APP_MODULE).  [default: app:app]
  --help      Show this message and exit.

Commands:
  create:action           Write actions/<name>.py with an action class...
  create:mailer           Write mailers/<name>.py (a mail transport) and...
  create:model            Write models/<name>.py with a model class NAME.
  create:policy           Write policies/<name>.py with the policy for...
  generate:key            Write a new random APP_KEY into ./.env.
  jobs:failed             List the parked jobs: id, name, state, error,...
  jobs:retry              Queue the parked job JOB_ID again, its attempts...
  migration:create        Write a migration for the changes in your models.
  migration:reset         Undo every migration (drops the tables they...
  migration:rollback      Undo the latest migration.
  migration:run           Apply migrations to the database.
  new                     Create a project directory NAME with no...
  organizations:backfill  Write the migration that moves existing rows...
  run                     Serve the app with Granian.
  scheduler               Queue the recurring jobs of config/schedule.py...
  users:grant             Give the user EMAIL the role ROLE (app-wide, or...
  worker                  Run queued jobs until SIGTERM or SIGINT...
```

(`bast` is a deprecated alias of `panther`.) Bast's base install is only the kernel; each feature
brings its own packages, so you install just the extras you use. Here: `sqlite` (the database
feature and its driver), `auth` and `mcp` (the shop turns the tool door on).

With [uv](https://docs.astral.sh/uv/) you can skip the venv step; `uv venv` creates `.venv`, and `uv pip install` is a drop-in for `pip install`:

```sh
uv venv && . .venv/bin/activate
uv pip install -e ".[sqlite,auth,mcp]"
```

## 2. Start a project from the shop

`panther new` creates a project directory with no features switched on and a fresh `APP_KEY` in
its `.env`. Copy the shop into it. The shop is an ordinary Python package, so this is also how you
would lay out an app of your own.

```sh
cd ..                      # out of the Bast checkout
panther new myshop
cd myshop
cp -r ../Bast/examples/shop ./shop
```

```text
Created myshop/ with a new APP_KEY in myshop/.env
Next: cd myshop && panther run   (features are chosen in config/app.py)
```

Every module is off until it is listed in `features`. The shop carries its own list in
`shop/config/app.py` (a project of your own puts it in its `config/app.py`):

```python
features = ["database", "auth", "organizations", "audit", "jobs", "mail", "storage", "mcp", "realtime"]
```

The `database` feature needs `DATABASE_URL`. A SQLite file keeps the quickstart free of setup; use
a server database for anything real: PostgreSQL, MySQL, MariaDB or SQL Server, each with its own
extra and URL:

| Database | Install | `DATABASE_URL` |
|---|---|---|
| SQLite (this quickstart) | `pip install "Bast[sqlite,auth,mcp]"` | `sqlite+aiosqlite:///shop.db` |
| PostgreSQL | `pip install "Bast[postgres,auth,mcp]"` | `postgresql+asyncpg://user:pass@host/db` |
| MySQL | `pip install "Bast[mysql,auth,mcp]"` | `mysql+asyncmy://user:pass@host/db` |
| MariaDB | `pip install "Bast[mysql,auth,mcp]"` | `mariadb+asyncmy://user:pass@host/db` |
| SQL Server | `pip install "Bast[mssql,auth,mcp]"`, plus Microsoft's ODBC Driver 18 | `mssql+aioodbc://user:pass@host:1433/db?driver=ODBC+Driver+18+for+SQL+Server` (add `&TrustServerCertificate=yes` for a local container only) |

The shop needs `auth` and `mcp` as well as the database's extra. Per database, while you follow along:

- **MySQL, MariaDB (and Oracle):** `panther migration:run` first prints a warning that the database
  commits each DDL statement, so a migration that fails part-way cannot be rolled back. It is expected.
- **SQL Server:** the database needs `READ_COMMITTED_SNAPSHOT ON`; `panther run` stops at start-up with
  the command to run if it is off (see [Database](features/database.md#database-notes)).

The full table, and what each database needs, is in [Database](features/database.md). `panther new` already put `APP_KEY` in `.env` (it signs
access tokens and must be at least 32 bytes; Bast refuses to start without it, and `panther
generate:key` writes a new one). Add the database to the same file; real environment variables
override it.

```sh
echo 'DATABASE_URL=sqlite+aiosqlite:///shop.db' >> .env
echo 'QUEUE_DRIVER=memory' >> .env
echo 'REALTIME_BROKER=memory' >> .env
```

The shop also lists `jobs`, which queues its customer import. `QUEUE_DRIVER=memory` keeps the queue
in the server process, so the quickstart needs no Redis. Nothing runs memory-queued jobs, so do not
call `/api/customers/import` here: its job would stay `queued` for ever. To see the import
complete, follow [the shop README](https://github.com/moluwole/Bast/blob/main/examples/shop/README.md#background-jobs) (Redis and
`panther worker`).

It lists `realtime` too, the WebSocket door at `/realtime` ([Realtime](features/realtime.md)).
`REALTIME_BROKER=memory` keeps its pushes in the one server process, so it needs no Redis either.

If a feature is missing something, Bast stops at start-up and says what to add: for example
`'auth' needs 'database': add it to features in config/app.py`, or `APP_KEY must be at least 32
bytes long`. [Features](features/index.md) lists each feature's requirements.

## 3. Create the database and run

```sh
export APP_MODULE=shop.app:app    # the app to serve; the default is app:app
panther migration:create -m initial
panther migration:run
panther run
```

```text
Generating .../migrations/versions/20261203_f9b97e4d09b1_initial.py ...  done
Created migrations/versions/20261203_f9b97e4d09b1_initial.py
Migrated to head
APP_URL is still the default (http://127.0.0.1:8000): the links of local disk 'local' point there. Set APP_URL to where the app is reached
GraphiQL playground: http://127.0.0.1:8000/graphql
[INFO] Starting granian (main PID: 41502)
[INFO] Listening at: http://127.0.0.1:8000
[INFO] Spawning worker-1 with PID: 41505
APP_URL is still the default (http://127.0.0.1:8000): the links of local disk 'local' point there. Set APP_URL to where the app is reached
[INFO] Started worker-1
```

The `APP_URL` line is a warning, not an error: the shop's `storage` feature builds file links on that
address. It is printed by each process that loads the app, so you may see it more often than shown. On
your machine the default is right; set `APP_URL` in `.env` when the app runs anywhere else.

`migration:create` writes a migration for the difference between your models and the database;
`migration:run` applies it. Leave the server running and use a second terminal for the rest (it listens
on port 8000; `--port` changes that). In the second terminal, `cd` into `myshop` again.

Open <http://127.0.0.1:8000/graphql> in a browser for the GraphiQL playground: `panther new` set
`DEBUG=true` in `.env`, and the playground follows `DEBUG` unless `GRAPHQL_IDE` says otherwise. Keep
`DEBUG` off in production.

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

Both attempts were audited: the refused one as `denied` and the approval as `succeeded`, in the
`bast_audit_entries` table, with the door, the actor and the record (the table holds the other entries of
this walkthrough too).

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
  -d '{"query":"mutation { checkout(customerId: 1, items: [{sku: \"COFFEE\", quantity: 2, unitPrice: \"3.00\"}]) { id total status } }"}'
```

```json
{"data":{"checkout":{"id":2,"total":"6.00","status":"pending"}}}
```

Listing is paginated: `GET /api/orders?first=25` returns `{"items": [...], "next_cursor": ...}`
(default 25, at most 100).

## Next

- [Your project](project-structure.md): what `panther new` wrote, file by file, and the start of the
  Building an app guide (configuration, models, actions, policies).
- [Features](features/index.md): the features you can switch on, what each needs and gives.
- [`examples/shop/README.md`](https://github.com/moluwole/Bast/blob/main/examples/shop/README.md): the model, roles, policies, actions and audit.
- [`bench/RESULTS.md`](https://github.com/moluwole/Bast/blob/main/bench/RESULTS.md): a first performance baseline.
