"""Run the benchmark ladder: every rung's Bast app and FastAPI twin under the same load.

    python -m bench.ladder.run --runs 5 --duration 30 --connections 64 [--rungs 1-7] [--jobs 10000] [--stretch]
                               [--job-concurrency 1,4] [--jobs-only]
                               [--out bench/ladder/results.json]

Needs Docker and nothing else (this module uses only the standard library, so any Python 3.12 will do).
Everything runs inside one throwaway Docker network, the same way on Linux and on Docker Desktop
(which has no `--network host`):

  - Postgres 16 (one container) and Redis 7 (one container: rung 6's queue, for both apps),
  - `python:3.12` with this checkout mounted and installed, with the exact library versions of `uv.lock`
    (`INSTALL`: an outside release cannot move a result; updating the lock can): runs the schema
    (`panther migration:create` + `migration:run` from the Bast app of the rung), the seed and each app
    under Granian with 1 worker,
  - oha (`ghcr.io/hatoo/oha:1.17.0`), one container per measurement.

Per rung: the schema and seed are made once. Then, for each of `--runs` runs, every app takes a turn
(the order rotates from run to run, so no app always goes first): start the app, 5 s warm-up on each
endpoint, reset the state (approved orders back to pending, audit table emptied, vacuum), then one
measured oha run of `--duration` seconds per endpoint. The JSON has, for each rung, endpoint and app,
the raw numbers of every run; `bench.ladder.report` takes medians from them and writes RESULTS.md.

Rung 6 (approve queues a "notify customer" job) measures its requests the same way, with no worker
running, then job throughput in the same app turn, for each worker concurrency in JOB_CONCURRENCY:
reset (Redis flushed too, and a Postgres CHECKPOINT), fill the queue through the app with `oha -n JOBS`
on approve (once more after a reset if the fill hit transport errors), start one worker process (Bast's
`panther worker`, or Celery for the FastAPI twin), wait until every 2xx approve's job has written its
audit row, stop the worker. Jobs/s = (rows - 1) / (last created_at - first created_at), so worker startup
and the wait's polling are not in the number. The order of the concurrencies rotates from run to run, as
the apps do. Worker CPU per job is the worker process's utime + stime (`/proc/<pid>/stat`) from when its
pid file appears to the end of the drain, over the jobs. Those runs go under a top-level `jobs` key:
`{"concurrency N": {app: {"runs": [{"jobs_per_s", "jobs", "seconds", "started", "cpu_ms_per_job"}]}}}`.

One run can be one shard of the ladder (bench.yml runs its shards on separate runners at the same time, then
`bench.ladder.report merge` joins them): `--rungs` picks the rungs, `--job-concurrency` picks rung 6's worker
concurrencies (a subset of JOB_CONCURRENCY), and `--jobs-only` (with `--rungs 6` alone) makes rung 6 measure job
throughput only, with no request results, so another shard can own rung 6's requests. Each number is measured
with the same procedure as in a full run (every job measurement starts from its own reset); a shard only leaves
out the measurements of the app's turn that another shard takes.

A run that fails still writes what it gathered, with `"partial": true` in its meta (and the error), next
to `--out` with `.partial` before the extension (`results.json` gives `results.partial.json`): a failed
run never replaces a complete file, and CI keeps the artifact. A run that finishes removes a stale partial
file. `bench.ladder.report check` treats a partial file as a broken run.

Rung 7 (a signed-in HTML page) measures `GET /orders` alone, sending the manager's seeded session cookie
(`Cookie: __Host-bast_session=...`, a plain header over http inside the network). Its reset also sets the
sessions' last-seen time to now, so every measurement starts from the same point of the once-a-minute
last-seen write.

`--stretch` adds the hand-tuned `bench/fastapi_shop.py` as a third app at rung 5.

`--cache` runs the cache rung instead of the ladder (see `bench.ladder.cache_app`): Bast against Bast, the same
rung-4 shop with `Meta.cached` off, on with the memory store and on with Redis, measuring the list and the get.
It is not part of the ladder or of the CI gate and writes its own file (default bench/ladder/results-cache.json).
"""

import argparse
import json
import math
import platform
import secrets
import shlex
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from types import FrameType
from typing import Any, Final

from bench.ladder import common
from bench.ladder.report import summarise

ROOT: Final = Path(__file__).resolve().parents[2]
PG_IMAGE: Final = "postgres:16"
PY_IMAGE: Final = "python:3.12"
OHA_IMAGE: Final = "ghcr.io/hatoo/oha:1.17.0"
REDIS_IMAGE: Final = "redis:7"
UV_VERSION: Final = "0.11.21"
"""The uv that reads the lock, as in .github/workflows/ci.yml."""
LOCKED: Final = "/tmp/bench-locked.txt"
"""The lock's `dev` extra as pip reads it, inside the container: outside /work, which is this checkout."""
_PIP: Final = "pip install -q --disable-pip-version-check"
INSTALL: Final = " && ".join((
    f"{_PIP} uv=={UV_VERSION}",
    f"uv export -q --locked --extra dev --no-emit-project -o {LOCKED}",
    f"{_PIP} --require-hashes -r {LOCKED}",
    f"{_PIP} --no-deps -e .",
))
"""Installs what `uv.lock` names, by hash, then Bast from this checkout. `--locked` stops when the lock is behind
pyproject.toml. pip installs, not `uv sync`, so the apps start with the image's own Python."""
PORT: Final = 8000
WARMUP_SECONDS: Final = 5
RPS_CEILING: Final = 2000
"""A generous guess of the fastest approve rate; sizes the pool."""
POOL_SAFETY: Final = 40
"""Pool = ceiling x duration x this. A random pick lands on an order approved earlier in the run with
probability (approved so far) / pool, so this keeps those refused repeats to about 1 percent."""
POOL_STEP: Final = 100_000
DB_URL: Final = "postgresql+asyncpg://postgres:bench@pg:5432/bench"
REDIS_URL: Final = "redis://redis:6379/0"
JOB_RUNG: Final = 6
"""The rung whose approve queues a job (and so the one with a job-throughput phase)."""
PAGE_RUNG: Final = 7
"""The rung of the signed-in HTML page (rung 5's features plus `views`, no jobs)."""
JOB_CONCURRENCY: Final = (1, 4)
"""Jobs at once in the one worker process of each job measurement (the order rotates by run: `concurrency_order`)."""
MIN_JOBS: Final = 2
"""The smallest `--jobs`: a rate needs two jobs."""
JOBS: Final = 10_000
"""Approves per queue fill (`--jobs`): the jobs a worker drains in one measurement."""
JOB_POLL_SECONDS: Final = 1.0

