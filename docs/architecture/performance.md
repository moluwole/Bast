# Performance

This page says what Bast's benchmark measures, the numbers with the conditions they were measured under,
and where the costs are. It makes no claim beyond those measurements. If a number is not here, Bast has
not measured it.

Source: [`bench/`](https://github.com/moluwole/Bast/tree/main/bench). The full record, with raw numbers, is
[`bench/RESULTS.md`](https://github.com/moluwole/Bast/blob/main/bench/RESULTS.md).

## What is measured

The benchmark is a **ladder**: seven rungs of one shop, each switching on one more Bast feature. At each
rung a parity FastAPI app, written the way a typical team writes it (Pydantic models, an async SQLAlchemy
session per request, `Depends` for auth, its own tenancy filters and audit insert), answers the same
requests. A test
([`tests/bench/test_ladder_parity.py`](https://github.com/moluwole/Bast/blob/main/tests/bench/test_ladder_parity.py))
checks that both apps return the same status and body and leave the same rows behind.

| Rung | Bast features | Endpoints |
|---|---|---|
| 1 | none | `POST /api/quote` |
| 2 | database | `GET /api/orders?first=25`, `POST /api/orders/{id}/approve` (public) |
| 3 | + auth | the same, bearer token, a global role approves |
| 4 | + organizations | the same, with `X-Organization` and membership roles |
| 5 | + audit | the same, with an audit row and an event |
| 6 | + jobs | the same, and the approve also queues a `notify_customer` job |
| 7 | rung 5's + views | `GET /orders`, a signed-in HTML page (session cookie, Jinja2 template); not yet measured |

The code is in [`bench/ladder`](https://github.com/moluwole/Bast/tree/main/bench/ladder). The run command
is `python -m bench.ladder.run --runs 3 --duration 15 --connections 64` (it needs Docker). `--rungs 6` runs rung 6 alone and `--jobs N` sets how many approve requests fill the queue for each job measurement (10 000 by default); the jobs queued are the 2xx subset, about 0.3% fewer. `--job-concurrency 1` or `4` measures rung 6's jobs at one worker concurrency, and `--jobs-only` (with `--rungs 6`) leaves out its requests; CI uses them to run rung 6 as two shards, and `python -m bench.ladder.report merge` joins the shards' JSON into one run.

**The cache rung.** `python -m bench.ladder.run --cache` is a seventh measurement outside the ladder: Bast against
Bast, not FastAPI. It runs rung 4's authenticated, organization-scoped `GET /api/orders?first=25` and
`GET /api/orders/{id}` with `Meta.cached` off, on with the memory store, and on with Redis (the `cache` feature is on
in all three). It writes its own JSON and its own block of `bench/RESULTS.md`, and the CI gate does not read it.

### Conditions

- **PostgreSQL 16 with asyncpg, only.** The ladder's tests run on PostgreSQL and SQLite and are skipped on
  MySQL, MariaDB and SQL Server. **Nothing here says how fast Bast is on any other database.**
- Docker Desktop's Linux VM on a laptop (10 CPUs, 10.7 GiB): the load generator (`oha`), PostgreSQL and the
  app share the VM's CPUs. Absolute numbers are that VM's. The comparison between the two apps, run on
  the same data in the same VM, is the point.
- Each app runs under Granian with **one worker**. 64 connections, 15 seconds per endpoint, after a
  5-second warm-up. Each figure is the median of three runs (five at rung 6), and the order of the apps rotates between
  runs.
- Runs in the VM vary by about 20% (its vCPUs land on faster or slower cores). Differences of a few
  percent are noise.

## What the measurements changed

The headline "Results" table at the top of `RESULTS.md` is **stale**. It records the first full run, in
which Bast was behind at rungs 2 to 5, and says the target was not met. The sections after it record the
work that followed and its results. Read them, not the headline. This is a documentation inconsistency in
`RESULTS.md`, not in Bast.

Four changes came from the measurements. They explain behaviour you can see in the code.

1. **Caller resolution is one lookup on one session.** The caller step and the action share one session and
   one transaction, so a request needs one connection and the user is loaded once. The largest drop in the
   first run was at rung 3, where the user was loaded per request. See the "Caller resolution" sections of
   `RESULTS.md`.
2. **Rendering happens before the commit.** Profiling showed Bast keeping the rows of a list alive across
   the commit round trip, which filled Python's young generation and made the garbage collector work
   harder: about 61 to 63 µs per request against 38 to 44 for FastAPI. `run_action` now takes an optional
   `render`, and the REST door passes its JSON writer, so the rows are dropped before the commit is
   awaited ([pipeline step 7](action-pipeline.md#7-flush-and-render)). The cost is that the transaction
   stays open for the serialization. A result that cannot be serialized now fails the action (rolled
   back, audited `failed`) where before it was committed behind a `500`.
3. **Serialization writes JSON straight from the model.** A record, or a page of records of one model, is
   written with Pydantic's `dump_json`: one validation and one dump per page. The bytes are the same as
   `bast._json.dumps(to_jsonable(...))`, and a test pins that.
4. **The request session pins a connection only with an audit sink.** Without `audit`, the transaction
   takes a connection with its first statement and returns it at the commit. A request still uses at most
   one connection. Other changes: no explicit `BEGIN`, no shielded task when there is no audit sink, a
   one-statement `find`, and a flush check that returns early when `organizations` is off.

### The numbers after those changes

From the ladder run after early rendering (commit `0e6bced`, clean tree), same command and VM. Ratios are
Bast divided by FastAPI: above 1 is better for requests per second, below 1 for p99.

| Rung | Endpoint | Bast req/s | FastAPI req/s | req/s ratio | Bast p99 (ms) | FastAPI p99 (ms) | p99 ratio |
|---|---|---:|---:|---:|---:|---:|---:|
| 2 | `GET /api/orders?first=25` | 2,325 | 2,149 | 1.08 | 113.1 | 130.9 | 0.86 |
| 2 | `POST /api/orders/{id}/approve` | 1,652 | 1,824 | 0.91 | 111.4 | 146.1 | 0.76 |
| 3 | `GET /api/orders?first=25` | 1,485 | 1,347 | 1.10 | 174.5 | 175.0 | 1.00 |
| 3 | `POST /api/orders/{id}/approve` | 1,260 | 1,146 | 1.10 | 161.5 | 190.4 | 0.85 |
| 4 | `GET /api/orders?first=25` | 1,405 | 1,113 | 1.26 | 182.8 | 259.1 | 0.71 |
| 4 | `POST /api/orders/{id}/approve` | 1,175 | 1,099 | 1.07 | 166.0 | 199.5 | 0.83 |
| 5 | `GET /api/orders?first=25` | 1,418 | 1,214 | 1.17 | 113.7 | 188.7 | 0.60 |
| 5 | `POST /api/orders/{id}/approve` | 896 | 815 | 1.10 | 145.7 | 263.7 | 0.55 |

How to read it:

- **Requests per second: Bast ahead in 7 of 8 rows,** behind in rung 2 approve (0.91).
- **p99: Bast ahead in 7 of 8 rows,** level in the rung 3 list.
- **FastAPI drifted between runs.** Part of the leads at the rung 4 list and rung 5 approve is FastAPI
  being slower in that run (its p99 at the rung 4 list rose 46%). The run also had two disturbed
  sub-runs. The medians absorb one bad run, but treat a few percent as noise.
- **A later run on a busy machine,** recorded in `RESULTS.md` as "disturbed", moved every row by more than
  the code could explain, in both directions. It is not evidence either way, and the file says to re-run
  on a quiet machine before quoting any row.
- **Rung 1 (no database):** in the first full run Bast served `POST /api/quote` at 21,412 requests per
  second against FastAPI's 16,124 (ratio 1.33), p99 8.1 against 13.1 ms.
- **The approve endpoint at rung 2** is about 2% behind FastAPI on worker CPU under the server (496 to 507
  against 484 to 488 µs). The file attributes it to Bast's flush listeners: write tracking, and the
  tenancy and reference checks that `save()` runs. These are guarantees of the core, so they stay.
- **Single laptop VM, indicative.** The numbers were not measured on a CI runner or on production hardware.

The CI job `bench.yml` compares each pull request that touches `src/bast/**` or `bench/**` with
`bench/ladder/baseline.json`, a run of the same job on GitHub runners. The ladder runs there as five shards
on separate runners at the same time (rungs 1-3, rungs 4-5, rung 6 split by worker concurrency, and rung 7), joined
into one result before the check; each ratio is still measured within one runner. It gates on Bast relative to
FastAPI in the same run: it fails when Bast's requests per second divided by FastAPI's (or, at rung 6,
Bast's jobs per second divided by Celery's) falls more than 12% below the baseline's ratio. Absolute
numbers are not gated, because hosted runners land on different CPU models that move them by up to 2.3x;
a p99 rise is reported but does not fail. A slowdown that hits both apps alike does not trip the gate.
The reasoning and the numbers are in "The CI gate" in `bench/RESULTS.md`.

### Rung 6: a queued job

Rung 6 compares Bast's `jobs` feature with Celery on Redis, which is how the FastAPI twin queues. Two things
are measured: the approve request with the queueing in it (requests per second and p99, no worker running),
and **job throughput**: the queue is filled through each app's own approve endpoint, then one worker process
drains it, and jobs per second is read from the job's audit-row timestamps, so worker start-up is not in the
number. It is run for one job at a time (Bast `panther worker --concurrency 1`, Celery `--pool solo`) and
four at once in one process (`--concurrency 4`, Celery `--pool threads --concurrency 4`). The Celery task
does the same work as Bast's job pipeline, apart from six Bast costs it does not mirror: five guarantees and
the database pool's pre-ping, listed in `RESULTS.md`.

Result, one run, medians of five, ratios Bast divided by FastAPI or Celery. The order of the two worker rows
rotates per run, so a slow spell does not land on the same row each time.

| Row | Bast | FastAPI + Celery | Ratio |
|---|---:|---:|---:|
| Approve, requests per second | 633 | 599 | 1.06 |
| Approve, p99 (ms) | 303.6 | 370.1 | 0.82 |
| Jobs per second, one at a time | 499 | 625 | 0.80 |
| Jobs per second, four at once | 768 | 689 | 1.11 |
| Worker CPU per job, one at a time (ms) | 1.52 | 1.07 | 1.42 |
| Worker CPU per job, four at once (ms) | 1.37 | 1.86 | 0.74 |

On the approve request, requests per second is level (1.06 is within noise) and p99 is ahead. Bast is also
ahead on four jobs at once, and **behind on one job at a time**. Its worker spends more CPU per job than Celery's at one at a time. A profile of that path (in `RESULTS.md`,
"Where Bast's worker CPU goes") found two Redis status reads per job that the worker did not need, and a second HMAC per
envelope. Removing them cut the worker's busy CPU per job by about 9% to 17%, measured back to back (two runs each). The
re-recorded ladder above does not show that: Celery moved as much as Bast between recordings, and the ratios barely changed
(0.78 to 0.80 for jobs per second, 1.45 to 1.42 for CPU per job). The profile is the evidence. What is left is likely
mostly the async database path, plus the pool's pre-ping, which the twins do not do. CPU per job includes the worker's start-up and
rises when the machine is contended. The runs spread widely (Celery one at a time made between 403 and 652 jobs per
second), on one laptop VM shared with other sessions, so treat the ratios as indicative. The approve numbers are far from rung 5's recorded run, which was a
different run under different load; they do not measure the cost of queueing, and a same-session `--rungs 5-6`
run to do that has not been made. Celery keeps its default prefetch, which slightly favours its throughput.
The numbers, the noise, and what the Celery twin does and does not do per job are in
[`bench/RESULTS.md`](https://github.com/moluwole/Bast/blob/main/bench/RESULTS.md) under "Rung 6: a queued
job". The headline table and the "numbers after those changes" above do not include rung 6: it was run
separately.

## Where the costs are

What follows is read from the profiles in `RESULTS.md` and the code. It is not a model of your app.

| Cost | Where | Notes |
|---|---|---|
| Database round trips | Per request | A list is `BEGIN`, `SELECT`, `COMMIT`. An approve is `BEGIN`, `SELECT`, `UPDATE`, `COMMIT`, one connection checkout. A test pins the counts |
| Caller lookup | Every authenticated request | One query (the user, or the user joined to the membership) on the request's own transaction |
| Audit entry | Every mutating action, with `audit` | A second write after the commit, in a transaction of its own on the pinned connection |
| Flush checks | Every flush | Write tracking always. Tenancy and reference checks only with `organizations` on |
| Serialization | Every response | Pydantic `dump_json` for models and pages, pydantic_core's `to_json` (through `bast._json`) for the rest |
| Garbage collection | Under load | Rows kept alive across a commit raised it. Rendering before the commit removed that |
| Start-up | Once | Schema generation, route planning and the checks run at build, not per request |

## Paging

Lists are keyset-paginated by default: the cursor is an opaque token that encodes the sort key of the last
item, and the next page asks for rows after it. There is no offset, so the cost of a page does not grow with
how far you have paged. A query asks for one more row than the page size to know whether a next page exists.

- `first` sets the page size. `DEFAULT_PAGE_SIZE` is 25 and `MAX_PAGE_SIZE` is 100. A larger `first` is
  capped, not refused. A `first` that is not a positive integer is `422`.
- A GraphQL has-many relation field returns at most `MAX_PAGE_SIZE` records.
- There is no total count in a cursor page. Count with a query of your own, or use numbered pages.
- A bad or tampered cursor is `422` (`details.after`).

A model with `Meta.pagination = "offset"`, and `Query.page(number, size)`, page by number instead
([numbered pages](../models.md#numbered-pages-page-and-metapagination)). Each page is two statements: a `COUNT` of
every matching row, then the page with `LIMIT size OFFSET (number - 1) * size`. The select is skipped for a page
past the last. This costs more than a cursor page in two ways:

- **Depth.** The database reads and discards every row before the offset, so page 400 reads 10,000 rows to
  show 25. An index on the ordering helps the database find the rows, but does not stop it reading them.
- **The count.** It reads every matching row on every page. On a large table that is the larger of the two
  costs.

The two statements run in the request's transaction, but at the database's default isolation a write between
them can make a page and its total differ by that write. `page_size` over `MAX_PAGE_SIZE` is refused (`422`,
`above_maximum`), not capped. Use cursors for large or fast-changing lists, feeds, infinite scroll and exports.

## Pool settings

The pool belongs to the SQLAlchemy engine. It is sized by `DATABASE_POOL_SIZE` (5) plus
`DATABASE_MAX_OVERFLOW` (10), so at most 15 connections per process. A request that cannot get one waits
`DATABASE_POOL_TIMEOUT` seconds (30) and then fails. A request holds at most one connection at a time (a
GraphQL request at most `GRAPHQL_MAX_CONNECTIONS`, which defaults to 1; see below), and
a worker process has its own pool, so `workers x 15` is the most connections the database sees from the app
(a job worker and a scheduler have their own pools as well). Set `DATABASE_LOCK_TIMEOUT` so a slow lock
does not hold a connection for long. See [transactions and events](transactions-and-events.md#isolation-and-locking)
and the [settings reference](../reference/settings.md).

## GraphQL limits

These bound the shape of a query, not its cost.

- `GRAPHQL_MAX_DEPTH` (10): deeper queries are refused before anything runs.
- `GRAPHQL_MAX_RELATION_LOADS` (2000): past it, further relation fields resolve to `null` with an error.
- `GRAPHQL_MAX_ROOT_FIELDS` (20): an operation with more root fields is refused before anything runs
  ([doors](doors.md#limits)).
- `GRAPHQL_MAX_CONNECTIONS` (1): the most connections one request holds at once. Query root fields run
  concurrently, but each root field's database work and each relation batch waits for one of these turns.
  Without the bound, a query with 20 root fields could check out up to the whole 15-connection pool and
  leave other requests waiting. At the default, root fields read one after another: a 20-field query
  makes its round trips (a caller lookup, then the action's own) one field at a time, so it takes longer
  than with its fields in parallel, and other requests keep their connections. Raising it trades a fairer
  share of the pool for that one query's latency; it cannot be set above `DATABASE_POOL_SIZE` +
  `DATABASE_MAX_OVERFLOW`, and should stay below it.

Relation fields are loaded in batches. Within one root field, a relation selected on every item of a
list is read with one query per level, not one per item. A query splits only when the keys do not fit in
one chunk: at most 500 keys for a belongs-to and 50 parents for a has-many. A chunk is smaller when a
policy scope adds many values of its own, so each query stays under the database's bind-parameter limit
(2100 on SQL Server). A has-many query returns at most
`MAX_PAGE_SIZE` records per parent, cut inside the query as for a single parent. How many rows the
database reads to find them depends on its plan and indexes. The
relation-load limit still counts relation fields resolved, not queries. Loaders are per root field and
keep no cache. Relation loads run one at a time within a request. The batching was not benchmarked.

A batch holds the request's one extra connection for the whole batch. So the longest single hold grows,
while the total time held and the number of checkouts drop. Allow for that hold when you size the pool.

## Granian

Bast runs under [Granian](https://github.com/emmett-framework/granian), a Rust ASGI server. The benchmark
ran one worker per app. `panther run` passes the host, port and reload flag and no worker count, so it
runs Granian's default. For more workers, start Granian yourself. Each worker is a separate process and
has its own pool, its own hooks and its own copy of the app.

## What is not measured

- Any database other than PostgreSQL.
- GraphQL throughput, and any query with relations.
- Mail and storage throughput. Job throughput is measured only for the one `notify_customer` job above, on Redis, with one worker process.
- A multi-worker or multi-host setup.
- Memory use.
- Latency on production hardware, or under an unreliable network.

If performance matters to you, measure your own app: run `python -m bench.ladder.run` for the reference
numbers, then load-test your own actions with the features you use.

## Related

- [The action pipeline](action-pipeline.md): the steps whose costs are listed above.
- [Transactions and events](transactions-and-events.md): the session and the connection.
- [Known limitations](../limitations.md#operations).
