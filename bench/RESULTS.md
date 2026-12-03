# Benchmark: Bast vs FastAPI on the shop

A first baseline, recorded for this release. Core sets **no performance target**; this exists so
later releases can be compared with it. The headline: **Bast is slower than the hand-written
FastAPI equivalent**, by 24 to 30% in requests per second, with p50 29 to 41% higher and p99
60 to 63% higher (numbers below; single run per app, oha/Postgres/apps on one laptop). That is the cost of the generic pipeline (request resolution, input
validation, policy and scope lookup, a Context per request, an ORM unit of work, audit and event
plumbing) against code that issues exactly the queries it needs. We have not profiled it yet.

Reproduce: `uv pip install fastapi --python .venv/bin/python` (or `pip install -e ".[postgres,bench]"`),
then `bench/run.sh` (needs Docker; about 3 minutes; removes every container it starts).

<!-- results:start -->
Run on 2026-12-03 with `bench/run.sh` (oha `-z 30s -c 64` per endpoint, each app under Granian with 1 worker).

### GET /api/orders?first=25 (10 000 orders in the organization)

| app | requests/s | p50 (ms) | p99 (ms) | status codes |
|---|---:|---:|---:|---|
| bast | 1,194 | 49.3 | 166.3 | 200: 35771 |
| fastapi | 1,699 | 34.9 | 102.0 | 200: 50897 |

### POST /api/orders/{id}/approve (random pending order out of 2 000 000)

| app | requests/s | p50 (ms) | p99 (ms) | status codes |
|---|---:|---:|---:|---|
| bast | 752 | 77.9 | 220.2 | 200: 22353, 403: 137 |
| fastapi | 995 | 60.6 | 138.0 | 200: 29568, 403: 232 |

Database state after each approve run (orders approved; audit rows by outcome):

- bast: approved 22417; denied 137; succeeded 22417
- fastapi: approved 29632; denied 232; succeeded 29632

### Versions and machine

- Machine: Apple M5, 10 cores, 16 GiB; `macOS-26.3-arm64-arm-64bit`
- Python 3.12.13; Bast 2.0.0.dev0 at commit `b68f0af (dirty)`; FastAPI 0.165.0; Starlette 1.10.0; Granian 2.8.9; SQLAlchemy 2.1.9; asyncpg 0.32.0; PyJWT 2.15.1; orjson 3.13.0
- Postgres 16.16 (Debian 16.16-1.pgdg13+1) (`postgres:16`, Docker); oha: `ghcr.io/hatoo/oha:1.17.0`; Docker 29.8.0
<!-- results:end -->


## What each side does

Both apps serve the same two endpoints from the same Postgres schema (the one `bast
makemigrations` generates for `examples/shop`, with the same indexes), the same seeded rows and
the same access token (an HS256 JWT). Each runs under Granian, 1 worker, `--interface asgi`, with
SQLAlchemy's default connection pool on asyncpg.

| | Bast (`examples/shop`) | FastAPI (`bench/fastapi_shop.py`) |
|---|---|---|
| Authentication | decode HS256 JWT; load user (active?); load the membership for `X-Organization` (403 if none) | the same three steps, written by hand with PyJWT and two queries |
| Authorization | policy `orders.list` / `orders.approve` looked up by name and run; the clerk scope | an inline role check; the clerk scope as an inline `WHERE` |
| Tenancy | `organization_id = :org` added to every query automatically | `organization_id = :org` written in each query |
| List | keyset page (`first` + 1 rows), cursor encoded, rows serialised from the model | the same query shape and cursor, rows serialised by hand with orjson |
| Approve | load the order in the org; policy (manager and `pending`); one transaction with the `UPDATE`; then one `AuditEntry` in its own transaction; emit `order.approved` after the commit | load the order in the org; the same check inline; one transaction with the `UPDATE ... RETURNING`; then one `bast_audit_entries` insert in its own transaction |
| Denied or missing | a denied approve writes a `denied` audit row (403); a missing id is 404 with no audit row | the same |
| Input handling | pydantic input model built from the action signature; error-envelope mapping | `order_id: int` path param and header parsing by FastAPI; the same error body written by hand |

What the FastAPI side does **not** do: no generic pipeline or registry lookups, no per-request
Context or contextvars, no ORM identity map or unit of work (SQLAlchemy Core rows only), no event
bus, no pydantic response validation (it writes JSON directly with orjson, as Bast does), no
GraphQL door, no `via`/actor bookkeeping beyond the audit columns it writes, and no input redaction
in the audit `inputs`. It is the fastest straightforward way we know to do the same work by
hand, and a team would normally write less of it carefully. What Bast does not do that a
production app might: no response caching, no connection pool tuning, no multi-worker setup.

## How the load is generated

- **oha 1.17.0** in a Docker container, 64 connections for 30 s per endpoint, after a 5 s warm-up
  of the list endpoint; HTTP/1.1 with keep-alive. oha reaches the apps at `host.docker.internal`
  (Docker Desktop on macOS has no `--network host`); Postgres is a Docker container published on
  a free localhost port. The apps run natively on the host. So load generator, Postgres and the
  app share one 10-core laptop, which makes absolute numbers soft; the comparison between the
  two apps, run back to back on the same data, is what to read.
- **List**: 10 000 orders in one organization, `GET /api/orders?first=25`, authenticated as a
  manager (25 rows of 7 fields come back).
- **Approve**: approve changes a pending order, and an order can only be approved once, so each
  call needs a fresh pending order. oha cannot walk ids in order, so it picks ids at random from
  a pool of **2 000 000 pending orders** (`--rand-regex-url`, ids 1 000 000 to 2 999 999) in a
  second organization; the pool is reset to all-pending, with an empty audit table, before each
  app's run. A random pick that lands on an order approved earlier in the same run is refused
  (403, `denied` audit row): that is the `403` column, 0.6 to 0.8 percent of requests, the same
  for both apps. Every other request approved a real order and wrote a real audit row; the
  database counts under the table (approved orders, audit rows by outcome) match the 200 counts
  to within the few requests in flight when oha stopped.
- Order and state: Bast always ran first and FastAPI second; the warm-up covered only the list
  endpoint, so approve starts cold for the first run, and the pool reset's UPDATE leaves dead
  tuples for the second. These effects pull in opposite directions; the numbers are a baseline,
  not a verdict.
- One run per app, so there is no error bar. Differences of a few percent are noise; the gaps
  here are well beyond that (the 3-second smoke run before the real one gave the same ordering
  and ratios within 7%).

## Reading the numbers

Bast gives up 30% (list) and 24% (approve) of the FastAPI app's throughput, and adds 14 to 17 ms
at p50 and 64 to 82 ms at p99 under 64 concurrent connections on one worker. The shape is the same
on both endpoints, which suggests per-request framework overhead rather than any one query, but
we did not profile, so that is a guess. Where the time goes is the first question for the next
performance task; nothing here has been tuned.

The Bast commit is `b68f0af` plus uncommitted edits to `README.md` and `pyproject.toml` only
(the `dirty` mark); `src/` is identical at 0596829 (`git diff b68f0af 0596829 -- src/` is empty).