QUOTE_BODY: Final = '{"symbol":"BAST","quantity":3}'


def log(message: str) -> None:
    print(f"== {message}", flush=True)


def sh(*cmd: str, check: bool = True, timeout: float | None = None) -> str:
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if check and done.returncode != 0:
        raise RuntimeError(f"{shlex.join(cmd)}\nexit {done.returncode}\n{done.stdout}\n{done.stderr}")
    return done.stdout.strip()


def pool_size(duration: int) -> int:
    """Pending orders in the approve pool for runs of `duration` seconds (a multiple of POOL_STEP)."""
    wanted = RPS_CEILING * (duration + WARMUP_SECONDS) * POOL_SAFETY
    return max(POOL_STEP, math.ceil(wanted / POOL_STEP) * POOL_STEP)


def approve_regex(pool: int) -> str:
    """A regex for the ids of the pool (APPROVE_FIRST_ID.., a multiple of POOL_STEP of them) for oha."""
    first_prefix = common.APPROVE_FIRST_ID // POOL_STEP
    prefixes = "|".join(str(first_prefix + i) for i in range(pool // POOL_STEP))
    assert len(str(first_prefix)) == 2 and first_prefix + pool // POOL_STEP <= 100, "pool too large for the id regex"
    digits = len(str(POOL_STEP)) - 1
    return f"({prefixes})[0-9]{{{digits}}}"


def jobs_per_s(count: int, first: datetime, last: datetime) -> float:
    """Jobs per second from `count` job audit rows written from `first` to `last`: the count - 1 gaps
    between them over the time they span (the first job's own run is before `first`)."""
    seconds = (last - first).total_seconds()
    if count < 2 or seconds <= 0:
        raise ValueError(f"jobs/s needs two rows apart in time, got {count} over {seconds} s")
    return (count - 1) / seconds


def expected_jobs(status: Mapping[str, int]) -> int:
    """The jobs a fill queued: its 2xx approves (from oha's `statusCodeDistribution`); a refused
    approve (an order picked twice) queues nothing."""
    return sum(n for code, n in status.items() if code.startswith("2"))


class FillTransportError(ValueError):
    """A queue fill in which some requests ended in a transport error (worth one retry)."""


def fill_jobs(fill: Mapping[str, Any]) -> int:
    """The jobs a queue fill (oha's JSON) queued: its 2xx approves. Raises ValueError when a request
    ended in a transport error (the server may have queued a job the count would miss) or when fewer
    than two jobs were queued (no rate to measure)."""
    errors: Mapping[str, int] = fill.get("errorDistribution") or {}
    if errors:
        raise FillTransportError(f"the fill had transport errors: {dict(errors)}")
    expected = expected_jobs(fill["statusCodeDistribution"])
    if expected < 2:
        raise ValueError(f"the fill queued {expected} jobs: {fill['statusCodeDistribution']}")
    return expected


def parse_outcomes(rows: str) -> dict[str, int]:
    """psql's `outcome|error|count` rows of the job audit as {"outcome[ error]": count}."""
    out: dict[str, int] = {}
    for row in rows.splitlines():
        outcome, error, count = row.split("|")
        out[f"{outcome} {error}" if error else outcome] = int(count)
    return out


def check_drain(expected: int, count: int, settled: int, outcomes: Mapping[str, int]) -> None:
    """Raise ValueError unless the drain is complete: exactly `expected` job audit rows, the same count
    one poll later (`settled`: nothing still running or queued), and every row a success."""
    if settled != count:
        raise ValueError(f"the job audit was still growing: {count} rows, then {settled}")
    if count != expected:
        raise ValueError(f"expected {expected} jobs, the audit has {count}")
    if dict(outcomes) != {"succeeded": expected}:
        raise ValueError(f"expected {expected} succeeded jobs, the audit has {dict(outcomes)}")


def job_window(row: str) -> tuple[int, datetime | None, datetime | None]:
    """(count, first, last) from psql's `count|epoch|epoch` row of the job audit rows (empty epochs: no rows)."""
    count, first, last = row.split("|")

    def moment(epoch: str) -> datetime | None:
        return datetime.fromtimestamp(float(epoch), UTC) if epoch else None

    return int(count), moment(first), moment(last)


def job_timeout(expected: int) -> float:
    """Seconds to wait for `expected` jobs: two minutes, plus the jobs at 20 a second (far below either
    worker's rate), so a stuck worker fails the run instead of hanging it."""
    return 120 + expected / 20


def concurrency_order(number: int, concurrency: tuple[int, ...] = JOB_CONCURRENCY) -> tuple[int, ...]:
    """`concurrency` (JOB_CONCURRENCY by default) rotated by the run `number` (0-based), as the apps rotate:
    run 1 is 1 then 4, run 2 is 4 then 1, and so on, so no concurrency always goes first in an app's turn."""
    turn = number % len(concurrency)
    return concurrency[turn:] + concurrency[:turn]


def cpu_ticks(stat: str) -> int:
    """utime + stime (clock ticks) from a `/proc/<pid>/stat` line. The comm field, in parentheses, may hold
    spaces and parentheses itself, so the fields are counted from the last ")": state is the first after it,
    utime the 12th and stime the 13th (fields 14 and 15 of proc(5))."""
    fields = stat.rpartition(")")[2].split()
    return int(fields[11]) + int(fields[12])


def cpu_ms_per_job(start: int, end: int, clock_ticks: int, jobs: int) -> float:
    """Milliseconds of CPU per job from the worker's ticks at `start` and `end` (`clock_ticks` a second)."""
    if jobs < 1:
        raise ValueError(f"CPU per job needs jobs, got {jobs}")
    return (end - start) / clock_ticks * 1000 / jobs


def worker_command(app: str, concurrency: int) -> str:
    """The shell command that runs one worker process of `app` at `concurrency` jobs at once."""
    if app == "bast":
        return f"APP_MODULE=bench.ladder.bast_app:from_env panther worker --concurrency {concurrency}"
    if app == "fastapi":
        base = "celery -A bench.ladder.celery_app:celery worker --without-heartbeat --without-gossip --without-mingle"
        return f"{base} --pool solo" if concurrency == 1 else f"{base} --pool threads --concurrency {concurrency}"
    raise ValueError(f"no worker for {app!r}")


def worker_commands(concurrency: tuple[int, ...] = JOB_CONCURRENCY) -> dict[str, dict[str, str]]:
    """The exact worker command of each app at each of `concurrency` (recorded in meta)."""
    return {f"concurrency {c}": {app: worker_command(app, c) for app in ("bast", "fastapi")} for c in concurrency}


def job_meta(rungs: list[int], concurrency: tuple[int, ...], jobs_only: bool) -> dict[str, Any]:
    """The job-phase settings of a run, for its meta: the worker concurrencies rung 6 measures at, whether
    rung 6 measures job throughput only (no request results), and the exact worker commands (when rung 6 runs)."""
    meta: dict[str, Any] = {"job_concurrency": list(concurrency), "jobs_only": jobs_only}
    if JOB_RUNG in rungs:
        meta["worker_commands"] = worker_commands(concurrency)
    return meta


def parse_jobs(text: str) -> int:
    """`--jobs`: a whole number of approves per fill, at least MIN_JOBS."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--jobs must be a whole number, got {text!r}") from None
    if value < MIN_JOBS:
        raise argparse.ArgumentTypeError(f"--jobs must be at least {MIN_JOBS}, got {value}")
    return value


def parse_job_concurrency(text: str) -> tuple[int, ...]:
    """`--job-concurrency`: a comma-separated subset of JOB_CONCURRENCY, returned in JOB_CONCURRENCY's order."""
    try:
        values = [int(part) for part in text.split(",")]
    except ValueError:
        values = []
    if not values or len(set(values)) != len(values) or any(v not in JOB_CONCURRENCY for v in values):
        allowed = ",".join(map(str, JOB_CONCURRENCY))
        raise argparse.ArgumentTypeError(f"--job-concurrency must be a subset of {allowed}, got {text!r}")
    return tuple(c for c in JOB_CONCURRENCY if c in values)


def parse_rungs(spec: str) -> list[int]:
    low, _, high = spec.partition("-")
    rungs = list(range(int(low), int(high or low) + 1))
    if not rungs or any(r not in common.RUNGS for r in rungs):
        raise argparse.ArgumentTypeError(f"rungs must be within {common.RUNGS[0]}-{common.RUNGS[-1]}, got {spec!r}")
    return rungs


@dataclass(frozen=True)
class Endpoint:
    name: str
    method: str
    path: str
    headers: tuple[str, ...] = ()
    body: str | None = None
    approve: bool = False
    random_path: bool = False
    """The path is a regex oha expands to a random URL for each request (approve always is)."""


@dataclass(frozen=True)
class AppSpec:
    name: str
    serve: str
    """Granian arguments after `--interface asgi --workers 1`."""
    env: tuple[tuple[str, str], ...] = ()
    """Environment of this app on top of the rung's (the cache rung's variant and store)."""


def endpoints(rung: int, seed: dict[str, Any], pool: int) -> list[Endpoint]:
    if rung == 1:
        return [Endpoint("POST /api/quote", "POST", "/api/quote", ("Content-Type: application/json",), QUOTE_BODY)]
    if rung == PAGE_RUNG:
        cookie = f"Cookie: {common.SESSION_COOKIE}={common.MANAGER_SESSION}"
        return [Endpoint(f"GET {common.PAGE_PATH}", "GET", common.PAGE_PATH, (cookie,))]
    headers: list[str] = []
    if rung >= 3:
        headers.append(f"Authorization: Bearer {seed['manager_token']}")

    def org(number: int) -> tuple[str, ...]:
        return (*headers, f"X-Organization: {number}") if rung >= 4 else tuple(headers)

    approve = Endpoint(
        "POST /api/orders/{id}/approve",
        "POST",
        f"/api/orders/{approve_regex(pool)}/approve",
        org(common.APPROVE_ORG),
        approve=True,
    )
    if rung == JOB_RUNG:  # the list queues nothing: it would repeat rung 5
        return [approve]
    return [Endpoint("GET /api/orders?first=25", "GET", "/api/orders?first=25", org(common.LIST_ORG)), approve]


CACHE_RUNG: Final = 4
"""The ladder rung the cache rung is built on (database, auth, organizations)."""
CACHE_APP_MODULE: Final = "bench.ladder.cache_app:from_env"
CACHE_SEED_ORDERS: Final = 1000
"""The cache rung needs no approve pool, only the list's orders; the pool stays tiny."""
CACHE_STORES: Final = (("off", "memory"), ("on-memory", "memory"), ("on-redis", "redis"))


def cache_endpoints(seed: dict[str, Any]) -> list[Endpoint]:
    """The cache rung's requests: rung 4's authenticated, organization-scoped list, and a get of one of a hot set of orders."""
    headers = (f"Authorization: Bearer {seed['manager_token']}", f"X-Organization: {common.LIST_ORG}")
    return [
        Endpoint("GET /api/orders?first=25", "GET", "/api/orders?first=25", headers),
        Endpoint("GET /api/orders/{id}", "GET", "/api/orders/[1-9][0-9]?", headers, random_path=True),
    ]


def cache_apps() -> list[AppSpec]:
    """Bast with `Meta.cached` off (the memory store configured, unused), on with the memory store, on with Redis."""
    return [
        AppSpec(name, f"--factory {CACHE_APP_MODULE}", (("LADDER_CACHE", name.split("-")[0]), ("CACHE_STORE", store)))
        for name, store in CACHE_STORES
    ]


class Bench:
    def __init__(self, runs: int, duration: int, connections: int, jobs: int = JOBS,
                 job_concurrency: tuple[int, ...] = JOB_CONCURRENCY, jobs_only: bool = False) -> None:
        self.runs, self.duration, self.connections, self.job_count = runs, duration, connections, jobs
        self.job_concurrency, self.jobs_only = job_concurrency, jobs_only
        self.tag = tag = uuid.uuid4().hex[:8]
        self.net, self.pg, self.py = f"bast-bench-{tag}", f"bast-bench-pg-{tag}", f"bast-bench-py-{tag}"
        self.redis = f"bast-bench-redis-{tag}"
        self.oha_runs = 0
        self.app_key = secrets.token_urlsafe(48)
        self.pool = pool_size(duration)
        self.jobs: dict[str, dict[str, Any]] = {}
        """Rung 6's job throughput, the JSON's top-level `jobs` (empty when rung 6 did not run)."""
        self.in_progress: dict[str, dict[str, Any]] = {}
        """The rung `run_rung` is filling ({rung: result}), for the partial JSON of a failed run."""
        self._clock_ticks: int | None = None
        self.app_module = "bench.ladder.bast_app:from_env"
        """The app factory the schema is made from (the cache rung swaps it)."""
        self.extra_env: dict[str, str] = {}
        """Environment added to every app and worker: the cache rung's, with Redis."""

    # --- containers ----------------------------------------------------------------------------------

    def start(self) -> None:
        sh("docker", "network", "create", self.net)
        log(f"postgres ({PG_IMAGE}), redis ({REDIS_IMAGE}) and python ({PY_IMAGE}) on network {self.net}")
        sh("docker", "run", "-d", "--rm", "--name", self.pg, "--network", self.net, "--network-alias", "pg",
           "-e", "POSTGRES_PASSWORD=bench", "-e", "POSTGRES_DB=bench", PG_IMAGE)
        sh("docker", "run", "-d", "--rm", "--name", self.redis, "--network", self.net, "--network-alias", "redis",
           REDIS_IMAGE)
        sh("docker", "run", "-d", "--rm", "--name", self.py, "--network", self.net, "--cap-add", "SYS_PTRACE",
           "-v", f"{ROOT}:/work", "-w", "/work", "-e", "PYTHONPATH=/work", "-e", "PYTHONDONTWRITEBYTECODE=1",
           PY_IMAGE, "sleep", "infinity")
        for _ in range(90):  # the image starts a temporary server (socket only), then restarts for real
            if subprocess.run(["docker", "exec", self.pg, "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", "bench",
                               "-c", "select 1"], capture_output=True, check=False).returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("Postgres did not come up")
        for _ in range(60):
            if sh("docker", "exec", self.redis, "redis-cli", "ping", check=False) == "PONG":
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Redis did not come up")
        log("installing the versions of uv.lock")
        self.exec_py(INSTALL, timeout=900)

    def stop(self) -> None:
        oha = sh("docker", "ps", "-aq", "--filter", f"label=bast-bench={self.tag}", check=False).split()
        for name in (*oha, self.py, self.pg, self.redis):
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        subprocess.run(["docker", "network", "rm", self.net], capture_output=True, check=False)

    def exec_py(self, script: str, env: dict[str, str] | None = None, timeout: float | None = 600) -> str:
        args = [x for k, v in (env or {}).items() for x in ("-e", f"{k}={v}")]
        return sh("docker", "exec", *args, self.py, "sh", "-c", script, timeout=timeout)

    def psql(self, sql: str) -> str:
        return sh("docker", "exec", self.pg, "psql", "-q", "-At", "-U", "postgres", "-d", "bench",
                  "-v", "ON_ERROR_STOP=1", "-c", sql)

    def app_env(self, rung: int) -> dict[str, str]:
        """The environment of the rung's app and (rung 6) its worker."""
        env = {"APP_KEY": self.app_key, "LADDER_RUNG": str(rung)}
        if "auth" in common.FEATURES[rung]:
            env |= common.PROTECTIONS_OFF
        if rung >= 2:
            env["DATABASE_URL"] = DB_URL
        if rung == JOB_RUNG:
            env |= {"QUEUE_DRIVER": "redis", "REDIS_URL": REDIS_URL}
        return env | self.extra_env

    # --- one rung ------------------------------------------------------------------------------------

    def prepare(self, rung: int, approve_orders: int | None = None) -> dict[str, Any]:
        """Schema from the Bast app of the rung (panther), then the seed; returns the seed's JSON."""
        env = self.app_env(rung)  # the app factory needs the queue settings at rung 6
        if rung < 2:
            return {}
        approve_orders = self.pool if approve_orders is None else approve_orders
        log(f"rung {rung}: schema and seed ({approve_orders:,} approvable orders)")
        self.psql("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        self.exec_py(
            "rm -rf /tmp/migrate && mkdir /tmp/migrate && cd /tmp/migrate && "
            f"APP_MODULE={self.app_module} panther migration:create -m ladder && "
            f"APP_MODULE={self.app_module} panther migration:run",
            env,
        )
        out = self.exec_py(
            f"cd /work && python -m bench.ladder.seed --rung {rung} --database-url {DB_URL} --approve-orders {approve_orders}",
            env,
            timeout=1800,
        )
        return json.loads(out.splitlines()[-1])

    def reset(self, rung: int) -> None:
        """Approved orders pending again, no audit rows, no dead tuples: the same start for every run."""
        if rung < 2:
            return
        self.psql("UPDATE orders SET status = 'pending' WHERE status <> 'pending'")
        if rung >= 5:
            self.psql("TRUNCATE bast_audit_entries")
        if rung >= PAGE_RUNG:  # the seeded sessions just used: the last-seen write is a minute away again
            self.psql("UPDATE browser_sessions SET last_seen_at = now()")
        if rung == JOB_RUNG:  # queued jobs, their statuses and Celery's results
            sh("docker", "exec", self.redis, "redis-cli", "FLUSHALL")
        self.psql("VACUUM ANALYZE orders")
        if rung == JOB_RUNG:  # a checkpoint at the same point of every measurement, not in the middle of one
            self.psql("CHECKPOINT")

    @contextmanager
    def serving(self, rung: int, spec: AppSpec) -> Generator[None]:
        args = [x for k, v in (self.app_env(rung) | dict(spec.env)).items() for x in ("-e", f"{k}={v}")]
        script = (
            "echo $$ > /tmp/app.pid; exec granian --interface asgi --workers 1 "
            f"--host 0.0.0.0 --port {PORT} {spec.serve} > /tmp/app.log 2>&1"
        )
        sh("docker", "exec", "-d", *args, "-w", "/work", self.py, "sh", "-c", script)
        try:
            for _ in range(120):
                up = subprocess.run(
                    ["docker", "exec", self.py, "curl", "-s", "-o", "/dev/null", f"http://127.0.0.1:{PORT}/api/orders"],
                    capture_output=True, check=False,
                )
                if up.returncode == 0:
                    break
                time.sleep(0.5)
            else:
                raise RuntimeError(f"{spec.name} did not start:\n" + self.exec_py("cat /tmp/app.log"))
            yield
        finally:
            self.kill("/tmp/app.pid", 10)

    def kill(self, pid_file: str, seconds: int) -> None:
        """SIGTERM the process in `pid_file`, wait up to `seconds` for it to exit, then SIGKILL it."""
        self.exec_py(f"kill $(cat {pid_file}) 2>/dev/null; "
                     f"for i in $(seq {seconds * 4}); do kill -0 $(cat {pid_file}) 2>/dev/null || exit 0; sleep 0.25; done; "
                     f"kill -9 $(cat {pid_file}) 2>/dev/null; true")

    @contextmanager
    def working(self, rung: int, app: str, concurrency: int) -> Generator[None]:
        """One worker process of `app` (`worker_command`), its output in /tmp/worker.log."""
        args = [x for k, v in self.app_env(rung).items() for x in ("-e", f"{k}={v}")]
        script = (
            f"echo $$ > /tmp/worker.pid; exec env {worker_command(app, concurrency)} > /tmp/worker.log 2>&1"
        )
        self.exec_py("rm -f /tmp/worker.pid")  # so nothing reads the previous worker's pid
        sh("docker", "exec", "-d", *args, "-w", "/work", self.py, "sh", "-c", script)
        try:
            for _ in range(40):
                if self.exec_py("test -s /tmp/worker.pid && echo up; true") == "up":
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError(f"the {app} worker did not start:\n{self.worker_log()}")
            yield
        finally:
            self.kill("/tmp/worker.pid", 30)  # both workers finish their running jobs on SIGTERM

    def worker_log(self, lines: int = 40) -> str:
        return self.exec_py(f"tail -n {lines} /tmp/worker.log 2>/dev/null; true")

    def clock_ticks(self) -> int:
        """The kernel's clock ticks a second (`getconf CLK_TCK` in the python container)."""
        if self._clock_ticks is None:
            self._clock_ticks = int(self.exec_py("getconf CLK_TCK"))
        return self._clock_ticks

    def worker_cpu_ticks(self) -> int:
        """utime + stime of the running worker process (its pid from /tmp/worker.pid)."""
        return cpu_ticks(self.exec_py("cat /proc/$(cat /tmp/worker.pid)/stat"))

    def job_rows(self) -> tuple[int, datetime | None, datetime | None]:
        """(count, first, last created_at) of the job's audit rows."""
        return job_window(self.psql(
            "SELECT count(*), extract(epoch FROM min(created_at)), extract(epoch FROM max(created_at)) "
            f"FROM bast_audit_entries WHERE action = '{common.NOTIFY_ACTION}'"
        ))

    def wait_for_jobs(self, expected: int, timeout: float) -> None:
        """Wait until the job's audit rows reach `expected`, then one more poll interval; raise (with the
        worker's log) on a timeout, a worker that exits, or a drain `check_drain` refuses."""
        deadline = time.monotonic() + timeout
        count = 0
        while True:
            count = self.job_rows()[0]
            if count >= expected:
                break
            alive = self.exec_py("kill -0 $(cat /tmp/worker.pid) 2>/dev/null && echo up; true")
            if alive != "up":
                raise RuntimeError(f"the worker exited after {count} of {expected} jobs:\n{self.worker_log()}")
            if time.monotonic() > deadline:
                raise RuntimeError(f"{count} of {expected} jobs after {timeout:.0f} s:\n{self.worker_log()}")
            time.sleep(JOB_POLL_SECONDS)
        time.sleep(JOB_POLL_SECONDS)  # one more interval: a job still queued or running would show here
        settled = self.job_rows()[0]
        outcomes = parse_outcomes(self.psql(
            "SELECT outcome, coalesce(error, ''), count(*) FROM bast_audit_entries "
            f"WHERE action = '{common.NOTIFY_ACTION}' GROUP BY outcome, error ORDER BY outcome, error"
        ))
        try:
            check_drain(expected, count, settled, outcomes)
        except ValueError as exc:
            raise RuntimeError(f"{exc}\n{self.worker_log()}") from None

    def fill(self, rung: int, approve: Endpoint) -> int:
        """Reset, then fill the queue through the app (no worker); the jobs it queued. A fill with transport
        errors is done once more after another reset; a second one, or a fill too small, raises."""
        for attempt in (1, 2):
            self.reset(rung)
            try:
                return fill_jobs(self.oha(approve, requests=self.job_count))
            except FillTransportError as exc:
                if attempt == 2:
                    raise RuntimeError(f"{exc} (twice)") from None
                log(f"{exc}: resetting and filling again")
            except ValueError as exc:
                raise RuntimeError(str(exc)) from None
        raise AssertionError("unreachable")

    def measure_jobs(self, rung: int, app: str, approve: Endpoint, concurrency: int) -> dict[str, Any]:
        """Fill the queue, then time one worker draining it and take the worker's CPU per job."""
        started = datetime.now(UTC).isoformat(timespec="seconds")
        expected = self.fill(rung, approve)
        with self.working(rung, app, concurrency):
            start_ticks = self.worker_cpu_ticks()  # as soon as the pid file appears
            self.wait_for_jobs(expected, job_timeout(expected))
            count, first, last = self.job_rows()
            end_ticks = self.worker_cpu_ticks()
        assert first is not None and last is not None
        return {
            "jobs_per_s": jobs_per_s(count, first, last),
            "jobs": count,
            "seconds": (last - first).total_seconds(),
            "started": started,
            "cpu_ms_per_job": cpu_ms_per_job(start_ticks, end_ticks, self.clock_ticks(), count),
        }

    def oha(self, endpoint: Endpoint, seconds: int | None = None, requests: int | None = None) -> dict[str, Any]:
        """One oha run: for `seconds` (`-z`) or for `requests` requests (`-n`)."""
        url = f"http://{self.py}:{PORT}{endpoint.path}"
        if requests is not None:
            limit, timeout = ["-n", str(requests)], 300 + requests / 10
        else:
            assert seconds is not None
            limit, timeout = ["-z", f"{seconds}s"], seconds + 120
        self.oha_runs += 1
        name = f"bast-bench-oha-{self.tag}-{self.oha_runs}"
        cmd = ["docker", "run", "--rm", "--name", name, "--label", f"bast-bench={self.tag}", "--network", self.net,
               OHA_IMAGE, "--no-tui", "--output-format", "json", *limit, "-c", str(self.connections), "-m", endpoint.method]
        for header in endpoint.headers:
            cmd += ["-H", header]
        if endpoint.body is not None:
            cmd += ["-d", endpoint.body]
        cmd += ["--rand-regex-url", url] if endpoint.approve or endpoint.random_path else [url]
        try:
            return json.loads(sh(*cmd, timeout=timeout))
        finally:  # a timeout kills the docker client, not the container: remove it (a no-op after --rm)
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)

    def measure(self, rung: int, endpoint: Endpoint) -> dict[str, Any]:
        self.oha(endpoint, WARMUP_SECONDS)
        self.reset(rung)
        data = self.oha(endpoint, self.duration)
        percentiles = data["latencyPercentiles"]
        if percentiles.get("p50") is None or percentiles.get("p99") is None:
            raise RuntimeError(
                f"no successful responses for rung {rung} {endpoint.name}: "
                f"status {data.get('statusCodeDistribution')}, errors {data.get('errorDistribution')}"
            )
        return {
            "rps": data["summary"]["requestsPerSec"],
            "p50": percentiles["p50"] * 1000,
            "p99": percentiles["p99"] * 1000,
            "status": data["statusCodeDistribution"],
        }

    def run_rung(self, rung: int, apps: list[AppSpec]) -> dict[str, dict[str, Any]]:
        seed = self.prepare(rung)
        todo = endpoints(rung, seed, self.pool)
        jobs_only = self.jobs_only and rung == JOB_RUNG  # job throughput only: no request results at all
        measured = [] if jobs_only else todo
        result: dict[str, dict[str, Any]] = {e.name: {a.name: {"runs": []} for a in apps} for e in measured}
        self.in_progress = {str(rung): result} if result else {}
        if rung == JOB_RUNG:
            self.jobs = {f"concurrency {c}": {a.name: {"runs": []} for a in apps} for c in self.job_concurrency}
        for number in range(self.runs):
            turn = number % len(apps)
            for spec in apps[turn:] + apps[:turn]:
                log(f"rung {rung}, run {number + 1}/{self.runs}: {spec.name}")
                with self.serving(rung, spec):
                    for endpoint in measured:
                        one = self.measure(rung, endpoint)
                        result[endpoint.name][spec.name]["runs"].append(one)
                        print(f"   {endpoint.name}: {one['rps']:,.0f} req/s, p99 {one['p99']:.1f} ms, {one['status']}", flush=True)
                    if rung == JOB_RUNG:
                        (approve,) = (e for e in todo if e.approve)
                        for concurrency in concurrency_order(number, self.job_concurrency):
                            one = self.measure_jobs(rung, spec.name, approve, concurrency)
                            self.jobs[f"concurrency {concurrency}"][spec.name]["runs"].append(one)
                            print(f"   jobs, concurrency {concurrency}: {one['jobs_per_s']:,.0f} jobs/s "
                                  f"({one['jobs']:,} in {one['seconds']:.1f} s"
                                  f"{', ' + format(one['cpu_ms_per_job'], '.2f') + ' ms CPU/job' if 'cpu_ms_per_job' in one else ''})",
                                  flush=True)
        for entries in result.values():
            for app in entries.values():
                app["median"] = summarise(app["runs"])
        self.in_progress = {}
        return result

    def run_cache(self) -> dict[str, dict[str, Any]]:
        """The cache rung: `cache_apps` take turns (the order rotates), each measured on the list and the get.
        The Redis store is flushed before every app's turn, so each starts cold and is warmed by the warm-up."""
        self.app_module = CACHE_APP_MODULE
        self.extra_env = {"REDIS_URL": REDIS_URL, "LADDER_CACHE": "on", "CACHE_STORE": "memory"}  # the schema needs an app; each app overrides
        apps = cache_apps()
        seed = self.prepare(CACHE_RUNG, approve_orders=CACHE_SEED_ORDERS)
        todo = cache_endpoints(seed)
        result: dict[str, dict[str, Any]] = {e.name: {a.name: {"runs": []} for a in apps} for e in todo}
        self.in_progress = {"cache": result}
        for number in range(self.runs):
            turn = number % len(apps)
            for spec in apps[turn:] + apps[:turn]:
                log(f"cache rung, run {number + 1}/{self.runs}: {spec.name}")
                sh("docker", "exec", self.redis, "redis-cli", "FLUSHALL")
                with self.serving(CACHE_RUNG, spec):
                    for endpoint in todo:
                        one = self.measure(CACHE_RUNG, endpoint)
                        result[endpoint.name][spec.name]["runs"].append(one)
                        print(f"   {endpoint.name}: {one['rps']:,.0f} req/s, p99 {one['p99']:.1f} ms, {one['status']}", flush=True)
        for entries in result.values():
            for app in entries.values():
                app["median"] = summarise(app["runs"])
        self.in_progress = {}
        return result

    # --- what the run was done on --------------------------------------------------------------------

    def meta(self, rungs: list[int], stretch: bool) -> dict[str, Any]:
        info: dict[str, Any] = json.loads(sh("docker", "info", "--format", "{{json .}}"))
        cpu = self.exec_py("grep -m1 'model name' /proc/cpuinfo | cut -d: -f2; true").strip() or self.exec_py("uname -m")
        postgres = self.psql("SHOW server_version")
        packages = ("Bast", "fastapi", "starlette", "granian", "sqlalchemy", "asyncpg", "pyjwt", "pydantic-core", "celery",
                    "redis", "psycopg2-binary")
        script = (
            "import importlib.metadata as m, json, sys; out = {'Python': sys.version.split()[0]}\n"
            f"for p in {packages!r}: out[p] = m.version(p)\n"
            "print(json.dumps(out))"
        )
        versions: dict[str, str] = json.loads(self.exec_py(f"python -c {shlex.quote(script)}"))
        versions["redis-py"] = versions.pop("redis")  # the client; "Redis" below is the server
        versions["Postgres"] = postgres
        redis = sh("docker", "exec", self.redis, "redis-server", "--version")  # "Redis server v=7.4.1 sha=..."
        versions["Redis"] = next((w[2:] for w in redis.split() if w.startswith("v=")), redis)
        versions["oha"] = OHA_IMAGE.rsplit(":", 1)[1]
        versions["Docker"] = str(info.get("ServerVersion"))
        commit = sh("git", "-C", str(ROOT), "rev-parse", "--short", "HEAD") + (" (dirty)" if tree_dirty(ROOT) else "")
        machine = (
            f"{cpu}, {info.get('NCPU')} CPUs and {int(info.get('MemTotal', 0)) / 2**30:.1f} GiB in the Docker VM "
            f"({info.get('OperatingSystem')}, kernel {info.get('KernelVersion')}); host {platform.system()} {platform.machine()}"
        )
        return {
            "date": date.today().isoformat(),
            "commit": commit,
            "runs": self.runs,
            "duration": self.duration,
            "connections": self.connections,
            "warmup": WARMUP_SECONDS,
            "rungs": rungs,
            "stretch": stretch,
            "approve_pool": self.pool,
            "jobs": self.job_count,
            **job_meta(rungs, self.job_concurrency, self.jobs_only),
            "machine": machine,
            "versions": versions,
        }


def _terminate(signum: int, frame: FrameType | None) -> None:
    sys.exit(128 + signum)


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bench.ladder.run", description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--runs", type=int, default=5, help="measured runs per endpoint and app (default 5)")
    parser.add_argument("--duration", type=int, default=30, help="seconds per measured run (default 30)")
    parser.add_argument("--connections", type=int, default=64, help="oha connections (default 64)")
    parser.add_argument(
        "--rungs",
        type=parse_rungs,
        default=list(common.RUNGS),
        help=f"e.g. 1-5 or 3 (default {common.RUNGS[0]}-{common.RUNGS[-1]})",
    )
    parser.add_argument(
        "--jobs", type=parse_jobs, default=JOBS, help=f"approves per queue fill at rung 6, at least {MIN_JOBS} (default {JOBS:,})"
    )
    parser.add_argument(
        "--job-concurrency",
        type=parse_job_concurrency,
        default=JOB_CONCURRENCY,
        help=f"rung 6's worker concurrencies, e.g. 4 (default {','.join(map(str, JOB_CONCURRENCY))})",
    )
    parser.add_argument(
        "--jobs-only", action="store_true", help="rung 6 measures job throughput only, no requests (needs --rungs 6)"
    )
    parser.add_argument("--stretch", action="store_true", help="also run bench/fastapi_shop.py at rung 5")
    parser.add_argument(
        "--cache", action="store_true", help="run the cache rung (Bast with Meta.cached off and on) instead of the ladder"
    )
    parser.add_argument("--out", type=Path, default=None, help="default bench/ladder/results.json (results-cache.json with --cache)")
    return parser


