# Benchmark: the ladder, Bast vs FastAPI

**The ladder is Postgres-only.** Every number below was measured on PostgreSQL 16 with asyncpg. The ladder's tests run on Postgres and SQLite only (they are skipped on MySQL, MariaDB and SQL Server). Bast supports those databases too, but nothing here says how fast it is on them.

The owner's bar for Bast 2 is to be faster than a typical-team FastAPI app doing the same work **at every
feature level**. The ladder measures that: seven rungs of one shop, each turning on one more Bast feature, and
at each rung a parity FastAPI app written the way a typical team writes it (Pydantic models, an async SQLAlchemy ORM
session per request, `Depends` for auth, its own tenancy filters and audit insert). A test
(`tests/bench/test_ladder_parity.py`) checks that both apps answer the same requests with the same status and body and
leave the same rows behind.

| rung | Bast features | endpoints |
|---|---|---|
| 1 | none | `POST /api/quote` |
| 2 | database | `GET /api/orders?first=25`, `POST /api/orders/{id}/approve` (public) |
| 3 | + auth | the same, bearer token, global role `manager` approves |
| 4 | + organizations | the same, `X-Organization`, membership roles, clerk scope |
| 5 | + audit | the same, an audit row and the `order.approved` event |
| 6 | + jobs | the same, and `POST /api/orders/{id}/approve` also queues `notify_customer` |
| 7 | rung 5's + views | `GET /orders`: a signed-in HTML page (session cookie) of the first 25 orders |

## Results

**Bast is behind the typical-team FastAPI app at rungs 2 to 5 and ahead only at rung 1. The 2.0 target ("faster at
every rung") is not met.** This is one run of the CI configuration (3 runs of 15 s per endpoint and app) in a Docker
VM on a laptop, so it is indicative: differences of a few percent are noise, and the gaps below are not.

<!-- ladder:start -->
Run on 2026-12-03 at commit `c19ca87 (dirty)` with `python -m bench.ladder.run --runs 3 --duration 15 --connections 64`: the median of 3 measured runs of 15 s per endpoint and app (after a 5 s warm-up), each app under Granian with 1 worker. Ratios are Bast divided by FastAPI: above 1 is better for req/s, below 1 for p99.

| rung | endpoint | Bast req/s | FastAPI req/s | req/s ratio | Bast p99 (ms) | FastAPI p99 (ms) | p99 ratio | Bast ahead (req/s) | Bast ahead (p99) |
|---|---|---:|---:|---:|---:|---:|---:|:---:|:---:|
| 1 (kernel) | POST /api/quote | 21,412 | 16,124 | 1.33 | 8.1 | 13.1 | 0.62 | yes | yes |
| 2 (database) | GET /api/orders?first=25 | 2,029 | 2,263 | 0.90 | 130.2 | 103.8 | 1.25 | no | no |
| 2 (database) | POST /api/orders/{id}/approve | 1,834 | 1,911 | 0.96 | 127.0 | 143.0 | 0.89 | no | yes |
| 3 (database+auth) | GET /api/orders?first=25 | 976 | 1,377 | 0.71 | 200.4 | 143.7 | 1.39 | no | no |
| 3 (database+auth) | POST /api/orders/{id}/approve | 930 | 1,196 | 0.78 | 206.1 | 183.0 | 1.13 | no | no |
| 4 (database+auth+organizations) | GET /api/orders?first=25 | 874 | 1,295 | 0.67 | 263.6 | 157.5 | 1.67 | no | no |
| 4 (database+auth+organizations) | POST /api/orders/{id}/approve | 770 | 1,132 | 0.68 | 236.8 | 186.8 | 1.27 | no | no |
| 5 (database+auth+organizations+audit) | GET /api/orders?first=25 | 867 | 1,312 | 0.66 | 253.1 | 154.6 | 1.64 | no | no |
| 5 (database+auth+organizations+audit) | POST /api/orders/{id}/approve | 589 | 922 | 0.64 | 284.9 | 227.7 | 1.25 | no | no |

Bast is ahead on both req/s and p99 in 1 of 9 rows.

Stretch: the hand-tuned `bench/fastapi_shop.py` (SQLAlchemy Core, no Pydantic) at rung 5, not the typical-team target.

| rung | endpoint | Bast req/s | stretch req/s | req/s ratio | Bast p99 (ms) | stretch p99 (ms) | p99 ratio | Bast ahead (req/s) | Bast ahead (p99) |
|---|---|---:|---:|---:|---:|---:|---:|:---:|:---:|
| 5 (database+auth+organizations+audit) | GET /api/orders?first=25 | 867 | 1,594 | 0.54 | 253.1 | 125.6 | 2.02 | no | no |
| 5 (database+auth+organizations+audit) | POST /api/orders/{id}/approve | 589 | 852 | 0.69 | 284.9 | 169.6 | 1.68 | no | no |

Approve pool: 1 600 000 pending orders, reset between runs.

- Machine: aarch64, 10 CPUs and 10.7 GiB in the Docker VM (Docker Desktop, kernel 7.0.12-linuxkit); host Darwin arm64
- Versions: Python 3.12.16; Bast 2.0.0.dev0; fastapi 0.165.0; starlette 1.10.0; granian 2.8.9; sqlalchemy 2.1.9; asyncpg 0.32.0; pyjwt 2.15.1; orjson 3.13.0; Postgres 16.16 (Debian 16.16-1.pgdg13+1); oha 1.17.0; Docker 29.8.0
<!-- ladder:end -->

Per rung (Bast against typical-team FastAPI, medians):

- Rung 1 (no database): ahead. 33% more requests/s, p99 38% lower. The kernel, validation and serialisation path is not the problem.
- Rung 2 (database): behind on the list (10% fewer requests/s, p99 25% higher); on approve about level (4% fewer requests/s, but p99 11% lower, so ahead on p99 only).
- Rung 3 (+auth): behind on both endpoints (list 29% fewer requests/s, p99 39% higher; approve 22% fewer, p99 13% higher). The step down from rung 2 is the largest in the ladder: loading the user per request.
- Rung 4 (+organizations): behind (list 33% fewer, p99 67% higher; approve 32% fewer, p99 27% higher).
- Rung 5 (+audit): behind (list 34% fewer, p99 64% higher; approve 36% fewer, p99 25% higher). Against the hand-tuned stretch app it is further behind (46% fewer on the list, 31% on approve).

Bast is ahead on both requests/s and p99 in 1 of 9 rows. Every row from rung 3 up is behind on both.

## Rung 6: a queued job

Rung 6 is rung 5 plus the `jobs` feature. Approving an order also queues a "notify customer" job. The FastAPI twin
queues it with Celery on Redis, because the owner's team uses Celery today. This is a separate run of rung 6 only,
made on 2026-12-06; rungs 1 to 5 were not re-run, and their numbers and findings above are unchanged.

**Bast is level on the approve request's requests/s, ahead on its p99 and on four jobs at once, and behind on one job
at a time.** The approve request, queueing included: 1.06 of FastAPI's requests/s (level, within noise) and a p99 ratio
of 0.82 (ahead). Job throughput, one job at a time: 0.80 of Celery's jobs/s (behind). Four at once in one process: 1.11
(ahead). Bast's worker spends more CPU per job than Celery's at one at a time (1.52 against 1.07 ms) and less at four
at once (1.37 against 1.86 ms). "Where Bast's worker CPU goes" below profiles the one-at-a-time cost and the two changes
that cut it (about 9% to 17% less busy CPU per job, measured back to back; the ladder's ratios did not move). All of it is one run on a shared laptop VM: indicative
only.

Two things are measured:

1. **The approve request**, with the queueing in it (requests/s and p99), with no worker running.
2. **Job throughput.** The queue is filled through each app's own approve endpoint (`--jobs 10000` approve requests,
   no worker running), then **one worker process** drains it. jobs/s is `(count - 1) / (last - first)` over the
   `created_at` of the job's audit rows, so the worker's start-up is not in that number. The worker's CPU time is also
   read and divided by the jobs it ran (CPU ms/job). There are two worker rows, chosen by the owner: one job at a time
   (Bast `--concurrency 1`, Celery `--pool solo`) and four at once in one process (Bast `--concurrency 4`, Celery
   `--pool threads --concurrency 4`). The exact commands are in the block.

<!-- rung6:start -->
Run on 2026-12-06 at commit `13074ab` with `python -m bench.ladder.run --runs 5 --duration 15 --connections 64 --rungs 6 --jobs 10000`: the median of 5 measured runs of 15 s per endpoint and app (after a 5 s warm-up), each app under Granian with 1 worker. Ratios are Bast divided by FastAPI: above 1 is better for req/s, below 1 for p99.

| rung | endpoint | Bast req/s | FastAPI req/s | req/s ratio | Bast p99 (ms) | FastAPI p99 (ms) | p99 ratio | Bast ahead (req/s) | Bast ahead (p99) |
|---|---|---:|---:|---:|---:|---:|---:|:---:|:---:|
| 6 (database+auth+organizations+audit+jobs) | POST /api/orders/{id}/approve | 633 | 599 | 1.06 | 303.6 | 370.1 | 0.82 | yes | yes |

Bast is ahead on both req/s and p99 in 1 of 1 rows.

Rung 6: jobs/s is the median of the runs; ratios are Bast divided by Celery.

| workers | Bast jobs/s | FastAPI + Celery jobs/s | ratio | Bast ahead | Bast CPU ms/job | Celery CPU ms/job |
|---:|---:|---:|---:|:---:|---:|---:|
| 1 | 499 | 625 | 0.80 | no | 1.52 | 1.07 |
| 4 | 768 | 689 | 1.11 | yes | 1.37 | 1.86 |

Workers, one process each:
- 1: Bast `APP_MODULE=bench.ladder.bast_app:from_env panther worker --concurrency 1`; Celery `celery -A bench.ladder.celery_app:celery worker --without-heartbeat --without-gossip --without-mingle --pool solo`
- 4: Bast `APP_MODULE=bench.ladder.bast_app:from_env panther worker --concurrency 4`; Celery `celery -A bench.ladder.celery_app:celery worker --without-heartbeat --without-gossip --without-mingle --pool threads --concurrency 4`

Approve pool: 1 600 000 pending orders, reset between runs.

- Machine: aarch64, 10 CPUs and 10.7 GiB in the Docker VM (Docker Desktop, kernel 7.0.12-linuxkit); host Darwin arm64
- Versions: Python 3.12.16; Bast 2.0.0.dev0; fastapi 0.165.2; starlette 1.10.0; granian 2.8.10; sqlalchemy 2.1.10; asyncpg 0.32.0; pyjwt 2.15.1; orjson 3.13.0; celery 5.7.0; psycopg2-binary 2.9.13; redis-py 8.2.0; Postgres 16.16 (Debian 16.16-1.pgdg13+1); Redis 7.4.12; oha 1.17.0; Docker 29.8.0
<!-- rung6:end -->

What it says, plainly (medians of 5 runs; raw runs in `bench/ladder/results-rung6.json`):

- **The approve request: level on requests/s, ahead on p99.** 633 requests/s against FastAPI's 599 (1.06): a gap of
  10% or less is not evidence on this setup, so read it as level. p99 is 304 ms against 370 ms (0.82). The five runs
  overlap (Bast 546 to 680 requests/s, FastAPI 393 to 625; p99 232 to 360 ms and 299 to 581 ms), so the p99 lead is
  modest against the spread.
- **The approve numbers are far from rung 5's recorded run.** Rung 5's approve row above was 589 (Bast) and 922
  (FastAPI) requests/s. That was a different run on a different day, with different load on the machine, so don't
  read the difference as the cost of queueing. A `--rungs 5-6` run in the same session would isolate that cost; none
  has been made.
- **One job at a time: Bast is behind, 0.80.** 499 jobs/s against Celery's 625. All five runs are reported and none is
  excluded: Bast made 518, 499, 491, 445 and 505; Celery 625, 652, 403, 495 and 650. Bast was below Celery in the
  same run four times out of five (by 10% to 23%). In run 3 Bast was 22% ahead, because Celery hit a slow spell
  (403 jobs/s).
- **Four at once: Bast is ahead, 1.11.** 768 jobs/s against Celery's 689. Bast: 773, 768, 711, 704, 768. Celery: 689,
  725, 480, 588, 716. Bast's rate rises 1.54 times from one to four at once (499 to 768); Celery's rises 1.10 times
  (625 to 689). The runs overlap, so 1.11 is a small lead, not a firm one.
- **Worker CPU per job.** This is the worker's CPU time (user plus system, from `/proc`) divided by the jobs it ran.
  Medians: one at a time, Bast 1.52 ms and Celery 1.07 ms (1.42 times); four at once, Bast 1.37 ms and Celery 1.86 ms
  (0.74 times). Two caveats. It includes the worker's start-up (imports and boot), spread over about 10,000 jobs and
  not measured on its own. And it rises when the machine is contended: Celery one at a time was 1.69 ms in its slow
  run 3, and 1.05 to 1.33 ms in the rest.
- **Against the previous recording.** That recording was made at commit `a4e5053`, before the changes in "Where Bast's
  worker CPU goes" below. Bast one at a time was 401 jobs/s at 1.88 ms; it is now 499 at 1.52. But Celery moved just as
  much (514 at 1.29 ms, now 625 at 1.07): the machine was quieter this time. The ratios barely moved (0.78 to 0.80;
  CPU 1.45 to 1.42 times), so this recording does not show the change on its own. The evidence for the change is the
  measurement below, which does not depend on machine load.
- **How the measurement guards against noise.** Five runs, not three. The app order rotates per run, and so does the
  order of the two worker rows: run 1 measures one at a time first, run 2 four at once first, and so on. A slow spell
  then lands on different rows in different runs. Run 3's slow spell hit Celery, both rows, and decided no median.
- **Indicative only.** One laptop Docker VM, shared with other sessions on the machine while it ran. The host's load
  average was about 5 to 7 when the run started, against 6 to 11 during the profiling earlier that afternoon; it was not
  recorded during the run. p99 and jobs/s moved by tens of percent between runs of the same app. Differences of 10% or
  less between the apps are not evidence either way.
- **Each fill queued 9,957 to 9,977 jobs, not 10,000.** The approve endpoint picks random ids from a pool of 1.6
  million pending orders. About 0.3% of the picks in a fill hit an order already approved earlier in the same fill;
  that approve is refused with 403 and queues nothing (the same rule as in "How it is run"). It hits both apps alike.
  The expected job count is taken from the 2xx responses, not from the 10,000, and each run's measured count is in the
  JSON. In the 15 s request runs the refusals were 21 to 36 per run for Bast and 11 to 34 for FastAPI, out of about
  5,800 to 10,100 requests.

### Where Bast's worker CPU goes (one job at a time)

Profiled with `py-spy record --pid` (250 samples a second, 20 to 30 s) on `panther worker --concurrency 1` while it
drained a filled rung 6 queue, in the same containers as the ladder. The shares below are of the samples where the
worker was busy, with idle waits left out. A thread that host contention delays still counts as busy, so the shares
locate costs but the ms per job rises on a loaded host. Redis round trips were counted with `MONITOR`: client commands
only, not the ones run inside Lua. Only use `MONITOR` on a throwaway Redis like the bench's: it prints every command's
arguments, job inputs and signatures included. The raw profiles were not committed. To reproduce: fill the queue
through the approve endpoint with no worker running (as `Bench.fill` does), start the worker, wait 3 s, then
`py-spy record -r 250 -d 20 -f raw --pid <worker pid>`.

Before the changes (`a4e5053`):

| where | share of busy CPU |
|---|---:|
| database work, the same as the Celery twin does: the actor looked up again (~9%), the audit row (~7.6%), the record load (~5.8%), plus SQLAlchemy and asyncpg frames py-spy cannot place (~27%) | ~50% |
| Redis: 6 round trips per job (take; read the status, write "running"; read the status, ack; read the status for the log line) | ~20% |
| the database pool's pre-ping: one round trip for each of the 3 connection checkouts per job (actor lookup, job, audit) | ~8.7% |
| event loop and socket reads not placed above | ~15% |
| the envelope's HMAC check (two HMACs per job) | 0.5% |
| polling for jobs | none while the queue is full |

Two changes, neither of which gives up a guarantee of the job pipeline:

- **A success is settled from the status the worker wrote, not a re-read.** A running job's status is written only by
  the worker that holds its delivery, and every such write is fenced, so the status that worker last stored is the stored
  one. The ack now builds the "succeeded" status from it, progress updates keep it current, and the worker's log line
  uses it. Retries, parks and stale deliveries still read the status, as before. **Redis round trips per job: 6 to 4**
  (`MONITOR`: before, 3 EVALSHA and 3 HMGET per job; after, 3 EVALSHA and 1 HMGET).
- **One HMAC per envelope signed with APP_KEY.** The worker used to verify against every configured key and then check
  the current key again. `check_signature` does both at once, so an envelope APP_KEY signed costs one HMAC. Staged and
  previous keys are still accepted, and still re-signed when the job is written again.

Measured back to back on the same filled queue, alternating base and new, two rounds each (n = 2 per arm): busy CPU per
job (py-spy) went from 1.62 and 1.61 ms to 1.34 and 1.34 ms, and the jobs drained in 20 s from 8,049 and 8,366 to 9,307
and 10,000. **The direction is firm; the size is approximate: about 9% to 17% less busy CPU per job.**

- **About 9% is what the change removed directly.** Of the 0.28 ms drop, about 0.15 ms is in the frames the change took out:
  the two status reads and the second HMAC.
- **The other half is spread across categories.** The ack's frames fell and the take's rose, with no code change in
  either. Part of it may be fewer event-loop wake-ups per job; part is noise between categories.
- **The absolute ms per job reads a little low.** The job count includes the 3 s before py-spy attached, so it divides
  by more jobs than were sampled. The bias is the same in both arms, so the comparison holds. Do not compare these
  figures with the ladder's `/proc` CPU per job, which also counts start-up.

What is left of the one-at-a-time gap is likely mostly the database path: about half of the profile is database work,
though it was not profiled side by side with the Celery twin. The Celery twin runs sync SQLAlchemy on psycopg2;
Bast runs async SQLAlchemy on asyncpg, through greenlets and the event loop. Beyond that, two Bast-only costs remain:
the pool's pre-ping (below), and the one status read before the "running" write. That read could be folded into the take
script, at the price of a change to the queue-driver protocol.

### What the Celery twin does per job

The task does the same work as Bast's job pipeline does for a job, so Celery is not flattered by doing less. On every
attempt it:

1. looks the actor up again (the account and its membership in the organization; gone, inactive or no longer a member
   is a denial);
2. loads the order in the organization with the clerk scope, checks the job's policy (the manager role), does the work
   and commits;
3. writes the attempt's one audit row in its own transaction.

It is configured as Bast's queue behaves: `acks_late` (at least once), a result backend with started and succeeded
status, results kept 7 days, and Bast's retry policy (3 retries, 5 s backoff doubling, at most an hour, no jitter). The
task is a sync function on sync SQLAlchemy over psycopg2, as Celery tasks typically are.

**What the twin does not mirror.** These six are Bast's own cost per job. They were left out of Celery, not added to
it, so they may account for part of what Bast pays. "Where Bast's worker CPU goes" above measures two of them; this run
does not measure the rest:

- the HMAC signature on the job's envelope, checked before it runs (one HMAC since `13074ab`; 0.5% of the worker's busy
  CPU before that);