def main(argv: list[str] | None = None) -> int:
    cli = parser()
    args = cli.parse_args(argv)
    if args.out is None:
        args.out = ROOT / ("bench/ladder/results-cache.json" if args.cache else "bench/ladder/results.json")
    if args.jobs_only and args.rungs != [JOB_RUNG]:
        cli.error(f"--jobs-only needs --rungs {JOB_RUNG} alone (it drops every request result)")
    bench = Bench(args.runs, args.duration, args.connections, args.jobs,
                  job_concurrency=args.job_concurrency, jobs_only=args.jobs_only)
    signal.signal(signal.SIGTERM, _terminate)
    results: dict[str, Any] = {}
    stretch: dict[str, Any] = {}
    finished = False
    try:
        bench.start()
        if args.cache:
            ran = bench.run_cache()
            data = {"meta": bench.meta([CACHE_RUNG], False) | {"kind": "cache", "cache_ttl": common.CACHE_TTL}, "results": {"cache": ran}}
            args.out.write_text(json.dumps(data, indent=2) + "\n")
            partial_path(args.out).unlink(missing_ok=True)
            finished = True
            log(f"wrote {args.out}")
            return 0
        for rung in args.rungs:
            module = {"bast": "bench.ladder.bast_app:from_env", "fastapi": "bench.ladder.fastapi_app:from_env"}
            apps = [AppSpec(name, f"--factory {target}") for name, target in module.items()]
            if args.stretch and rung == 5:
                apps.append(AppSpec("stretch", "bench.fastapi_shop:app"))
            ran = bench.run_rung(rung, apps)
            for endpoint, entries in ran.items():
                if "stretch" in entries:
                    stretch[endpoint] = {"bast": entries["bast"], "stretch": entries.pop("stretch")}
            if ran:  # a --jobs-only rung 6 has no request results
                results[str(rung)] = ran
        data = {"meta": bench.meta(args.rungs, args.stretch), "results": results}
        if bench.jobs:
            data["jobs"] = bench.jobs
        if stretch:
            data["stretch"] = stretch
        args.out.write_text(json.dumps(data, indent=2) + "\n")
        partial_path(args.out).unlink(missing_ok=True)  # a failed earlier run's leftovers are not this run's
        finished = True
        log(f"wrote {args.out}")
    finally:
        if not finished:
            write_partial(bench, args, results, stretch, sys.exc_info()[1])
        bench.stop()
    return 0


def tree_dirty(root: Path) -> bool:
    """Whether the checkout at `root` differs from its commit, leaving out what the ladder itself writes:
    bench/RESULTS.md, bench/ladder/results.json and any failed run's `*.partial.json` under bench/. bench.yml's
    `shard` job writes its shard.json only after the run, and its `retry` job writes nothing else into the checkout,
    so neither attempt reads "(dirty)"."""
    return bool(sh("git", "-C", str(root), "status", "--porcelain", "--", ".", ":!bench/RESULTS.md",
                   ":!bench/ladder/results.json", ":(exclude,glob)bench/**/*.partial.json"))


def partial_path(out: Path) -> Path:
    """Where a failed run's results go: next to `out`, `.partial` before its extension."""
    return out.with_name(f"{out.stem}.partial{out.suffix or '.json'}")


def write_partial(bench: Bench, args: argparse.Namespace, results: dict[str, Any], stretch: dict[str, Any],
                  error: BaseException | None) -> None:
    """Write what a failed run gathered to `partial_path(--out)`, marked `"partial": true`, so the artifact
    survives (and `report check` fails on it) and a complete `--out` is left as it was. Never raises: the run's own error is the one to see."""
    try:
        try:
            meta = bench.meta(args.rungs, args.stretch)
        except Exception:  # the containers may be what failed
            meta = {"date": date.today().isoformat(), "runs": args.runs, "duration": args.duration,
                    "connections": args.connections, "rungs": args.rungs, "jobs": args.jobs,
                    **job_meta(args.rungs, args.job_concurrency, args.jobs_only)}
        meta |= {"partial": True, "error": repr(error)}
        data: dict[str, Any] = {"meta": meta, "results": {**bench.in_progress, **results}}
        if bench.jobs:
            data["jobs"] = bench.jobs
        if stretch:
            data["stretch"] = stretch
        out = partial_path(args.out)
        out.write_text(json.dumps(data, indent=2) + "\n")
        log(f"the run failed: wrote what it gathered to {out} (partial); {args.out} is unchanged")
    except Exception as exc:
        log(f"the run failed, and writing the partial results failed too: {exc!r}")


if __name__ == "__main__":
    sys.exit(main())