- the database pool's pre-ping (`DATABASE_POOL_PRE_PING`, on by default): each of the job's 3 connection checkouts
  (actor lookup, job, audit) first checks the connection is alive. That is about 9% of the worker's busy CPU one at a
  time. The FastAPI and Celery twins create their engines without it. It is kept: it turns a connection the database
  dropped into a quiet reconnect instead of a failed request or job;
- the fenced settle of a delivery (the stale-delivery checks on the status, retry, park and ack);
- the cap on redeliveries (`AttemptsExhausted`; Celery's `max_retries` counts failures only);
- the per-run time limit (`Job.timeout`, 300 s; Celery's solo and threads pools cannot enforce one);
- revalidating the job's inputs against its input model in the worker.

**The producer side.** The FastAPI twin queues with Celery's typical `.delay()` with the Redis result backend on, so
each approve issues three blocking Redis commands from the async endpoint (LPUSH, plus a SUBSCRIBE and an UNSUBSCRIBE on
the task's result channel from the result backend's producer side), where Bast's enqueue is one Lua call; this is
Celery's default for a team that wants job status, kept on purpose rather than hand-tuned.

**Prefetch.** Celery's worker keeps its default prefetch (`worker_prefetch_multiplier` 4), as a typical team does. It
lets the worker take several messages ahead and slightly favours Celery's throughput; Bast's worker has no such
setting.

## The realtime rung: WebSocket connections and messages

The `realtime` feature's WebSocket door, measured on its own (`bench/ladder/realtime.py`, app
`bench/ladder/realtime_app.py`): the door with no database and the memory broker, under Granian with 1 worker,
driven by a `websockets` client in another process on the same machine. There is no FastAPI twin: the rung measures
the door's own cost, not a comparison. On the same connections, in order:

- **connect**: open 1000 sockets (200 handshakes in flight) and authenticate each: connections per second, and the
  p50/p99 of handshake plus `auth`.
- **calls**: each connection calls `echo` with one call in flight, for 15 s: calls per second (a message in and one
  out each), and the round trip.
- **fan-out**: every connection subscribes to one topic, and another connection publishes 50 ticks: messages
  delivered per second (50 x 1000 / elapsed), and the delay from publish to receipt.

<!-- realtime:start -->
Run on 2026-12-06 at commit `1cbe2d0` with `python -m bench.ladder.realtime --connections 1000 --duration 15
--publishes 50 --runs 3`, on the macOS development machine (10 CPUs), **not in Docker and not on an idle machine: the
load average was 60 to 65 throughout**, from other work running at the same time. These numbers are a floor, not a
baseline. Each value is the median of 3 runs, each on a fresh server; every run is in
`bench/ladder/results-realtime.json`.

| phase | measure | median of 3 | p99 (ms) | the 3 runs |
|---|---|---|---|---|
| connect | 1000 connections opened and authenticated | 270.0 /s | 931 | 173.3, 270.0, 356.2 /s |
| calls | `echo` round trips, 1000 connections, one in flight each | 1300.2 /s | 1311 | 1299.3, 1300.2, 3135.6 /s |
| fan-out | 50 publishes x 1000 subscribers | 7974.2 msg/s | 590 | 6495.6, 7974.2, 13873.9 msg/s |

Server (Granian's processes together): peak resident memory 247.5 MiB with 1000 connections (median; 233 to 262),
4.3 CPU seconds per run (median). Unexpected closes: 0 in all three runs.
<!-- realtime:end -->

What it says, plainly:

- **One process held 1000 connections** in every run and kept answering on all of them; none was closed by the
  server (no `1013`), and every one of the 50,000 pushes per run arrived.
- **Fan-out is cheaper than calls** per message: a publication is one pipeline run and one encoded frame queued
  to every subscriber, where every call is a pipeline run of its own.
- **The spread between runs is the machine's.** With the load average above 60 on 10 CPUs, the client, the
  server and unrelated work queued for CPU (one run answered 2.4 times the calls of the others). Re-run it on an
  idle machine, or in the ladder's Docker VM, before reading anything into the numbers; that run will replace
  this block.
- **How to read it.** The loop is closed: each connection has one call in flight, and the publisher waits for each
  `tick` to be answered, so the rates are what the server answered at that concurrency, not an offered load it
  kept up with. `echo` and `tick` touch no database, so this is the door's cheapest path. The server ran the
  memory broker, one worker, `REALTIME_SEND_QUEUE=4096` (not the default 256, so a burst of ticks never closes a
  slow reader) and the per-caller and waiting-for-`auth` limits lifted (every socket is one anonymous client on
  127.0.0.1). Fan-out latency is the receiver's clock minus the sender's, both this machine's. Opening many
  sockets needs file descriptors: the runner stops with the `ulimit -n` to set if it runs out.
- Not measured: the Redis broker (every process sees every publication), record pushes (a database re-read per
  receiver group) and many processes. A rung with Redis and several Granian workers is a follow-up.

## The subscriptions rung: the paths beside `created`

`bench/ladder/subscriptions.py` (app `bench/ladder/subscriptions_app.py`) measured only `tickCreated` at
`REALTIME_SEND_QUEUE=4096`. It now also covers the other events, receiver groups that cannot see the record,
the 5 s bound on one event, slow consumers, and a soak. Every mode runs at the default send queue (256 frames
a connection); the module docstring says what each mode does and how to read it. Run on 2026-12-11 and 12 on
the macOS development machine (10 CPUs), one Granian worker, SQLite, memory broker, the load client on the same
machine. **The machine was shared**: the load average before and after every run is stored with it in
`bench/ladder/results-subscriptions.json` (keys `paths_*`, each with the commit it ran at). Medians of 3 runs,
with the range over the runs; three runs are few, so read a difference smaller than the ranges as none.

**Fan-out**, 200 subscribers, closed loop (one publish in flight, so the rate is what the server delivered at
that pace, not a ceiling), 100 publishes a run (p99 of 100 is close to the largest), commit `7ed27b26`, run
back to back at a load of 7 to 11:

| Line | Events/s (range) | p50 to the last | p95 | p99 |
|---|---|---|---|---|
| `created` (`POST /api/ticks`) | 24,172 (23,766–26,040) | 13.2 ms | 18.7 ms | 106 ms |
| `updated` (`PATCH`, every record) | 15,714 (15,116–20,480) | 18.8 ms | 25.4 ms | 130 ms |
| `json` (a declared JSON event, `ping` action) | 27,864 (26,610–31,821) | 10.8 ms | 15.4 ms | 111 ms |
| `deleted` (`tickDeleted(id)`, 3 batches of 20 records) | 12,000 (10,714–13,544) | 24.8 ms | 38.6 ms | 137 ms |
| `created` + 10 refused groups | 8,868 (8,056–9,423) | 33.9 ms | 128 ms | 161 ms |
| `created`, 210 sockets over 11 signed-in callers (control) | 8,537 (8,035–9,624) | 38.3 ms | 132 ms | 158 ms |
| `updated` + 10 refused groups | 9,129 (7,457–9,471) | 31.2 ms | 131 ms | 231 ms |
| `created` + 100 refused groups | 2,932 (2,871–2,956) | 2,809 ms | 4,882 ms | 5,159 ms |
| `created`, 300 sockets over 101 callers (control) | 3,674 (3,615–3,798) | 3,516 ms | 6,255 ms | 6,588 ms |

- **A refused group costs about what a delivering group does.** A socket whose caller `ticks.get` refuses
  still makes its group re-read every event, and receives nothing (0 in every run). Compared per publish (the
  rows deliver to different socket counts): 200 anonymous sockets plus 10 refused callers made 44 publishes a
  second, 210 sockets over 11 delivering callers 41; with 100 refused, 15, against 12 for 101 delivering
  callers over 300 sockets. The cost is the groups, delivered to or not: many signed-in subscribers who cannot
  see most records of a busy model pay the per-group re-read for nothing, and at a hundred groups events queue
  for seconds.
- **The events differ in what the publish does, so this is not a ranking of events.** `created` and
  `updated` ranges do not overlap (a `PATCH` loads its record before the save; the pool keeps two updates
  of a record apart). `json` publishes from an action without an INSERT and with no re-read (one policy check
  per group): it was higher than `created` in every run (by 15% at the median), but its publish does less, so
  that is the path, not the event. `deleted` is not like-for-like: each record is its own
  subscription per socket, subscribed before its delete (200 subscribe checks a record, the cost of this row;
  the server CPU of the run is 29 s against 1.2 s for `created`), and the event carries only the id. No
  subscription was refused `busy` in these runs (`subscribe_retries` 0); the rung subscribes again after the
  `retryAfter` if one is.
- **Burst at the default send queue** (`created`, open loop, 1 000 publishes a step, 1, 2, 4, ... in flight,
  stopping at the first step in which the server closes a subscriber; commit `fbd0e3e6`, load 5 to 6): two
  runs stopped at 4 in flight by the saturation rule (two steps under 5% above the best; 26,317 events/s at 4,
  p50 49 ms, is the median of the runs' best intact steps), which on this machine's noise stops early, so it
  understates the ceiling. The third went on, rose to 28,562 events/s at 8 in flight (p50 231 ms),
  and at 16 in flight the server closed all 200 subscribers 1013 (counted by the server per connection). The
  run before this one (at commit `27d74626`, stored in `22d0b311`; its sweep did not stop at a closing step) went to 16 in all three
  runs and lost 193, 200 and 200 there. So at the default send queue a burst of 16 publishes in flight to 200
  subscribers ends their subscriptions.
- **Why the burst closes subscribers: the server, not the client** (17tnw2bt8fm; `--burst 16`,
  200 subscribers, 1 000 creates, default send queue of 256; commits `b92cf415` to `4b8e2213`). The machine
  was busy throughout (load 7 to 28: three stray test processes at a core each, the 1 h soak, other sessions'
  tests), so the evidence is the counts and the queue depths, not the rates. Every burst run stored under
  `paths_created_200_subscribers_burst_16_client_processes_*` at the default send queue:

  | Client processes | Runs that closed | Closed 1013, per run | Server CPU share (closing runs) | Busiest client share | Longest client stall |
  |---|---|---|---|---|---|
  | 1 | 6 of 13 | 0, 126, 200, 193, 153; 0, 0, 174, 0; 0, 0, 0, 200 | 1.18 to 1.34 | 0.19 to 0.57 | 92 to 193 ms |
  | 2 | 3 of 9 | 0, 0, 111, 163, 194; 0, 0, 0, 0 | 1.32 to 1.40 | 0.17 to 0.33 | 1.5 to 14 ms |
  | 4 | 0 of 5 | none | (1.08 to 1.38) | 0.14 to 0.25 | 1.2 to 21 ms |
  | 8 | 0 of 5 | none | (1.08 to 1.29) | 0.09 to 0.15 | 2.2 to 41 ms |

  The first five runs of each row are one series taken in turn (1, 2, 4, 8 in every round, always in that
  order); the others are diagnostic runs (`_unread`, `_tcp`). With one process the publisher shares the
  readers' process; with more it has its own. Rates and latency are left out: a closing run's round ends early
  over fewer sockets, and the load moved them more than N did. What the numbers show:
  - **The queue that fills is the connection's send queue.** With the `bast` logger on (`GRANIAN_LOG_CONFIG`),
    every close was `A realtime client read too slowly: closed (256 messages waiting)`, frames waiting to be
    written (the 1,514 closes of the runs above, as the server counted them); never a subscription's queue of
    events waiting to be executed.
  - **The frames were not waiting in TCP.** In the run that closed 174 (`_unread`), the fullest client socket
    had 328 bytes unread in the kernel (FIONREAD, every 50 ms) out of a 343,919-byte receive buffer. In the run
    that closed 200 (`_tcp`, `netstat` from outside about every 0.4 s: a 0.1 s pause plus the netstat run, not
    an atomic snapshot), no server socket had more than 574
    bytes in its send buffer and no client socket more than 1,066 in its receive buffer: some 7 to 13 frames,
    against the 256 in each send queue. And a socket receives only about 82 KB in the whole burst (1 000
    frames), less than its receive buffer, so a client that read nothing could not have stalled the
    server's writes in it. The 256 frames were waiting in the server process, between the send queue and the
    socket.
  - **The client was not what fell behind.** The 2-process runs that closed had clients at 0.25 to 0.30 of a
    core that stalled at most 3 ms; the 1-process runs with the longest stalls (193 and 186 ms) closed no one.
  - **The server was as busy whether it closed or not** (1.2 to 1.4 cores in every run that closed, and in the
    runs at 4 and 8 processes at the same load that did not; 0.4 to 1.4 overall, low only when the load starved
    it; from `ps`, Granian's threads included), so its CPU share does not say why one run closes and another
    does not.

  Closes were likelier with 1 or 2 client processes (9 of 22 runs) than with 4 or 8 (0 of 10), and likelier
  at the lower loads, though they came at a load of 22 as well; why fewer client processes make them likelier,
  when the client's buffers stay empty either way, is open (not a client that cannot keep up: the 2-process
  clients were idle). A likely reading, not measured: creates are answered before they are delivered, so a
  burst leaves the server 1 to 2 s behind (the closing runs' p99), some 170 to 330 frames a socket at about
  166 creates a second, and the 256-frame send queue turns that backlog into a 1013 for nearly every subscriber
  at once. That is not the whole story: in the slow, load-starved runs the backlog was longer still (p99 12 s)
  and no socket closed, so there it waited before the send queues. With `REALTIME_SEND_QUEUE=4096` no socket closed in 4 runs
  (`..._client_processes_1_send_queue_4096`), which fits it. Filed with these numbers as Bug 17tnw2bt9pq: where
  the frames wait (the connection's writer, Granian's send) needs the server measured from inside. The bench
  keeps one client process by default: more hide the closes without explaining them.


**The busy bound** (100 sockets over 10 callers, 2 cycles x 3 runs, commit `fbd0e3e6`, load 4 to 6): all 600
subscriptions whose event ran past 5 s (a relation whose `get` policy takes 6 s) ended `error`, code `busy`,
at 5.01 s (p50; the slowest 5.02 s), and no socket closed. During each stall 10 healthy sockets subscribed to
the ordinary board received a tick in 9 to 10 ms, and a REST request answered in 3 to 7 ms. After the run the
server held nothing over its start (one task, 5 descriptors); that took 6.5 s, because the 6 s policy checks
of the last stall run to their end after the subscriptions they served have been refused. Limits: the stall is
an `asyncio.sleep` in a policy, which holds neither a database connection nor the CPU; a stall that does (a
slow query) is not measured here.

**Slow consumers** (10 sockets with a 4 KiB receive buffer that never read, beside 100 that do; 20,000
creates at 8 in flight per arm; each run pairs a control arm without the slow sockets on a server of its own,
in alternating order; commit `fbd0e3e6`, load 4 to 7): the server decided to close all 30 slow sockets with
1013 (counted per connection, by code; none for idling, the idle timeout being raised for every mode) by
6,100 creates in every run (read once per 100 creates, so exact to 100). The slow clients, reading at last,
found no close frame: the server gave up writing it to a client that does not read. The 100 healthy
subscribers lost nothing (no close, no incomplete round). Over the 6,100 creates the slow sockets were open
for, compared with the same creates of the control arm, run by run:

| Run (order) | Healthy events/s, slow / control | Median of the p50s, slow / control | Server CPU per event, slow / control |
|---|---|---|---|
| 1 (slow first) | 19,798 / 21,975 | 94.8 / 76.9 ms | 65.2 / 62.3 µs |
| 2 (control first) | 19,476 / 19,825 | 99.4 / 76.1 ms | 66.1 / 62.7 µs |
| 3 (slow first) | 19,888 / 20,137 | 112.7 / 79.4 ms | 65.9 / 63.2 µs |

While they were open (the slow arm serving 110 sockets to the control's 100, so this is the cost of having
them, of which serving 10 more sockets is a part) the slow sockets made the healthy subscribers' p50 23 to 42%
higher, with about 5% more
server CPU per event and a rate 1 to 10% lower; over all 20,000 creates, 70% of them after the slow sockets
were gone, the differences shrink (p50 79 to 89 against 72 to 80 ms, 63.9 against 62.7 µs).

**Soak, 600 s** (100 sockets over 10 callers; each second 5 replaced, every other one by dropping the TCP
connection without a close frame, 5 resubscribed on their socket, and one client that sends a subscribe and
drops at once; 20 creates a second; commit `fbd0e3e6`, load 4 to 6): 3,100 sockets opened and closed (1,800
aborted), 3,000 resubscribes, 600 clients dropped as they subscribed (attempts: the frame may not reach the
server), 12,000 creates and 1.2 million events delivered, with no error and no unexpected close. At most 100
subscriptions and 1 Hub key held at once; asyncio tasks 892 to 914 and file descriptors 121 to 127 over the
samples, with no drift. After the last socket closed the server held no connection, subscription or Hub key,
1 task and 6 descriptors over its counts before the first socket. Resident memory: 149.8 MiB before the first
socket, 173.5 at the first sample, between 123 and 150 for the rest of the run (mostly 143 to 148), 147.4 at
the last, 147.9 after the last close. The means of each 100 s of the run are 149.4 (146.7 without the first sample), 144.5, 142.2, 140.3, 142.6 and 146.3 MiB: a
trough and back, not a line. A straight line fitted to it says little (stored as `rss_trend`: from 5 minutes
on, +1.69 MiB a minute, standard error 0.44; the run before this one, at commit `7ed27b26` and fitted from 1
minute, -1.46). What the run shows is memory after it no higher than before it, and every count flat; ten
minutes do not settle a slow growth either way.

**Soak, one hour** (`bench/ladder/soak_monitor.py`, ticket 17tnw2bt8fk; the same load as the 600 s soak, for 65 minutes
with 5 of them warm-up; every 10 s it also samples the delivery queues, broker subscriptions and the p50 and p99 of every
delivery; results, summary, charts and analysis in `bench/ladder/soak-1h/`, measured at commit `8d198bc3`, load average
8 to 42 on 10 CPUs, inferred to be other agent sessions): **fail** on the criteria fixed before the results were read,
and not a leak. Every exact count stayed flat after warm-up: connections, subscriptions and Hub entries 95 to
101 with the churn, 1 Hub key, asyncio tasks 864 to 923, file descriptors 121 to 132, every subscription's and
connection's queue 0 or 1, and nothing held after the last close beyond the slack. Resident memory fell over the hour
(10-minute means 120 to 131, then 110 to 113 MiB; the smallest rise the last 30 minutes could show is 6.6 MiB). No
error, unexpected close, failed or 503 publish or server-decided close, 99.6% of the expected deliveries, none later
than 120 s. What failed is delivery latency and queue depth: in 15 episodes (18.5 of the 65 minutes with a p50 over 200 ms) the server's
delivery inbox backed up, to 806 publications and 62 s of latency at worst, and drained again, to a calm p50 of 14 ms
and p99 of 58 ms. The episodes follow the machine's load (24.3 on average in them against 14.9 outside; 6 of the 148
samples under 15 stalled), and while the inbox grew the server got 0.33 cores against 0.43 steady: the server's own CPU was low while work waited. That is consistent
with machine contention (CPU, and possibly memory or disk, which the run did not separate). Calm intervals show no
creep (post hoc), but the frozen latency criteria need a run on a quiet machine.

**Commit publishes with a subscriber** (`bench/ladder/commit_publishes.py`, in process, memory broker, 5
repeats, `results-commit-publishes.json` keys `paths/memory` and `paths-subscriber/memory`, run back to back
at load 7 to 8, commit `7ed27b26`). The subscriber shares the process and its loop with the writer:

| Rows in one commit | Commit, no subscriber | Commit, with one | All delivered (range) | CPU to delivery |
|---|---|---|---|---|
| 1 | 0.95 ms | 0.89 ms | 1.9 ms (1.9–2.0) | 1.4 ms |
| 100 | 26.3 ms | 27.2 ms | 86.9 ms (85.0–97.3) | 68 ms |
| 1,000 | 259 ms | 270 ms | 883 ms (843–903) | 699 ms |
| 5,000 (past the 1,000-row cap) | 1,317 ms | 1,327 ms | 1,968 ms (1,878–2,010) | 1,563 ms |

Each commit is one broker message. Past the cap the subscriber received its 1,000 events and no more. The
commit itself barely changes with a subscriber present; delivering to it costs about 0.5 ms of CPU an event
in this one process (the re-read as its receiver group, the query, the frame), which doubled the CPU of a
one-save commit taken with its delivery (604 to 1,182 µs). Peak resident memory of the process was 99.3 MiB without
and 110.2 MiB with, one process each; with one process per variant and peaks that vary by several MiB from run to run,
that is not shown to be the subscriber's cost.

## Rung 7: a signed-in page

**Bast serves 0.62 times FastAPI's requests per second** (median of nine CI runs, 0.595 to 0.673; "The baseline" below). In
the run closest to it: Bast 332 requests/s (p50 198 ms, p99 503 ms), FastAPI 533 (p50 110 ms, p99 598 ms). Where the
difference goes has not been profiled.

Rung 7 is rung 5's features (database, auth, organizations, audit; no jobs) plus `views`. It measures one
endpoint, `GET /orders`: a server-rendered HTML page of the first 25 orders of the manager's organization, signed in
by the session cookie the seed stores for the manager (`Cookie: __Host-bast_session=<id>`, a plain header over http
inside the Docker network). Per request both apps:

1. read the session cookie, take its sha256 and load the session joined to its user and the user's membership in the
   session's organization (one query), and check the absolute expiry, the idle timeout (30 minutes), `is_active` and
   the session generation;
2. write the session's last-seen time when it is more than a minute old (the reset before each measurement sets it to
   now, so a 15 s or 30 s measurement does not write it: the rung measures the read path, and the once-a-minute write,
   guarded so only one of a burst of requests makes it, is left out of the numbers);
3. list the orders through the same rules as rung 5's list (the organization, the staff policy, the clerk scope, a
   keyset page of 25 with a next-page cursor);
4. render `bench/ladder/templates/orders.html` (extending `layout.html`; Jinja2, autoescaped) and send it with
   `Content-Security-Policy`, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy` and
   `Cache-Control: no-store`.

Bast does it with a `@page("/orders")` handler that runs the `list_orders` action through the pipeline
(`page.run`, `via="page"`) and `page.render`. The FastAPI twin does it the typical-team way: a `Depends(current_viewer)`
that runs the session query with the async SQLAlchemy ORM session, the same query and scope as rung 5's list, and
`Jinja2Templates.TemplateResponse`. Both render the same template files, each compiled once (the twin's environment
has `auto_reload` off, as Bast's has outside `DEBUG`). The parity test compares the two pages
whole (but for Bast's kept trailing newline), the redirect to `/sign-in?next=...` without a cookie, the cleared cookie
for an unknown or ended session, the last-seen write and the 403 of a user no longer in the organization.

The CI gate runs every rung, and rung 7 is gated since the baseline of 17tnw2bx7wk. A rung added after a baseline is
listed in `UNBASELINED` (in `bench/ladder/report.py`; empty it in the re-baseline commit): `report check` prints a `NOTE`
and does not gate its ratio, though more than 1% non-2xx responses from either app still fails the run. Any other rung missing from the baseline (one a re-baseline left out, the top one included), or an endpoint missing from
a rung the baseline has, fails the run.

## The cache rung: cached against uncached (Bast against Bast)

This is not a rung of the ladder, has no FastAPI twin and is not part of the CI gate (`report check` refuses its
JSON). It answers one question about the `cache` feature: what does `Meta.cached` buy on a REST `get` and `list`?

What is compared: the same Bast app three ways, built from `bench/ladder/cache_app.py`. All three are rung 4's shop
(database, auth, organizations) with the `cache` feature on, the same `Order` model, policies, rows and routes. The
only difference is the model module: `orders_uncached.py` has no `Meta.cached`, `orders_cached.py` has
`Meta.cached = Cached(ttl=300)`.

| app | `Meta.cached` | store |
|---|---|---|
| `off` | no | memory (configured, unused) |
| `on-memory` | yes | memory |
| `on-redis` | yes | Redis 7 in the benchmark's Docker network |

Requests, as rung 4's manager in organization 1 (a bearer token and `X-Organization`; the policy runs on every call,
cached or not):

- `GET /api/orders?first=25`: the same list as rung 4's, one cache entry.
- `GET /api/orders/{id}`: one of orders 1 to 99 at random (`--rand-regex-url`), a hot set of 99 entries, so after
  the 5 s warm-up nearly every request is a hit. A hit rate of about 100% is the best case, not a typical one.

Every 200 also carries an `ETag`. The conditional request (`If-None-Match`, answered 304) is not measured here: it is
covered by `tests/bench/test_ladder_cache.py`, not timed.

Both numbers are warm (the cache is full when the measured run starts; the Redis store is flushed before each app's
turn and filled by the warm-up). A cold, all-miss run is not measured. The cache is never invalidated during a run (the
rung writes nothing), so there are no invalidation costs in these numbers either.

Run: `python -m bench.ladder.run --cache --runs N --duration S --connections C [--out bench/ladder/results-cache.json]`,
then `python -m bench.ladder.report write bench/ladder/results-cache.json` (it writes the `cache` block below). The
tests are `tests/bench/test_ladder_cache.py` (the apps build, list and get answer 200, a cached app serves hits: an
order changed straight in the database still reads the old way, the uncached app reads it fresh).

**These numbers are indicative only.** They are one run of 8 s per endpoint and app (not three runs of 15 s), made
while the machine was running at a load average of about 80 to 90 from other sessions, so every app's absolute
numbers are a fraction of the ladder's above, and the three apps took their turns at different moments of that load.
With one run there is no median to speak of. **Do not read a ratio from this block; rerun on a quiet machine
(`--runs 3 --duration 15`, as the ladder) before drawing a conclusion.** In particular the cached `get` below came out
slower than the uncached one. That is the noise: a cached `get` cannot be meaningfully faster or slower. The pipeline
loads the record and runs the policy before the cache is asked (the policy needs the record), and a generated `get`
only returns the record it was given, so a hit skips no database read: it saves rendering one record (about 30 to
40 µs) and costs about as much (the digests and the store read; one more round trip on Redis). Profiled in process
(memory store, 2000 requests each, CPU per request), the cached `get` was 11% cheaper and the cached `list` (25
rows, whose query a hit does skip) 21% cheaper; on Redis under load, `get` +8% and `list` -25%. Expect about 1.0
for `get` and a clear gain for `list`, larger on Postgres than on SQLite.

The run is also a best case for hit rate in a second way: one caller over a hot set of 99 ids. Action results are
cached per caller, so a real app's key space is callers times ids, and its hit rate (and the memory store's 10,000
entry cap) will look different. A multi-caller or cold-miss run would be the honest next data point.

<!-- cache:start -->
Run on 2026-12-06 on aarch64 (10 CPUs) at commit `34c9103 (dirty)` with `python -m bench.ladder.run --cache --runs 1 --duration 8 --connections 32`: the median of 1 measured runs of 8 s per endpoint and app (after a 5 s warm-up), each app under Granian with 1 worker. Ratios are the cached app divided by the uncached one (`off`): above 1 is better for req/s, below 1 for p99.

| endpoint | app | req/s | p99 (ms) | req/s ratio | p99 ratio | non-2xx |
|---|---|---:|---:|---:|---:|---:|
| GET /api/orders?first=25 | off | 194 | 460.4 | 1.00 | 1.00 | 0.0% |
| GET /api/orders?first=25 | on-memory | 301 | 542.1 | 1.55 | 1.18 | 0.0% |
| GET /api/orders?first=25 | on-redis | 242 | 1038.0 | 1.25 | 2.25 | 0.0% |
| GET /api/orders/{id} | off | 338 | 281.9 | 1.00 | 1.00 | 0.0% |
| GET /api/orders/{id} | on-memory | 171 | 1515.1 | (noise) | (noise) | 0.0% |
| GET /api/orders/{id} | on-redis | 185 | 540.6 | (noise) | (noise) | 0.0% |

- Machine: aarch64, 10 CPUs and 10.7 GiB in the Docker VM (Docker Desktop, kernel 7.0.12-linuxkit); host Darwin arm64
- Versions: Python 3.12.16; Bast 2.0.0.dev0; fastapi 0.165.2; starlette 1.10.0; granian 2.8.10; sqlalchemy 2.1.10; asyncpg 0.32.0; pyjwt 2.15.1; orjson 3.13.0; celery 5.7.0; psycopg2-binary 2.9.13; redis-py 8.2.0; Postgres 16.16 (Debian 16.16-1.pgdg13+1); Redis 7.4.12; oha 1.17.0; Docker 29.8.0
<!-- cache:end -->

## How it is run

`python -m bench.ladder.run --runs 3 --duration 15 --connections 64 --stretch` (`bench/run.sh` is a wrapper), then
`python -m bench.ladder.report write bench/ladder/results.json` rewrites the table above. Rung 6 was run on its own:
`--rungs 6 --runs 5 --jobs 10000` (`--jobs` is the number of approve requests per fill, not the number of jobs: the jobs queued are the 2xx subset), and
`report write` with `--marker rung6` wrote its block. The `Run on` line of the ladder block above is from before the
runner printed `--rungs`, `--jobs` and `--stretch`; regenerating it from a JSON that records those will add them.

- **Redis (rung 6).** The runner also starts a Redis 7 container on the same Docker network, and the apps use it as the
  queue (`QUEUE_DRIVER=redis` for Bast; Celery's broker and result backend). Redis is flushed between measurements.
- **Job phase (rung 6).** After the request measurement, per app and for each worker row: reset, fill the queue through
  the app's approve endpoint with no worker running, start one worker, wait until the job audit rows reach the expected
  count, stop the worker. The order of the two worker rows rotates with the run number, and the worker's CPU time is
  recorded per job. A fill that fails on a transport error is reset and tried once more; a second error fails the run. The run fails rather than record a partial number if the wait times out, the worker exits, the
  count overshoots, or any job did not succeed. Only approve is measured at rung 6: the list does not queue, so it would
  repeat rung 5.

- **Where it runs.** The development machine is macOS, so the run happens inside Docker Desktop's Linux VM (10 CPUs,
  10.7 GiB). One user-defined Docker network holds Postgres 16, one `python:3.12` container with this checkout mounted
  and installed, with the exact library versions of `uv.lock` (`INSTALL` in `bench/ladder/run.py`), that runs each app under Granian (1 worker), and the oha container
  (`ghcr.io/hatoo/oha:1.17.0`). `--network host` does not exist on Docker Desktop, so the shared network is used on
  Linux too (CI): one code path. Load generator, Postgres and the app share the VM's CPUs, so **absolute numbers are
  a laptop VM's; the comparison between the apps, run on the same data in the same VM, is the point.**
- **Order.** Per rung the schema (`panther migration:create` + `migration:run` from the Bast app of the rung) and the
  seed are made once. Then for each run every app takes a turn, and the order rotates between runs (run 1: Bast, FastAPI,
  stretch; run 2: FastAPI, stretch, Bast; ...) so no app always goes first. Each turn starts the app fresh, warms up
  5 s on each endpoint, resets the state, then measures one oha run per endpoint.
- **State.** Between measurements approved orders go back to pending, `bast_audit_entries` is truncated and `orders` is
  vacuumed, so every run starts from the same database.
- **Approve pool.** An order can only be approved once, and oha cannot walk ids in order, so it picks ids at random
  from a pool of pending orders (`--rand-regex-url`). The pool is sized to the run, not fixed:
  2 000 requests/s (a ceiling above anything measured) x (duration + warm-up) x 40, rounded up to 100 000: **1 600 000**
  here (`approve_pool` in the JSON). A random pick that lands on an order already approved in the same run is refused
  (403 from rung 3 up, a `denied` audit row at rung 5): under 1% of requests, the same for both apps, and visible in the
  per-run status codes in `results.json`. Rungs 1 and 2 have no such check.
- **Sessions (rung 7).** The seed stores a browser session for the manager and one for the clerk (fixed ids in
  `bench/ladder/common.py`, only their sha256 in `browser_sessions`), expiring ten years after the seed. The load sends
  the manager's. Between measurements their last-seen time is set to now.
- **Raw numbers.** `bench/ladder/results.json` is every run's requests/s, p50, p99 and status codes; the table's
  medians are recomputed from them.

## The CI gate

`.github/workflows/bench.yml` runs `--runs 3 --duration 15` (every rung, with the Redis container and the job phase)
on pull requests that touch `src/bast/**` or `bench/**`, as five shards on separate runners at the same time (see
"Shards" below). **It gates on Bast relative to FastAPI in the same run, not on
absolute numbers**: it fails when, at any rung and endpoint, Bast's median requests/s divided by FastAPI's is more than
**12%** below the same ratio in `bench/ladder/baseline.json`, or when, at rung 6 and either worker concurrency, Bast's
median jobs/s divided by Celery's is more than 12% below the baseline's. A rise of the p99 ratio of more than 15% is
printed as a `NOTE` and does not fail. A broken run (a rung and endpoint missing from either side, nothing compared,
either app's share of non-2xx responses up by more than a point) fails as before. The report's "Run on" line names the
runner's CPU model, so absolute numbers can be compared like with like by hand.

**The baseline** (17tnw2bx7wk, 2026-12-31) comes from nine `workflow_dispatch` runs of commit `ccdb796`, with the
library versions of `uv.lock` (FastAPI 0.165.1, Granian 2.8.9): Bast's code is main's at `e8ab5d1`. Each row is copied as
is from the run whose ratio was closest to that row's median of the nine, first attempts only; one row differs, below.
Before, most rows came from a single run, whose reading is often several percent off, and sometimes 12% or far more. `meta.sources` names the run behind each
row. `meta.machine` and `meta.versions` are run [52926987743](https://github.com/moluwole/Bast/actions/runs/52926987743)'s; the versions are the same in all nine,
the machines are not.

| Row | Before | Now | Change | The nine readings |
|---|---:|---:|---:|---|
| 1, quote | 1.057 | **1.251** | +18.4% | 1.222 to 1.353 |
| 2, list | 0.827 | **0.790** | -4.4% | 0.781 to 0.817 |
| 2, approve | 0.814 | **0.827** | +1.6% | 0.585 to 0.885 |
| 3, list | 0.974 | **0.929** | -4.7% | 0.870 to 0.965 |
| 3, approve | 0.973 | **0.969** | -0.5% | 0.866 to 1.012 |
| 4, list | 1.044 | **1.021** | -2.2% | 0.931 to 1.042 |
| 4, approve | 1.053 | **1.021** | -3.1% | 0.947 to 1.130 |
| 5, list | 0.943 | **0.960** | +1.9% | 0.872 to 1.007 |
| 5, approve | 0.920 | **0.856** | -7.0% | 0.788 to 0.940 |
| 6, approve | 0.983 | **0.915** | -6.9% | 0.888 to 1.011 |
| 7, signed-in page | none | **0.623** | new | 0.595 to 0.673 |
| Jobs/s, concurrency 1 | 0.708 | **0.701** | -0.9% | 0.683 to 0.787 |
| Jobs/s, concurrency 4 | 0.736 | **0.810** | +10.0% | 0.768 to 0.945 |

- **Approve got slower, and it is Bast.** Rungs 5 and 6 fell 7%. The owner accepted today's speed as the baseline, so that
  the check stops failing pull requests that changed nothing; the loss is written down here instead. Run
  [52915536544](https://github.com/moluwole/Bast/actions/runs/52915536544) split it: nine machines each measured rungs 5 and 6 with Bast of 17 December (`ed94c5a`)
  and of today, both with the locked libraries, and main with the newest libraries.

  | Row | Bast, 17 December to 31 December | The newest libraries against the locked ones |
  |---|---|---|
  | 5, approve | **-11.1%** (95%: -13.4 to -8.8) | -4.4% (-10.4 to +2.1) |
  | 6, approve | **-10.8%** (-14.8 to -6.6) | -0.5% (-2.8 to +1.9) |
  | 5, list | **-7.2%** (-9.3 to -5.1) | -5.2% (-10.7 to +0.6) |

  Bast was slower on all nine machines in every row. What the libraries cost an approve cannot be told from nothing: one
  machine makes most of it (without it, -1.7% at rung 5 and +0.1% at rung 6). For the list it may be real: eight of nine
  machines read lower, -3.0% (-6.2 to +0.2) without that machine. Bast's loss is larger than the fall in the table above,
  because the old baselines sat below what the December code reads here; they were taken with other library versions, from
  one run (rung 5) or three (rung 6).
- **Rung 1 rose because of the locked libraries, not Bast.** With the newest ones (FastAPI 0.170, Granian 3.0), five
  pull request runs of 30 and 31 December read 0.980 to 1.092 (six readings; runs [52748047261](https://github.com/moluwole/Bast/actions/runs/52748047261),
  [52840975071](https://github.com/moluwole/Bast/actions/runs/52840975071), [52841519897](https://github.com/moluwole/Bast/actions/runs/52841519897),
  [52860689707](https://github.com/moluwole/Bast/actions/runs/52860689707) and [52872910987](https://github.com/moluwole/Bast/actions/runs/52872910987)).
  Rung 1's limit is now 1.101. So **a `uv.lock` update to those versions needs a new baseline**: without one it will most
  likely fail rung 1. "To re-baseline" below says how; the run's NOTE on versions names what changed.
- **Jobs at concurrency 4 follow the runner's CPU**: 0.74 to 0.83 on an EPYC 7763, EPYC 9V74 or Xeon 8370C, 0.87 to 0.95 on
  the faster ones. The median of the nine, 0.894, was a fast runner's, and its limit would fail 7 of the 18 readings of this
  commit (the nine and the split run's nine). So this row is the run of the nine closest to the median of all 18 (0.807):
  none of them falls below its limit of 0.713. The cost: on the fastest runners (Xeon 6975P-C) a slowdown of the jobs must
  pass about 24% to be caught, and 18% to 22% on the other fast ones. On an EPYC 7763 only 4% to 12% of room is left, so if
  this row fails with no change to the jobs, look at the runner first.
- **The other rows have less room on some runners too.** On an EPYC 9V45, rung 4's list reads about 0.94, 4% above its
  limit, and rungs 5 and 6 typically 8% to 9%, rung 5's lowest single readings 3% to 4% (two to four readings each). The
  second attempt usually covers this; it can land on the same kind of runner.

No reading of this commit falls below the new limits on any other row, except one of ten at rung 2 approve (0.585).

**The approve misses of December (17tnw2bug9n).** PRs #144, #145 (bench files only) and #147 (docs only) failed the
gate on `POST /api/orders/{id}/approve` at rungs 3, 4, 5 or 6 by 12% to 16%, and re-runs passed. Over 300 bench.yml
runs (2026-12-05 to 2026-12-16):
- **No single merge caused it.** Grouped by the main commit each run measured, the approve ratio (rungs 3 to 6, each
  over its median) drifts from 1.03-1.04 on 2026-12-05/06 to 0.98-0.99 on 2026-12-11/14 and 0.94-0.96 on 2026-12-15/16.
  It recovers to 1.00-1.02 after #183 (the membership query built once). No merge moves it more than the noise, #143
  and #144 included. The list ratio drifts the same way, so the cost sits on the shared request path, and the drift
  shows on every CPU model alike (EPYC 7763 rung 3 approve 1.057 to about 1.00).
- **On Bast's side.** On EPYC 7763 between 2026-12-05/07 and 2026-12-13 on, Bast's median requests/s fell 6% at rung 3
  approve and 3% at rung 4, against FastAPI -1.4% and +0.3% (Vera). That fits the many feature merges of that week
  on the shared path, but it is a hypothesis, not a bisect.
- **The approve baselines sat high.** Against the readings since 2026-12-13, the 2026-12-06 baseline was 6.5% to 8.2%
  above the median at rungs 2, 3, 4 and 6 approve. So the gate tripped about 5% below where the code sat, not 12%.
  With main's baselines, 30% of those 114 runs tripped somewhere on rungs 2 to 6. With #185's rung 2 and rung 6
  values, 18% would trip; with rungs 3 and 4 re-taken as well, 6%. The rest is the tail noise that the second
  attempt deals with ("A second attempt on a fresh runner").
- **FastAPI was not pinned.** Until 17tnw2bx7wk the ladder installed `.[dev]` with pip, so the rival's version moved
  under the ratio (it now installs `uv.lock`'s versions):
  FastAPI 0.165.2 to 2026-12-08, 0.167.0 and 0.168.0 from 2026-12-11, and 0.168.1 from 2026-12-14. The per-run
  `meta.versions` record it.

The data (one row per run, shard and endpoint, with CPU model and commit) and the scripts behind these numbers are
kept with the ticket.

**Why a ratio and not absolute numbers.** Seven bench.yml runs on 2026-12-06 (runs 47628259521, 47629248492,
47630703962, 47632090645, 47633248200, 47636681660, 47638035812) landed on three CPU models, and the CPU alone moves
both apps' absolute numbers far past any useful tolerance. Bast's median requests/s:

| rung, endpoint | Intel Xeon 6975P (1 run) | AMD EPYC 9V74 (3 runs) | AMD EPYC 7763 (3 runs) |
|---|---:|---:|---:|
| 1, quote | 9,424 | 6,047 to 6,324 | 3,997 to 4,186 |
| 2, list | 856 | 720 to 781 | 572 to 588 |
| 3, approve | 528 | 375 to 462 | 350 to 371 |
| 5, approve | 368 | 285 to 338 | 258 to 266 |

Up to 2.3x between CPU models (rung 1), so a baseline from one runner would fail every run that lands on a slower
one. FastAPI moves with it, and the Bast/FastAPI ratio holds: no run falls more than 4.1% below a row's median except one
(rung 3 approve, 9.8% below on an EPYC 9V74, where that run's own three Bast runs spread from 339 to 421).

**Why 12%.** Against the committed baseline, the seven runs' requests/s ratios fall by at most 7.4% at every row but
one, and by 11.5% at rung 3 approve (the EPYC 9V74 run above). 12% passes all seven runs, on all three CPU models, and
still fails a change that costs Bast more than 12% of its speed against FastAPI. A tighter limit would need a quieter
runner (a fixed self-hosted machine), not a different number. The jobs/s ratio gets the same 12%: there is one CI run
of rung 6 so far, and inside it Bast's jobs/s fall run by run (154, 145, 139 at concurrency 1; 192, 184, 178 at 4)
while Celery's barely move, so the ratio of single runs spans 0.62 to 0.67 and 0.72 to 0.75, an 8% and 5% spread.
Revisit it once a few more runs exist.

**Why p99 does not gate.** Against the same baseline, the p99 ratio of the seven runs rose by up to 62% (rung 3 approve)
and by more than 15% at 16 of 54 row-runs. A p99 limit loose enough to pass that would catch nothing, so a rise beyond
15% is printed for a reader and the requests/s ratio carries the gate.

**What it cannot see.** A regression that slows Bast and FastAPI alike (the shared harness, Postgres, the Redis
container, a dependency both apps use such as SQLAlchemy or Granian) leaves the ratio unchanged and does not trip the
gate. Choosing the ratio over per-CPU absolute baselines was a judgement call, made because the bar the ladder is
read against is itself relative (Bast ahead of the typical-team FastAPI app at every rung); it can be overruled.

**Shards.** As one job the ladder took 44 to 47 minutes (rung 6 alone 23: six app turns of about 4 minutes, each a
45-second request measurement then a 10,000-job fill and drain at each worker concurrency), and every merge waited on
it. It now runs as five shards, each a `bench.ladder.run` of its own on its own runner:

| shard | flags | measures |
|---|---|---|
| rungs 1-3 | `--rungs 1-3` | rungs 1, 2 and 3 |
| rungs 4-5 | `--rungs 4-5` | rungs 4 and 5 |
| rung 6, requests and jobs at concurrency 4 | `--rungs 6 --job-concurrency 4` | rung 6's approve requests, jobs/s at 4 |
| rung 6, jobs at concurrency 1 | `--rungs 6 --job-concurrency 1 --jobs-only` | jobs/s at 1 |
| rung 7 | `--rungs 7` | rung 7's signed-in page (added with rung 7, after the timings below) |

The `ladder` job joins them with `python -m bench.ladder.report merge` (it refuses two shards measuring the same
rung, endpoint or job concurrency, and shards from different commits or settings), uploads the joined
`bench-results.json` and runs `check` once. **Every ratio is still Bast against its rival in one shard, on one
runner**, measured with the same procedure (each job measurement starts from its own reset); a shard only leaves
out the measurements of an app's turn that another shard takes. A shard that fails leaves a partial file, which
makes the joined run partial (`merge` fails and the joined file goes to `bench-results.partial.json`); a shard that
leaves nothing makes its rungs missing, which `check` fails on; either way the `ladder` job also fails when any
shard did not succeed. The report's "Run on" line names each runner's CPU model when the shards landed on
different ones. In the first three sharded runs of the branch (bench.yml runs 47712446315,
47713947408 and 47713957616, all workflow_dispatch) each shard ran for **10 to 15 minutes**, against 36 to 47 minutes
for the fifteen single-job runs before them (46 for run 47704903306, the last). With runners free the whole check
took **13.6 minutes** (the first run). The other two, dispatched together while other pull requests' CI held the
account's runners, waited for runners: their shards started up to 20 minutes late, and they took 22.5 and 45
minutes. Four runners per check instead of one makes that wait likelier when many pull requests run at once. Two
later runs (47719324654 and 47719343400, dispatched together at 23:58 UTC with other CI queued) again ran 10 to
14 minutes a shard but waited 7 to 30 minutes for runners, 36 and 47 minutes end to end: when the account's
runners are busy, the queue, not the ladder, sets the wall clock.

**It still catches a slowdown.** A throwaway commit (80d8d69, reverted by ec532f3) put a blocking 0.1 ms sleep in
Bast's rung 1 quote. Its run 47719343400 failed the gate on that row alone, with steady runs, so as a REGRESSION
and without a retry: `rung 1 POST /api/quote: Bast/FastAPI requests/s ratio 0.501 against a baseline of 1.178
(-57.5%)`. The clean run of the same code without it, 47719324654, passed every row on four CPU models (EPYC 9V74,
EPYC 7763, EPYC 9V45, Xeon Platinum 8370C) with no shard retried.

**Same ratios as one job.** On the same CPU model, a shard gives the ratios the single job gave: on an EPYC 7763,
rung 6 approve 0.99 (0.99 in run 47704903306), jobs/s at concurrency 1 0.66 (0.66) and at 4 0.73 (0.74). The baseline
was not re-taken for the split.

**Noisy runners.** Each run now lands on five runners, so it meets a noisy one more often. In the first three
sharded runs every shard on an AMD EPYC 9V74 was noisy, and two of them failed the gate on one row each (rung 5
approve -24%, rung 6 approve -27%), with runs spreading by 37% to 56% (max minus min over the median). `check` still
labels a too-slow row whose runs spread by more than **30%** for either app `NOISY`, but the label no longer decides
anything: the tails are wider than one draw can tell from a regression, on steady runs as well as spread ones (below).

**A second attempt on a fresh runner.** Since 17tnw2bug9n, `check --shard` exits **3** when too-slow rows are all
that is wrong with a shard (1 when anything is broken), and the `retry` job then measures that shard once more on a
runner of its own. Since 17tnw2bujpq a `triage` job picks those shards first (`report triage`, by the same rule) and
`retry` runs a leg for each of them only, so a clean run takes 7 jobs (5 shards, triage, ladder) instead of 11; the `ladder` job joins the second attempts apart (`retry-attempts.json` in the `bench-results`
artifact, next to the first attempts) and runs `check --retry`. **A row fails only when it is too slow in both
attempts**, or when its shard was not measured again. A row too slow only in the second attempt does not fail (its
first reading was within the limit). A broken shard (partial, rungs missing, a rise of non-2xx responses) is never
re-measured; it fails, and so does a second attempt that fails or is partial. The check's lines, both ratios of each
tripped row included, go to the job summary. Before this, a shard was measured again only when every too-slow row
was NOISY, on the same runner, and only the second draw counted.

Why, in numbers (300 bench.yml runs, 2026-12-05 to 2026-12-16; 114 since 2026-12-13, on rungs 2 to 6):
- **Single readings have heavy tails.** Since 2026-12-13 a row's readings sit within 2.3-3.5% (median absolute
  deviation) of its median, but its lowest fall 14% to 36% below. A run of PR #185 (baseline data only, no code
  change) read rung 4 approve 0.806 and rung 5 approve 1.221. With every row baselined at its own median, **8% of runs
  would still trip** somewhere.
- **The same runner is a poor second draw.** Of 8 same-runner retries whose first attempt tripped an approve or list
  row, 4 came back clean, while full re-runs (fresh runners) usually passed.
- **Simulated on those readings** (rows at their medians; a shard re-drawn from the readings of other runs):
  | rule | false alarm per run | catches a 12% / 15% / 20% drop of one row |
  |---|---|---|
  | one draw (before) | 8.7% | 53% / 86% / 96% |
  | the second draw counts | 0.4% | 26% / 73% / 91% |
  | geometric mean of the two | 1.6% | 41% / 80% / 94% |
  With each baseline 3% too high (a single dispatch run's error), the false alarms become 19.3%, 1.6% and 4.1%.
  Too slow in both attempts, per row, is the second rule applied row by row: the same catch rate. It was chosen over
  the geometric mean because it holds up better against baseline error and against one -36% reading (Vera,
  17tnw2bug9n). The cost: a drop of exactly 12% is caught about a quarter of the time. A real regression shows on
  every push to the pull request, while a tail reading does not.
- **The cost in time.** A clean shard costs nothing more since `triage` (17tnw2bujpq); before it, each spent about a
  minute in a `retry` leg of its own. A shard that trips is measured twice, 10 to 15 minutes more, at about the trip rate: 6% of runs with the baselines below, so 3% more runner time.

**Slow runners (17tnw2bujpq).** In December rung 1 (`POST /api/quote`) failed the gate on slow runners for every
branch: PR #198 failed both attempts, at 1.036 on an EPYC 7763 and 1.034 on an EPYC 9V74, against a baseline of 1.178
(the limit 1.037). Over 82 bench.yml runs (2026-12-16 to 2026-12-18, every shard):
- **Most of it was a stale baseline.** Rung 1's ratio stepped down on 2026-12-16, between about 09:00 and 13:00 UTC,
  on every CPU model: median 1.151 over 23 runs before, 1.077 over 43 runs from 21:00 on (Bast's absolute rate fell
  about 8%, FastAPI's about 3%). Main merged #179 and #181 in that window; it is not bisected. The 2026-12-06 baseline
  sat 9% above main, leaving the 12% limit about 3% of room. Rung 1 was then re-taken at 1.057. The
  dispatch runs of 2026-12-18 read a little lower again (Vera: about -1%, from the merges since), not bisected either.
- **A slow runner reads rung 1 a little low.** FastAPI's own rate measures the runner: rung 1's medians by CPU are
  3,450 requests/s on an EPYC 7763, 4,590 on a Xeon Platinum 8573C, 5,090 on an EPYC 9V74, 5,710 on a Xeon 6973P-C,
  7,520 on a Xeon 6975P-C and 7,890 on an EPYC 9V45. Since the step, runners below 0.75 of the median read a ratio of
  1.060 (13 runs, lowest 1.036), the others 1.088 (30 runs, lowest 1.038): about 2.5% lower.
- **Elsewhere slow runners are not the tail.** At rungs 2 to 6 and the jobs rows few runners fall below 0.75 of the
  median (0 to 9 of 82), and their ratios sit within a few percent of the median. The heavy tails (-13% to -40%) come
  from runners at normal speed, which the second attempt handles.

So **a slow runner cannot fail rung 1 on its own** (`SLOW_RUNNER` in bench/ladder/report.py). An attempt of rung 1
ran on a slow runner when FastAPI's median there is below **0.75** of its reference rate, and the ratio is at most
**15%** below the baseline (the limit plus about the slow runners' bias). The reference rates are `meta.reference_rates`
in the baseline: each row's rival median (FastAPI's requests/s, Celery's jobs/s), over those 82 runs then and over the
nine runs of the baseline since 17tnw2bx7wk (FastAPI's rung 1 is slower at its locked version: 4,169 against 5,131).
Nine runs are a weaker reference than 82, and none of them measured rung 1 on an EPYC 7763. Rung 1 too slow in both attempts, both on slow runners, prints `SLOW-RUNNER`, gets a warning annotation on the
run, and does not fail. One normal-speed attempt that is too slow, or a drop beyond 15%, still fails. Only rung 1 is
excused, because only there did the ratio follow the runner's speed over those 82 runs (correlation 0.73 with the log of FastAPI's
rate; -0.24 to +0.27 on the other rows). With the locked libraries jobs at concurrency 4 follow it as well; their baseline
allows for that instead ("The baseline" above). Nothing is excused when half or more of the first attempt's rows ran below 0.75 of
their reference (at most 3 of 12 did in those 82 runs, and 6 of 13 in run 52926987743 against the present rates, one row short of half;
one slow runner on the rungs 1-3 shard can account for up to 5): the rates, not the runners, moved (a slower FastAPI release
in `uv.lock`, or a slower harness), and a NOTE says to re-take them. Without `reference_rates`,
no runner counts as slow and the gate is as strict as before. Every too-slow line names the rival's rate, its share of
the reference and the runner's CPU model. `tests/bench/test_ladder_call_budget.py`, which counts Bast's Python calls
per request and so cannot be moved by a runner, is still the backstop.

What it costs and buys (Vera, 17tnw2bujpq), resampled from rung 1's 43 readings since the step, as two independent
runners per run, against a baseline at their median of 1.077 (against the re-taken 1.057, which sits below them, every
catch rate is lower: 12% / 15% / 20% caught 3% / 52% / 91% without the rule, 1% / 48% / 91% with it):
- **False alarms: none either way.** The limit was 0.948 and the lowest reading 1.036; slow runners read 1.060 (sd about
  0.014). With rung 1 re-baselined then, the rule had nothing left to clear, and it would not have saved #198 either: that
  run's second attempt was on an EPYC 9V74 at 0.97 of the reference, a normal runner. It is insurance against the next
  stale or high baseline pick, which is what failed rung 1 in December.
- **Catch rate on rung 1:** a drop of 12% is caught 17% of the time against 24% without it; 15% and beyond, 78% and
  100% either way. Elsewhere nothing changes. If the second attempt's runner tends to share the first's speed class
  (the data has too few pairs to say), the loss at 12% grows: about 14% against 28% at a correlation of 0.5.

**To re-baseline** (this is the full description; other places point here):
1. **Where.** Dispatch bench.yml (`workflow_dispatch`) on main, or on a branch whose `src/bast` is the same as main's. A
   pull request that updates `uv.lock` takes its new baseline on its own branch, because main does not have the new versions
   yet. Never use numbers of a branch that changes Bast: they would record its own slowdown as normal. If an update also
   needs a change in Bast, merge that change first; when it cannot work with the old versions, the owner decides.
2. **How many.** At least five runs, better nine, all of one commit and with the same `meta.versions`. Start them one after
   another: GitHub keeps one waiting run per branch, and a newer one replaces it. Use each run's `bench-results.json` (the
   `bench-results` artifact), not the second attempts.
3. **Rows.** Per row (a rung and endpoint, or a jobs row), take the median of the runs' ratios and copy the row as is, both
   apps, from the run closest to it. If more than one reading of this same code falls below a row's new limit, the row needs
   another choice, with the reason written down (jobs at concurrency 4 above).
4. **`meta`.** Take all of it (versions, commit, date, machine, settings) from one of the new runs, without `shards`. Work out
   `meta.reference_rates` again from the same runs: the median of the rival's rate per row. Name the run behind each row, and
   the runs behind the rates, in `meta.sources`. A test fails when a rate is missing.
5. **Compare with the old baseline.** Set each row beside its old value. Where Bast fell, find out why (the versions, or
   Bast's own code) and get the loss accepted by the owner: a new baseline makes it normal.
6. **Around it.** Empty `UNBASELINED` when the new baseline has its rungs, and rewrite "The baseline" above, losses included.

To re-take only some rows, with the versions unchanged: replace those rows, their reference rates and their sources, and leave
the rest of the file as it is. A `uv.lock` update that changes a version the bench records needs all rows re-taken.

A failed run is not lost: the results gathered so far are written next to `--out` as `<name>.partial.json` (for
example `bench/ladder/results.partial.json`), marked `"partial": true` with the error in `meta`, and `--out` is left
unchanged. A finished run deletes a stale partial file. CI uploads each shard's files as the `bench-results-<shard>`
artifact; a joined run with a partial shard is `bench-results.partial.json` in the `bench-results` artifact. `report check` treats a partial run (or a partial baseline) as broken and compares nothing.

## Profile next

Slowest rung relative to FastAPI: **rung 5, `POST /api/orders/{id}/approve`** (0.64 of FastAPI's requests/s; the rung 5 list is
almost as far behind at 0.66, and the p99 ratios are the worst of the ladder at rungs 4 and 5). One Bast run was profiled with
`py-spy record --subprocesses -r 250 -f raw` (15 s, Granian worker under the same oha load; py-spy installed in the
`python:3.12` container, started with `--cap-add SYS_PTRACE`). Share of the worker's samples, cumulative (includes
the awaited queries):

1. **Caller resolution, 41%** (`bast/doors.py:70` via `run_caller_steps` at `doors.py:78`): two serial ORM queries before
   the action starts. The user load in `_resolve_user` (`bast/auth/request.py:111-114`, 23% with `AuthStep.resolve` at
   `auth/request.py:46`) and the membership load for `X-Organization` (`bast/organizations/request.py:49-50`, 17%), each
   through `Query.first` (`bast/models/query.py:128`, 30% in all) and the SQLAlchemy `AsyncSession.execute` greenlet
   bridge (`sqlalchemy/util/concurrency.py:203`, 3.6% of samples in its own time). The ladder's own step from rung 2
   to rung 3 says the same.
2. **Opening the context and loading the record, 14% each** (`open_context` at `bast/_context.py:124` with the session scope
   at `bast/database/session.py:47-50`, 8.5%; `_load_records` at `bast/pipeline.py:119` through `DatabaseRecords.load`,
   `bast/database/records.py:14`, and `Model.find_or_fail`, `bast/models/base.py:189`): a third round trip, and
   building the `where` conditions (`Query.where` at `bast/models/query.py:96`, 7.5%) on every call.
3. **The audit write, 14%** (`_write_audit` at `bast/pipeline.py:159` into `DatabaseAuditSink.record`,
   `bast/audit.py:131-138`): its own session, an INSERT and a second commit after the action's commit. The typical-team
   twin does the same insert but not through the model layer.

By own time, the single biggest line is not Bast code: `asyncio/selector_events.py:1075` (socket write, 19% of samples;
the round trips above are mostly waiting on this), so **the lever is fewer round trips and less ORM per request**
(for instance resolving user, membership and the record in one query, or caching the user for the token's lifetime,
and writing the audit row without a session of its own). Nothing has been tuned yet.

## Caller resolution, step 1 (one lookup, one query)

Step 1 of the request-session work (commit `2527944`): the user, the membership and the `X-Organization` check are
resolved in one lookup session with one query, instead of two serial ORM queries. The ladder was re-run at rungs 2 to 5 the way Phase 1
ran it (same Docker Desktop VM and laptop, `python -m bench.ladder.run --runs 3 --duration 15 --connections 64
--rungs 2-5`, 3 runs of 15 s per endpoint and app, medians). Raw numbers: `bench/ladder/results-caller-step1.json`;
the Phase 1 numbers (the table above) stayed in `bench/ladder/baseline.json`, which this run did not replace (it
covers rungs 2 to 5 only; the baseline is now a CI-runner run, see "The CI gate"). Rung 1 was not re-run: step 1 does not touch it.

Ratios are Bast divided by FastAPI (above 1 is better for req/s, below 1 for p99). "Phase 1" is the ratio of the
table above, "change" is this run's ratio minus Phase 1's.

| rung | endpoint | Bast req/s | FastAPI req/s | req/s ratio | Phase 1 | change | Bast p99 (ms) | FastAPI p99 (ms) | p99 ratio | Phase 1 | change | ahead (req/s) | ahead (p99) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|
| 2 | GET /api/orders?first=25 | 1,941 | 2,298 | 0.84 | 0.90 | -0.05 | 122.6 | 121.3 | 1.01 | 1.25 | -0.24 | no | no |
| 2 | POST /api/orders/{id}/approve | 1,746 | 1,824 | 0.96 | 0.96 | -0.00 | 129.7 | 154.3 | 0.84 | 0.89 | -0.05 | no | yes |
| 3 | GET /api/orders?first=25 | 1,222 | 1,350 | 0.91 | 0.71 | +0.20 | 183.4 | 183.9 | 1.00 | 1.39 | -0.40 | no | yes |
| 3 | POST /api/orders/{id}/approve | 1,111 | 1,236 | 0.90 | 0.78 | +0.12 | 167.4 | 168.7 | 0.99 | 1.13 | -0.13 | no | yes |
| 4 | GET /api/orders?first=25 | 1,154 | 1,257 | 0.92 | 0.67 | +0.24 | 215.4 | 183.3 | 1.17 | 1.67 | -0.50 | no | no |
| 4 | POST /api/orders/{id}/approve | 1,027 | 1,160 | 0.89 | 0.68 | +0.21 | 179.7 | 189.2 | 0.95 | 1.27 | -0.32 | no | yes |
| 5 | GET /api/orders?first=25 | 1,169 | 1,217 | 0.96 | 0.66 | +0.30 | 208.1 | 192.8 | 1.08 | 1.64 | -0.56 | no | no |
| 5 | POST /api/orders/{id}/approve | 727 | 895 | 0.81 | 0.64 | +0.17 | 257.1 | 237.4 | 1.08 | 1.25 | -0.17 | no | no |

What it says, plainly:

- **Bast is still behind on requests/s in all 8 rows**, by 4% to 19%. It is ahead on p99 in 4 of 8 rows
  (rung 2 approve, rung 3 list and approve, rung 4 approve; the rung 3 margins are under 1%, so those are ties) and
  level within about 1% in a fifth (rung 2 list, p99 ratio 1.01), and ahead on both in none. Phase 1 had it behind on both in every row from rung 3 up.
- Rungs 3 to 5 moved the most: the requests/s ratio went from 0.64-0.78 to 0.81-0.96 (+0.12 to +0.30), and the p99
  ratio from 1.13-1.67 to 0.95-1.17. The largest remaining gaps are **rung 5 approve (0.81, 19% fewer requests/s,
  p99 8% higher)** and the rung 4 list (p99 17% higher).
- Rung 2 has no caller step, so it should not have moved. It did: the list went from 0.90 to 0.84 and approve stayed
  at 0.96. Bast's own rung 2 list number fell 4% (2,029 to 1,941) while FastAPI's rose 2%; that is the size of the
  run-to-run noise of this setup, so read rung 2 as unchanged, not as a regression.
- FastAPI's own numbers drifted between the two runs: requests/s by up to about 7% (rung 5 list 1,312 to 1,217), p99
  by more (largest moves: rung 3 list 143.7 to 183.9 ms, +28%; rung 5 list 154.6 to 192.8 ms, +25%). Part of the rise in the ratios, for instance the rung 5 list's +0.30, is
  FastAPI slowing down, not Bast speeding up. The p99 ratios carry more noise than the requests/s ratios; read them
  as direction, not size. The FastAPI version also differs: 0.165.1 in this run, 0.165.0 in Phase 1 (Starlette and the
  rest as in Phase 1).
- Single laptop VM, one run of 3 x 15 s per row, other Docker containers on the machine idle: indicative only. The
  Phase 1 run was on a dirty tree (`c19ca87 (dirty)`); this one is on a clean `2527944`.

### Profile after step 1

One Bast run profiled at rung 5, `POST /api/orders/{id}/approve`, the same way as above (`py-spy record --subprocesses
-r 250 -f raw`, 15 s, Granian worker under oha load, 4,186 samples; the load ran at about 635 requests/s with py-spy
attached). Shares are of all the worker's samples, cumulative (they include the awaited queries):

1. **Caller resolution, 15.0%** (`bast/doors.py:70` via `run_caller_steps` at `doors.py:84`, 12.5%): almost all of it
   is the one lookup, `OrganizationStep.resolve` at `bast/organizations/request.py:42` (9.5%, of which
   `resolve_headers` at `organizations/request.py:58`, 9.1%); the token step is small (`AuthStep.resolve`,
   `auth/request.py:60`, 2.8%). In Phase 1 this was 41%.
2. **Loading the record, 9.1%** (`_load_records` at `bast/pipeline.py:131` through `DatabaseRecords.load`,
   `bast/database/records.py:14`, and `Model.find_or_fail`, `bast/models/base.py:189`): a round trip of its own, in
   its own session. Phase 1: 14%.
3. **The audit write, 8.5%** (`_write_audit` at `bast/pipeline.py:171` into `DatabaseAuditSink.record`,
   `bast/audit.py:138`): its own session, an INSERT and a second commit. Phase 1: 14%.

`Session.flush` (17.2% cumulative) is not ranked because it is not one cost: it spans the action's own write and
the audit commit, so its parts already sit in the audit line and the action's transaction.

Next below them: opening the context (`open_context`, `bast/_context.py:124`, 5.7%), and the ORM flush and commit of
the action's own write (`Session.flush`, `sqlalchemy/orm/session.py:4626`, 17.2% in all, shared with the audit
commit). By own time, the largest line is still the socket write (`asyncio/selector_events.py:1075`, 8.8%). Phase 1
shares were taken the same way but over a different sample set, so compare the order and size, not the decimals.

### Verdict

**Gap remains at rungs 2-5.**

Bast is behind on requests/s in every row (4-19%, widest at rung 5 approve) and ahead on both measures in none. Step 1
closed about half to nine tenths of the Phase 1 requests/s gap at rungs 3 to 5, and p99 is now ahead in 4
of 8 rows (level, within about 1%, in a fifth), so the owner can weigh whether approach C (one session per request) is worth its cost; on these numbers
it is still the only listed lever for "faster at every rung".

## Caller resolution, step 2 (one session per request)

Task 1 of the one-session plan (commit `da178e8`, clean tree): each REST request uses one database session. The
caller lookups and the action share one transaction, the audit row is written in a second transaction on the same
session, and the body is read before a connection is taken. The ladder was re-run at rungs 2 to 5 exactly as step 1
ran it (same Docker Desktop VM and laptop; `python -m bench.ladder.run --runs 3 --duration 15 --connections 64
--rungs 2-5`, 3 runs of 15 s per endpoint and app, medians; FastAPI 0.165.1 as in step 1). Raw numbers:
`bench/ladder/results-caller-step2.json`. Phase 1 stays in `bench/ladder/baseline.json`, which this run does not
replace; rung 1 was not re-run.

Ratios are Bast divided by FastAPI (above 1 is better for req/s, below 1 for p99). "Phase 1" and "step 1" are those
runs' ratios, "change" is this run's ratio minus theirs. "level" means within 1% of FastAPI (ratio 0.99 to 1.01).

| rung | endpoint | Bast req/s | FastAPI req/s | req/s ratio | Phase 1 | change | step 1 | change | Bast p99 (ms) | FastAPI p99 (ms) | p99 ratio | Phase 1 | change | step 1 | change | ahead (req/s) | ahead (p99) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|
| 2 | GET /api/orders?first=25 | 1,925 | 2,273 | 0.85 | 0.90 | -0.05 | 0.84 | +0.00 | 100.7 | 112.2 | 0.90 | 1.25 | -0.36 | 1.01 | -0.11 | no | yes |
| 2 | POST /api/orders/{id}/approve | 1,698 | 1,820 | 0.93 | 0.96 | -0.03 | 0.96 | -0.02 | 88.0 | 147.2 | 0.60 | 0.89 | -0.29 | 0.84 | -0.24 | no | yes |
| 3 | GET /api/orders?first=25 | 1,405 | 1,366 | 1.03 | 0.71 | +0.32 | 0.91 | +0.12 | 116.8 | 152.9 | 0.76 | 1.39 | -0.63 | 1.00 | -0.23 | yes | yes |
| 3 | POST /api/orders/{id}/approve | 1,256 | 1,198 | 1.05 | 0.78 | +0.27 | 0.90 | +0.15 | 116.5 | 175.0 | 0.67 | 1.13 | -0.46 | 0.99 | -0.33 | yes | yes |
| 4 | GET /api/orders?first=25 | 1,330 | 1,249 | 1.07 | 0.67 | +0.39 | 0.92 | +0.15 | 118.7 | 177.3 | 0.67 | 1.67 | -1.00 | 1.17 | -0.51 | yes | yes |
| 4 | POST /api/orders/{id}/approve | 1,178 | 1,147 | 1.03 | 0.68 | +0.35 | 0.89 | +0.14 | 117.6 | 182.0 | 0.65 | 1.27 | -0.62 | 0.95 | -0.30 | yes | yes |
| 5 | GET /api/orders?first=25 | 1,328 | 1,259 | 1.06 | 0.66 | +0.39 | 0.96 | +0.09 | 118.5 | 193.9 | 0.61 | 1.64 | -1.03 | 1.08 | -0.47 | yes | yes |
| 5 | POST /api/orders/{id}/approve | 872 | 875 | 1.00 | 0.64 | +0.36 | 0.81 | +0.18 | 140.6 | 242.1 | 0.58 | 1.25 | -0.67 | 1.08 | -0.50 | level | yes |

What it says, counted from the table:

- **requests/s: Bast is ahead in 5 of 8 rows** (rung 3 list and approve, rung 4 list and approve, rung 5 list; the
  smallest margin is +2.7%, rung 4 approve), **level in 1** (rung 5 approve, 872 against 875, ratio 0.997) and
  **behind in 2**, both at rung 2: the list 0.85 (15% fewer requests/s) and approve 0.93 (7% fewer).
- **p99: Bast is ahead in all 8 rows**, by 10% (rung 2 list) to 42% (rung 5 approve); none level.
- Ahead on both measures: 5 of 8 rows (rung 3 list and approve, rung 4 list and approve, rung 5 list). Rung 5 approve
  is level on requests/s and ahead on p99. Rung 2 is ahead on p99 only.
- The "change" columns are differences of the unrounded ratios, so a cell can differ by 0.01 from the difference of the
  two rounded ratios shown (rung 4 list and rung 5 list: +0.39 here, +0.40 from the rounded figures).
- Against step 1, Bast's requests/s rose 13% to 20% at rungs 3 to 5 (rung 3 list +15.0%, approve +13.0%; rung 4 list
  +15.3%, approve +14.6%; rung 5 list +13.6%, approve +19.9%) and its p99 fell 30% to 45% (rung 5 approve 257.1 to
  140.6 ms). Rung 2 did not move beyond noise (list 1,941 to 1,925, approve 1,746
  to 1,698; -0.8% and -2.7%), but its p99 fell 17.8% (list) and 32.2% (approve) against step 1 with no relevant
  code change, so p99 noise is large and rung 2 "ahead on p99" is weak evidence. So **the rung 2 gap is unchanged and is not a caller-resolution gap**: nothing in
  rung 2 resolves a caller, and Bast was behind there in Phase 1 and step 1 as well.
- FastAPI's own drift between this run and the step-1 run: requests/s moved by at most 3.4% (rung 5 list +3.4%,
  1,217 to 1,259; rung 3 approve -3.1%, 1,236 to 1,198; rung 5 approve -2.3%, 895 to 875; the rest within 1.2%). p99 moved more: rung 3 list -16.9%
  (183.9 to 152.9 ms), rung 2 list -7.5%, rung 2 approve -4.6%, rung 3 approve +3.7%, the rest within 3.8%. So the
  requests/s ratios are only slightly flattered or hurt by FastAPI drift, while part of the p99 ratio improvement at
  rung 3 list is FastAPI getting faster (-16.9%), not Bast. Even so, Bast's own p99 fell at every rung
  from 3 up, by 30% or more.
- Single laptop VM, one run of 3 x 15 s per row, other Docker containers on the machine idle: indicative only.
  Differences of a few percent are noise, which includes rung 5 approve being "level" (it could as easily read 0.96
  or 1.03 on another run) and the +2.7% to +6.5% leads at rungs 3 to 5 (a lead of that size is not proven either).
  The ladder was not run on a GitHub runner.

### Profile after step 2

One Bast run profiled at rung 5, `POST /api/orders/{id}/approve`, the same way as in step 1 (`py-spy record
--subprocesses -r 250 -f raw`, 15 s, Granian worker under oha load, py-spy installed in the `python:3.12` container
started with `--cap-add SYS_PTRACE`, 4,334 samples; the load ran at about 733 requests/s with py-spy attached).
Shares are of all the worker's samples, cumulative (they include the awaited queries):

1. **Caller resolution, 16.3%** (`bast/doors.py:70`, via `run_caller_steps` at `doors.py:84`, 15.2%): almost all of it
   is the one lookup, `OrganizationStep.resolve` at `bast/organizations/request.py:42` (11.9%, of which
   `resolve_headers` at `organizations/request.py:58`, 11.6%); the token step is small (`AuthStep.resolve`,
   `bast/auth/request.py:60`, 3.2%). Step 1: 15.0%; Phase 1: 41%. The share did not fall; the whole request
   got faster (requests/s +20%), so this is a share of a smaller total.
2. **The audit write, 8.6%** (`_write_audit` at `bast/pipeline.py:174` into `DatabaseAuditSink.record`,
   `bast/audit.py:139`): an INSERT and a second commit, now on the request's session. Step 1: 8.5%.
3. **Loading the record, 6.7%** (`_load_records` at `bast/pipeline.py:134` through `DatabaseRecords.load`,
   `bast/database/records.py:14`, and `Model.find_or_fail`, `bast/models/base.py:189`). Step 1: 9.1%.

`Session.flush` (17.8% cumulative, `sqlalchemy/orm/session.py:4626`) is not ranked, as in step 1: it spans the
action's own write and the audit commit. Next below them: opening the context (`open_context`,
`bast/_context.py:131`, 6.6%). By own time, the largest lines are the socket write
(`asyncio/selector_events.py:1075`, 8.2%) and the idle thread-pool worker (`concurrent/futures/thread.py:90`, 8.0%,
not request work); the Granian process frame itself is 10.7%. Shares of different sample sets are comparable in
order and size, not in decimals.

### Verdict

**Gap remains at rung 2 (requests/s: list 0.85, approve 0.93); rungs 3-5 are level or ahead within single-run noise.**

(Brief's wording: "gap remains at rungs …" or "no gap at rungs 2–5". The first applies, at rung 2 only. Rung 5 approve
is level on requests/s, not ahead, and ahead on p99.) Rungs 3 to 5, the
rungs the caller work targets, went from behind on requests/s in every row to level or ahead within single-run noise
in all 6 (the leads are +2.7% to +6.5%, rung 5 approve 0.997), and ahead on p99 in all 6. The p99 gains at rungs 3-5
(Bast's own p99 30-45% lower than in step 1) are of the same order as the unexplained rung 2 p99 swing between the
same two runs (-17.8% list, -32.2% approve, with no relevant code change), so read them as direction, not size. Rung
2, where there is no caller step, is still behind on requests/s (15% on the list, 7% on approve) though ahead on p99;
closing it is outside this plan.

## Rung 2: request overhead

Rung 2 (`database` only: no caller step, no audit log) was 15% (list) and 7% (approve) behind FastAPI after step 2.
Nothing in rung 2 resolves a caller, so the gap was somewhere else. This section says where it was, what changed, and
what the ladder shows now. The A/B numbers are in the description of
[pull request 38](https://github.com/moluwole/Bast/pull/38).

### Where the gap was

- **Not round trips.** Postgres with `log_statement=all`, one request each, both apps: the list is BEGIN, SELECT,
  COMMIT (FastAPI ends with ROLLBACK) and approve is BEGIN, SELECT, UPDATE, COMMIT. Each request uses one connection
  checkout. `tests/bench/test_ladder_request_cost.py` now pins these counts for both apps.
- **Worker CPU.** Both Granian workers ran CPU-bound (about 108% of a core). Worker CPU per request under oha
  (64 connections) was 0.59 against 0.48 ms on the list (+22%) and 0.61 against 0.52 ms on approve (+17%). Bast's
  list also cost Postgres more CPU per request (0.12 against 0.07 ms), from connection churn (533 against 51 new
  connections in one 10 s run).
- **How it was measured.** Both apps were loaded in one process and alternated in 50-request batches, and CPU time was
  summed per app. Separate runs in the Docker VM swing by about ±20% (the VM's vCPUs land on performance or efficiency
  cores), so they could not show changes of a few percent.
- **What Bast spent more on** (py-spy and cProfile):
  - Serialization: each of the 25 rows was validated and dumped on its own, then orjson ran over the dicts.
  - Three extra asyncio tasks per request (shields).
  - Three or four extra crossings into SQLAlchemy's greenlet: pinning a connection, an explicit BEGIN, and closing
    both the session and the connection.
  - Small fixed costs: audit inputs dumped with no audit sink, the caller-lookup machinery with no caller step
    installed, and a filter error built eagerly on every query.

### What changed (approved by the owner before it was built)

- **Serialization.** The REST door writes a record, or a page of one model, straight to JSON with pydantic's
  `dump_json`. A page is one validation and one dump (adapters are cached per model). The bytes are those of
  `orjson.dumps(to_jsonable(...))` (tested).
- **Tasks.** There is no shielded task for an audit when no audit sink is installed. There is no double shield around
  `release_request`, and no final close of a request session that is already closed.
- **Session.** No explicit BEGIN: the transaction begins with the first statement. A session with no transaction
  closes without a greenlet bridge.
- **Connection pinning (behaviour change).** The request session holds one connection for the
  whole request only when an audit hook is installed, so that the audit entry follows the action on the same
  connection. Without an audit hook, the transaction takes the connection with its first statement and returns it at
  commit, as FastAPI's session-per-request does. Either way a request still checks out at most one connection.
- **Small costs.** Audit inputs are dumped only when an audit sink exists. With no caller step installed, the request
  gets the anonymous caller directly. Filter errors are built only when they are raised.
- **The FastAPI twin.** Its `Order` now declares `customer = relationship()` with a foreign key, as Bast's `Order` has
  its `customer` belongs-to. SQLAlchemy processes that relationship on every flush, so like is now compared with like.
  This makes FastAPI's side slightly more expensive, which is part of the FastAPI drift below.

In-process CPU per request, Bast divided by FastAPI (the paired measurement above), before and after:

- List: 1.15–1.26 before, 0.98–1.01 after.
- Approve: 1.16–1.28 before, about 1.05 after.

That was measured before the twin gained its relationship.

### Ladder

Commit `c66fd6d` (clean tree). The same three commits were later rebased onto the new `perf/caller-resolution`
unchanged. The run used `python -m bench.ladder.run --runs 3 --duration 15 --connections 64 --rungs 2-5` (3 runs of
15 s per endpoint and app, medians, FastAPI 0.165.1). It ran in the same Docker Desktop VM as step 2, with no other
benchmark containers running. Raw numbers are in `bench/ladder/results-rung2-overhead.json`.

The table shows Bast divided by FastAPI (above 1 is better for req/s, below 1 for p99). "Step 2" is the ratio in
"Caller resolution, step 2", and "change" is this run's ratio minus that one. "Level" means within 1% (a ratio of 0.99
to 1.01).

| rung | endpoint | Bast req/s | FastAPI req/s | req/s ratio | step 2 | change | Bast p99 (ms) | FastAPI p99 (ms) | p99 ratio | step 2 | change | ahead (req/s) | ahead (p99) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|
| 2 | GET /api/orders?first=25 | 2,146 | 2,214 | 0.97 | 0.85 | +0.12 | 106.4 | 117.5 | 0.90 | 0.90 | +0.01 | no | yes |
| 2 | POST /api/orders/{id}/approve | 1,750 | 1,807 | 0.97 | 0.93 | +0.04 | 109.6 | 149.5 | 0.73 | 0.60 | +0.14 | no | yes |
| 3 | GET /api/orders?first=25 | 1,492 | 1,296 | 1.15 | 1.03 | +0.12 | 186.7 | 175.7 | 1.06 | 0.76 | +0.30 | yes | no |
| 3 | POST /api/orders/{id}/approve | 1,225 | 1,124 | 1.09 | 1.05 | +0.04 | 143.9 | 207.0 | 0.69 | 0.67 | +0.03 | yes | yes |
| 4 | GET /api/orders?first=25 | 1,390 | 1,220 | 1.14 | 1.07 | +0.07 | 193.4 | 177.1 | 1.09 | 0.67 | +0.42 | yes | no |
| 4 | POST /api/orders/{id}/approve | 1,139 | 1,104 | 1.03 | 1.03 | +0.00 | 176.4 | 197.0 | 0.90 | 0.65 | +0.25 | yes | yes |
| 5 | GET /api/orders?first=25 | 1,344 | 1,240 | 1.08 | 1.06 | +0.03 | 123.0 | 187.4 | 0.66 | 0.61 | +0.05 | yes | yes |
| 5 | POST /api/orders/{id}/approve | 880 | 884 | 1.00 | 1.00 | -0.00 | 160.8 | 242.6 | 0.66 | 0.58 | +0.08 | level | yes |

What it says, counted from the table:

- **Rung 2 is still behind on requests/s, by 3% on both endpoints** (ratio 0.969 on the list and 0.969 on approve).
  That is not level. It was 0.85 and 0.93 after step 2. Bast's own requests/s rose 11.5% on the list (1,925 to
  2,146) and 3.0% on approve (1,698 to 1,750). Rung 2 stays ahead on p99 (0.90 and 0.73).
- **Requests/s across all rows: Bast is ahead in 5 of 8 rows**, rungs 3 and 4 on both endpoints and the rung 5 list
  (the smallest lead is +3.1%, rung 4 approve). It is **level in 1** (rung 5 approve, 880 against 884, ratio 0.995)
  and **behind in 2** (both at rung 2).
- **p99: Bast is ahead in 6 of 8 rows and behind in 2**, the rung 3 list (1.06) and the rung 4 list (1.09). Both
  were ahead after step 2 (0.76 and 0.67). This is the cost of the pinning change. It was checked with an A/B at the
  rung 4 list, 3 interleaved runs of 15 s each:

  | variant | req/s | p50 (ms) | p99 (ms) | new connections per run |
  |---|---|---|---|---|
  | unpinned (this change) | 1,385–1,461 | 39.7–40.2 | 145–185 | 20–35 |
  | pinned (step 2) | 1,381–1,391 | 43.9–44.4 | 114–116 | 182–232 |
  | FastAPI | 1,242–1,293 | 47–48 | 172–189 | 154–541 |

  Holding the connection for the whole request keeps more connections busy at once. That gives a shorter tail but
  costs CPU in overflow connections opened and closed. Holding it only for the transaction is cheaper and gives a
  lower p50, with a tail like FastAPI's. Taking the connection eagerly without pinning it did not shorten the tail
  (p99 141–257 ms), so the tail follows how many connections stay busy, not when one is taken. The owner chose to
  keep the change. Rung 5 has the audit log, so it still pins, and its p99 is unchanged.
- **Ahead on both measures: 3 of 8 rows** (rung 3 approve, rung 4 approve, rung 5 list).
- **FastAPI's drift against the step 2 run**, which includes its new `customer` relationship:
  - requests/s: rung 3 approve -6.2%, rung 3 list -5.1%, rung 4 approve -3.7%, rung 2 list -2.6%; the other four rows
    are within 2.3%.
  - p99: rung 3 approve +18.3%, rung 3 list +14.9%, rung 4 approve +8.2%, rung 2 list +4.8%; the other four rows are
    within 3.4%.

  So part of the rise in the requests/s ratio at rung 3 is FastAPI getting slower. Bast's own requests/s rose at the
  rung 3 list (+6.2%), the rung 4 list (+4.5%) and the rung 5 list (+1.2%), and fell at rung 3 approve (-2.5%) and
  rung 4 approve (-3.3%). The approve falls are of the same size as FastAPI's falls in this run (-6.2% and -3.7%).
- Single laptop VM, one run of 3 × 15 s per row: indicative only. Differences of a few percent are noise. That
  includes rung 2's 3% gap and rung 5 approve being "level". It was not run on a GitHub runner.

### The list's remaining gap: garbage collection

After the changes above, the list was still about 3% behind under the server, though level in-process. Measurements
under the server (Granian, oha, 64 connections, 10 s, interleaved runs):

- **Not the wire or the I/O threads.** The two apps' responses are byte-identical, headers included. CPU on
  Granian's Rust threads was the same for both (25–28 µs per request). The difference was on the Python thread:
  453–465 µs per request for Bast against 431–438 µs for FastAPI.
- **Garbage collection.** A `gc.callbacks` timer showed Bast spending 61–63 µs per request in the collector against
  FastAPI's 38–44 µs. Bast ran about 1.7× FastAPI's gen-0 and gen-1 collections and 56 full collections against 32,
  with heaps of the same size (about 100k objects). There was no cyclic garbage in either app, and each request's own
  allocation footprint was the same when run one at a time.
- **Why.** At each collection Bast's young generation held about 22 `Order` instances, their SQLAlchemy
  `InstanceState`s and 13 asyncpg records per request; FastAPI's held none. FastAPI validates its rows into the
  response and drops them before any further suspension. Bast kept them alive across the COMMIT round trip, because
  the REST door serialized only after the pipeline had committed. With 64 requests in flight, those row graphs filled
  the young generation, triggered collections, and were traversed by every one of them.

**Fix (approved by the owner):** `run_action` takes an optional `render`, applied inside the action's context right
after `handle` returns. The REST door passes its JSON writer. The rows are dropped before the commit is awaited, and
the transaction and connection stay open for the serialization, as FastAPI's do.

One behaviour change: a result that cannot be serialized now fails the action (rolled back, audited "failed"), where
before it was committed behind a 500. `tests/test_request_session.py` pins this, and the test fails on the previous
code. GraphQL and code-level `run_action` are unchanged.

Effect under the server (3 interleaved rounds each, main-thread CPU per request; "before" is commit `35b3799`):

| | list | approve |
|---|---|---|
| FastAPI | 439–461 µs | 488–500 µs |
| Bast before | 454–470 µs | 505–537 µs |
| Bast with early rendering | 417–425 µs | 504–511 µs |

Bast's GC time fell to 43 µs per request (FastAPI: 36–45). On approve the change makes no difference: one row is not
enough to matter, and approve's remaining 2–4% is the flush listeners described above.

### Ladder after early rendering

Commit `0e6bced` (clean tree), the same command and VM as above. Raw numbers are in
`bench/ladder/results-rung2-render.json`. "Before" is the run in the table above (`results-rung2-overhead.json`).

| rung | endpoint | Bast req/s | FastAPI req/s | req/s ratio | before | change | Bast p99 (ms) | FastAPI p99 (ms) | p99 ratio | before | change | ahead (req/s) | ahead (p99) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|
| 2 | GET /api/orders?first=25 | 2,325 | 2,149 | 1.08 | 0.97 | +0.11 | 113.1 | 130.9 | 0.86 | 0.90 | -0.04 | yes | yes |
| 2 | POST /api/orders/{id}/approve | 1,652 | 1,824 | 0.91 | 0.97 | -0.06 | 111.4 | 146.1 | 0.76 | 0.73 | +0.03 | no | yes |
| 3 | GET /api/orders?first=25 | 1,485 | 1,347 | 1.10 | 1.15 | -0.05 | 174.5 | 175.0 | 1.00 | 1.06 | -0.07 | yes | level |
| 3 | POST /api/orders/{id}/approve | 1,260 | 1,146 | 1.10 | 1.09 | +0.01 | 161.5 | 190.4 | 0.85 | 0.69 | +0.15 | yes | yes |
| 4 | GET /api/orders?first=25 | 1,405 | 1,113 | 1.26 | 1.14 | +0.12 | 182.8 | 259.1 | 0.71 | 1.09 | -0.39 | yes | yes |
| 4 | POST /api/orders/{id}/approve | 1,175 | 1,099 | 1.07 | 1.03 | +0.04 | 166.0 | 199.5 | 0.83 | 0.90 | -0.06 | yes | yes |
| 5 | GET /api/orders?first=25 | 1,418 | 1,214 | 1.17 | 1.08 | +0.08 | 113.7 | 188.7 | 0.60 | 0.66 | -0.05 | yes | yes |
| 5 | POST /api/orders/{id}/approve | 896 | 815 | 1.10 | 1.00 | +0.10 | 145.7 | 263.7 | 0.55 | 0.66 | -0.11 | yes | yes |

What it says, counted from the table:

- **Requests/s: Bast is ahead in 7 of 8 rows and behind in 1, rung 2 approve (0.91).** The targeted A/B above shows
  early rendering does not slow approve, so that row's drop from 0.97 is this run's noise; approve's real gap is the
  2–4% of CPU described above. Bast's approve runs were 1,746, 1,652 and 1,601 req/s, and FastAPI's 1,840, 1,824 and
  1,686.
- **Rung 2 list is ahead: 2,325 against 2,149 req/s (ratio 1.082).** It was 0.97 before. Bast rose 8.4%
  (2,146 to 2,325) and FastAPI drifted -2.9%.
- **p99: Bast is ahead in 7 of 8 rows and level in 1**, the rung 3 list (174.5 against 175.0 ms, ratio 0.997). The
  rung 3 and rung 4 lists, behind in the run above (1.06 and 1.09), are level and ahead here (1.00 and 0.71). Part of
  the rung 4 list's p99 swing is FastAPI's (+46.3%, 177.1 to 259.1 ms).
- **Ahead on both measures: 6 of 8 rows**, every row except rung 2 approve (req/s) and the rung 3 list (p99 level).
- **FastAPI's drift against the run above:**
  - requests/s: rung 4 list -8.7%, rung 5 approve -7.8%, rung 3 list +3.9%, rung 2 list -2.9%; the other four rows are
    within 2.1%.
  - p99: rung 4 list +46.3%, rung 2 list +11.4%, rung 5 approve +8.7%, rung 3 approve -8.0%; the other four rows are
    within 2.3%.

  The large leads at the rung 4 list (1.26) and rung 5 approve (1.10) are therefore partly FastAPI being slower in
  this run.
- **Disturbed runs.** This run had some: rung 3 approve run 3 (Bast 891, FastAPI 770 req/s) and rung 4 list run 1
  (Bast 1,210, FastAPI 971). Medians absorb a single bad run, but differences of a few percent here are noise. Single
  laptop VM, indicative only; not run on a GitHub runner.

### Verdict

**Rung 2 list is now ahead of FastAPI (1.08 on requests/s, ahead on p99). Rung 2 approve is still behind**: by 2–4%
of worker CPU in the targeted A/B, and 0.91 on requests/s in a noisy ladder run (0.97 in the run before).

The approve gap is Bast's flush listeners: write tracking (`is_modified`) and the tenancy and reference checks.
Those are Core guarantees and were left as they are. Rungs 3–5 are ahead on requests/s in this run, and ahead or
level on p99.

## Rung 2: the approve path

After "Rung 2: request overhead", rung 2 approve was still 2–4% behind FastAPI on worker CPU. This section narrows it.
The ladder could not be run cleanly for this work: other sessions kept the Docker VM busy (host load average 3–5).
So the evidence here is targeted A/B measurements; the ladder run is recorded with that caveat.

### Where the remaining cost was

Counted with cProfile per approve request (call counts are exact even when timings are noisy):

- Bast made fewer Python calls than FastAPI overall (1,962 against 2,008), but about 90 more inside SQLAlchemy.
- **The record lookup.** `find_or_fail(id)` went through the general query path. `limit(1)` built a second `Query`,
  an `ORDER BY id` was added to a primary-key lookup, and the rows went through a list. FastAPI runs
  `WHERE id = … LIMIT 1`.
- **The flush listeners.** The `before_flush` tenancy and reference checks walk every new and dirty object, even in an
  app without `organizations`, where no model is tenant-scoped and neither check can apply. The `after_flush` write
  tracking (`is_modified`) and `save()`'s own flush are the rest.

Switching pieces off one at a time (throwaway experiments, not shipped) could not separate them from the machine's
noise individually (each within ±10%).

### What changed (behaviour-preserving)

- **`find` / `find_or_fail`** build one statement: the same scoped and tenant-filtered `WHERE`, `LIMIT 1`, and no
  `ORDER BY` (ids are unique). `find_or_fail` raises the same `NotFound`. A test pins the SQL shape and the scoping.
- **The `before_flush` listener** returns after its read-only check when the `organizations` feature is off
  (`registry.has_tenants()`), since no model is then tenant-scoped. With `organizations` on, nothing changes; a test
  pins that the reference check still refuses another organization's customer.

Not changed, because they are Core guarantees: write tracking after each flush, the tenancy and reference checks with
`organizations` on, and `save()` flushing so that ids, timestamps and constraint errors appear at `save()`.

### Measured

| measure | before (PR #38, measured at `4b6bae8`) | after (measured at `e3dacf7`; code identical to `acb6629` on master) | FastAPI |
|---|---|---|---|
| Python calls per approve (cProfile) | 1,962 | 1,915 | 2,008 |
| paired in-process CPU, sequential, Bast ÷ FastAPI (median of 200 batch pairs, 3 runs) | 1.033–1.037 | 1.006–1.009 | 1 |
| server, main-thread CPU per approve (Granian, 64 connections, clean rounds) | 505–512 µs | 496–507 µs | 484–488 µs |
| server, rung 5 approve main-thread CPU (no-regression check) | 1,083–1,100 µs | 1,057–1,107 µs | 1,084–1,112 µs |

- **Garbage collection is level on approve** (33.0 against 31.2–33.7 µs per request), unlike the list before its fix.
- **In-process, approve is now level** (within 1%).
- **Under the server, about 2% of main-thread CPU remains.** It could not be located at this machine's noise level.
  What is known to remain is the write tracking and `save()`'s flush (one more crossing into SQLAlchemy's greenlet than
  FastAPI's commit-only path).

### Ladder (disturbed run)

Commit `e3dacf7` (code identical to `acb6629`, its rebase onto master), same command as above, raw numbers in `bench/ladder/results-rung2-approve.json`. The host's load
average stayed at 3–5 from other sessions throughout, and per-run spreads reach 15–30% (rung 5 approve: Bast 882, 692
and 746 req/s; FastAPI 873, 760 and 873). Ratios are against the "Ladder after early rendering" run.

| rung | endpoint | Bast req/s | FastAPI req/s | req/s ratio | before | Bast p99 (ms) | FastAPI p99 (ms) | p99 ratio |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 2 | GET /api/orders?first=25 | 2,289 | 2,263 | 1.01 | 1.08 | 117.2 | 109.8 | 1.07 |
| 2 | POST /api/orders/{id}/approve | 1,758 | 1,794 | 0.98 | 0.91 | 101.0 | 156.8 | 0.64 |
| 3 | GET /api/orders?first=25 | 1,365 | 1,286 | 1.06 | 1.10 | 168.0 | 193.4 | 0.87 |
| 3 | POST /api/orders/{id}/approve | 1,085 | 1,135 | 0.96 | 1.10 | 177.0 | 199.2 | 0.89 |
| 4 | GET /api/orders?first=25 | 1,479 | 1,250 | 1.18 | 1.26 | 180.8 | 159.7 | 1.13 |
| 4 | POST /api/orders/{id}/approve | 1,230 | 1,061 | 1.16 | 1.07 | 144.6 | 213.9 | 0.68 |
| 5 | GET /api/orders?first=25 | 1,225 | 1,044 | 1.17 | 1.17 | 167.7 | 233.6 | 0.72 |
| 5 | POST /api/orders/{id}/approve | 746 | 873 | 0.86 | 1.10 | 209.2 | 250.5 | 0.84 |

- **Do not read this table as a result, in either direction.** Every row moved by more than this branch's code could
  explain, the favourable rows as much as the unfavourable ones:
  - in Bast's favour: rung 2 approve 0.91 to 0.98, rung 4 approve 1.07 to 1.16;
  - against it: rung 3 approve 1.10 to 0.96, rung 5 approve 1.10 to 0.86.

  None of these moves is evidence either way.
- **What the targeted check covers.** It checked rung 5 approve only, and found this branch level with FastAPI and with
  PR #38 there. Rung 3 approve was not checked separately. Its path differs from rung 2's only by the caller lookup,
  which this branch does not touch.
- **Re-run first.** The ladder should be re-run on a quiet machine (or the CI runner) before any row of this table is
  quoted.

### Verdict

**Rung 2 approve is level with FastAPI in-process (CPU ratio 1.006–1.009), and about 2% behind on worker CPU under
the server (496–507 against 484–488 µs).** Rung 2 list is ahead (see above). The remaining approve difference is in
Core guarantees: write tracking and `save()` flushing.

## 0001 baseline (history): Bast vs FastAPI on the shop

A first baseline, recorded for this release. Core sets **no performance target**; this exists so
later releases can be compared with it. The headline: **Bast is slower than the hand-written
FastAPI equivalent**, by 24 to 30% in requests per second, with p50 29 to 41% higher and p99
60 to 63% higher (numbers below; single run per app, oha/Postgres/apps on one laptop). That is the cost of the generic pipeline (request resolution, input
validation, policy and scope lookup, a Context per request, an ORM unit of work, audit and event
plumbing) against code that issues exactly the queries it needs. We have not profiled it yet.

This section is kept as history. It was produced by a `bench/run.sh` and `bench/seed.py` that no longer exist: the
ladder above replaced them (`bench/run.sh` now just starts `python -m bench.ladder.run`). The hand-written app it
compared against is still `bench/fastapi_shop.py`, now the "stretch" line at rung 5.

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


### What each side does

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
bus, no pydantic response validation (it writes JSON directly, with orjson until 17tnw2bu3tw and with pydantic_core's `to_json` since, as Bast does), no
GraphQL door, no `via`/actor bookkeeping beyond the audit columns it writes, and no input redaction
in the audit `inputs`. It is the fastest straightforward way we know to do the same work by
hand, and a team would normally write less of it carefully. What Bast does not do that a
production app might: no response caching, no connection pool tuning, no multi-worker setup.

### How the load is generated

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

### Reading the numbers

Bast gives up 30% (list) and 24% (approve) of the FastAPI app's throughput, and adds 14 to 17 ms
at p50 and 64 to 82 ms at p99 under 64 concurrent connections on one worker. The shape is the same
on both endpoints, which suggests per-request framework overhead rather than any one query, but
we did not profile, so that is a guess. Where the time goes is the first question for the next
performance task; nothing here has been tuned.

The Bast commit is `b68f0af` plus uncommitted edits to `README.md` and `pyproject.toml` only
(the `dirty` mark); `src/` is identical at 0596829 (`git diff b68f0af 0596829 -- src/` is empty).
