"""Run the benchmark ladder: every rung's Bast app and FastAPI twin under the same load.

    python -m bench.ladder.run --runs 5 --duration 30 --connections 64 [--rungs 1-5] [--stretch]
                               [--out bench/ladder/results.json]

Needs Docker and nothing else (this module uses only the standard library, so any Python 3.12 will do).
Everything runs inside one throwaway Docker network, the same way on Linux and on Docker Desktop
(which has no `--network host`):

  - Postgres 16 (one container),
  - `python:3.12` with this checkout mounted and installed (`pip install -e ".[dev]"`): runs the schema
    (`panther migration:create` + `migration:run` from the Bast app of the rung), the seed and each app
    under Granian with 1 worker,
  - oha (`ghcr.io/hatoo/oha:1.17.0`), one container per measurement.

Per rung: the schema and seed are made once. Then, for each of `--runs` runs, every app takes a turn
(the order rotates from run to run, so no app always goes first): start the app, 5 s warm-up on each
endpoint, reset the state (approved orders back to pending, audit table emptied, vacuum), then one
measured oha run of `--duration` seconds per endpoint. The JSON has, for each rung, endpoint and app,
the raw numbers of every run; `bench.ladder.report` takes medians from them and writes RESULTS.md.

`--stretch` adds the hand-tuned `bench/fastapi_shop.py` as a third app at rung 5.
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
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import FrameType
from typing import Any, Final

from bench.ladder import common
from bench.ladder.report import summarise

ROOT: Final = Path(__file__).resolve().parents[2]
PG_IMAGE: Final = "postgres:16"
PY_IMAGE: Final = "python:3.12"
OHA_IMAGE: Final = "ghcr.io/hatoo/oha:1.17.0"
PORT: Final = 8000
WARMUP_SECONDS: Final = 5
RPS_CEILING: Final = 2000
"""A generous guess of the fastest approve rate; sizes the pool."""
POOL_SAFETY: Final = 40
"""Pool = ceiling x duration x this. A random pick lands on an order approved earlier in the run with
probability (approved so far) / pool, so this keeps those refused repeats to about 1 percent."""
POOL_STEP: Final = 100_000
DB_URL: Final = "postgresql+asyncpg://postgres:bench@pg:5432/bench"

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


@dataclass(frozen=True)
class AppSpec:
    name: str
    serve: str
    """Granian arguments after `--interface asgi --workers 1`."""


def endpoints(rung: int, seed: dict[str, Any], pool: int) -> list[Endpoint]:
    if rung == 1:
        return [Endpoint("POST /api/quote", "POST", "/api/quote", ("Content-Type: application/json",), QUOTE_BODY)]
    headers: list[str] = []
    if rung >= 3:
        headers.append(f"Authorization: Bearer {seed['manager_token']}")

    def org(number: int) -> tuple[str, ...]:
        return (*headers, f"X-Organization: {number}") if rung >= 4 else tuple(headers)

    return [
        Endpoint("GET /api/orders?first=25", "GET", "/api/orders?first=25", org(common.LIST_ORG)),
        Endpoint(
            "POST /api/orders/{id}/approve",
            "POST",
            f"/api/orders/{approve_regex(pool)}/approve",
            org(common.APPROVE_ORG),
            approve=True,
        ),
    ]


class Bench:
    def __init__(self, runs: int, duration: int, connections: int) -> None:
        self.runs, self.duration, self.connections = runs, duration, connections
        tag = uuid.uuid4().hex[:8]
        self.net, self.pg, self.py = f"bast-bench-{tag}", f"bast-bench-pg-{tag}", f"bast-bench-py-{tag}"
        self.app_key = secrets.token_urlsafe(48)
        self.pool = pool_size(duration)

    # --- containers ----------------------------------------------------------------------------------

    def start(self) -> None:
        sh("docker", "network", "create", self.net)
        log(f"postgres ({PG_IMAGE}) and python ({PY_IMAGE}) on network {self.net}")
        sh("docker", "run", "-d", "--rm", "--name", self.pg, "--network", self.net, "--network-alias", "pg",
           "-e", "POSTGRES_PASSWORD=bench", "-e", "POSTGRES_DB=bench", PG_IMAGE)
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
        log('pip install -e ".[dev]"')
        self.exec_py('pip install -q --disable-pip-version-check -e ".[dev]"', timeout=900)

    def stop(self) -> None:
        for name in (self.py, self.pg):
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        subprocess.run(["docker", "network", "rm", self.net], capture_output=True, check=False)

    def exec_py(self, script: str, env: dict[str, str] | None = None, timeout: float | None = 600) -> str:
        args = [x for k, v in (env or {}).items() for x in ("-e", f"{k}={v}")]
        return sh("docker", "exec", *args, self.py, "sh", "-c", script, timeout=timeout)

    def psql(self, sql: str) -> str:
        return sh("docker", "exec", self.pg, "psql", "-q", "-At", "-U", "postgres", "-d", "bench",
                  "-v", "ON_ERROR_STOP=1", "-c", sql)

    # --- one rung ------------------------------------------------------------------------------------

    def prepare(self, rung: int) -> dict[str, Any]:
        """Schema from the Bast app of the rung (panther), then the seed; returns the seed's JSON."""
        env = {"LADDER_RUNG": str(rung), "APP_KEY": self.app_key, "DATABASE_URL": DB_URL}
        if rung < 2:
            return {}
        log(f"rung {rung}: schema and seed ({self.pool:,} approvable orders)")
        self.psql("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        self.exec_py(
            "rm -rf /tmp/migrate && mkdir /tmp/migrate && cd /tmp/migrate && "
            "APP_MODULE=bench.ladder.bast_app:from_env panther migration:create -m ladder && "
            "APP_MODULE=bench.ladder.bast_app:from_env panther migration:run",
            env,
        )
        out = self.exec_py(
            f"cd /work && python -m bench.ladder.seed --rung {rung} --database-url {DB_URL} --approve-orders {self.pool}",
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
        self.psql("VACUUM ANALYZE orders")

    @contextmanager
    def serving(self, rung: int, spec: AppSpec) -> Generator[None]:
        env = {"APP_KEY": self.app_key, "LADDER_RUNG": str(rung)}
        if rung >= 2:
            env["DATABASE_URL"] = DB_URL
        args = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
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
            self.exec_py("kill $(cat /tmp/app.pid) 2>/dev/null; "
                         "for i in $(seq 40); do kill -0 $(cat /tmp/app.pid) 2>/dev/null || exit 0; sleep 0.25; done; "
                         "kill -9 $(cat /tmp/app.pid) 2>/dev/null; true")

    def oha(self, endpoint: Endpoint, seconds: int) -> dict[str, Any]:
        url = f"http://{self.py}:{PORT}{endpoint.path}"
        cmd = ["docker", "run", "--rm", "--network", self.net, OHA_IMAGE, "--no-tui", "--output-format", "json",
               "-z", f"{seconds}s", "-c", str(self.connections), "-m", endpoint.method]
        for header in endpoint.headers:
            cmd += ["-H", header]
        if endpoint.body is not None:
            cmd += ["-d", endpoint.body]
        cmd += ["--rand-regex-url", url] if endpoint.approve else [url]
        return json.loads(sh(*cmd, timeout=seconds + 120))

    def measure(self, rung: int, endpoint: Endpoint) -> dict[str, Any]:
        self.oha(endpoint, WARMUP_SECONDS)
        self.reset(rung)
        data = self.oha(endpoint, self.duration)
        percentiles = data["latencyPercentiles"]
        return {
            "rps": data["summary"]["requestsPerSec"],
            "p50": percentiles["p50"] * 1000,
            "p99": percentiles["p99"] * 1000,
            "status": data["statusCodeDistribution"],
        }

    def run_rung(self, rung: int, apps: list[AppSpec]) -> dict[str, dict[str, Any]]:
        seed = self.prepare(rung)
        todo = endpoints(rung, seed, self.pool)
        result: dict[str, dict[str, Any]] = {e.name: {a.name: {"runs": []} for a in apps} for e in todo}
        for number in range(self.runs):
            turn = number % len(apps)
            for spec in apps[turn:] + apps[:turn]:
                log(f"rung {rung}, run {number + 1}/{self.runs}: {spec.name}")
                with self.serving(rung, spec):
                    for endpoint in todo:
                        one = self.measure(rung, endpoint)
                        result[endpoint.name][spec.name]["runs"].append(one)
                        print(f"   {endpoint.name}: {one['rps']:,.0f} req/s, p99 {one['p99']:.1f} ms, {one['status']}", flush=True)
        for entries in result.values():
            for app in entries.values():
                app["median"] = summarise(app["runs"])
        return result

    # --- what the run was done on --------------------------------------------------------------------

    def meta(self, rungs: list[int], stretch: bool) -> dict[str, Any]:
        info: dict[str, Any] = json.loads(sh("docker", "info", "--format", "{{json .}}"))
        cpu = self.exec_py("grep -m1 'model name' /proc/cpuinfo | cut -d: -f2; true").strip() or self.exec_py("uname -m")
        postgres = self.psql("SHOW server_version")
        packages = ("Bast", "fastapi", "starlette", "granian", "sqlalchemy", "asyncpg", "pyjwt", "orjson")
        script = (
            "import importlib.metadata as m, json, sys; out = {'Python': sys.version.split()[0]}\n"
            f"for p in {packages!r}: out[p] = m.version(p)\n"
            "print(json.dumps(out))"
        )
        versions: dict[str, str] = json.loads(self.exec_py(f"python -c {shlex.quote(script)}"))
        versions["Postgres"] = postgres
        versions["oha"] = OHA_IMAGE.rsplit(":", 1)[1]
        versions["Docker"] = str(info.get("ServerVersion"))
        dirty = bool(sh("git", "-C", str(ROOT), "status", "--porcelain", "--", ".", ":!bench/RESULTS.md", ":!bench/ladder/results.json"))
        commit = sh("git", "-C", str(ROOT), "rev-parse", "--short", "HEAD") + (" (dirty)" if dirty else "")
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
            "machine": machine,
            "versions": versions,
        }


def _terminate(signum: int, frame: FrameType | None) -> None:
    sys.exit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bench.ladder.run", description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--runs", type=int, default=5, help="measured runs per endpoint and app (default 5)")
    parser.add_argument("--duration", type=int, default=30, help="seconds per measured run (default 30)")
    parser.add_argument("--connections", type=int, default=64, help="oha connections (default 64)")
    parser.add_argument(
        "--rungs",
        type=parse_rungs,
        default=list(common.RUNGS[:5]),
        help="e.g. 1-5 or 3 (default 1-5; rung 6 has no FastAPI twin yet)",
    )
    parser.add_argument("--stretch", action="store_true", help="also run bench/fastapi_shop.py at rung 5")
    parser.add_argument("--out", type=Path, default=ROOT / "bench/ladder/results.json")
    args = parser.parse_args(argv)

    bench = Bench(args.runs, args.duration, args.connections)
    signal.signal(signal.SIGTERM, _terminate)
    results: dict[str, Any] = {}
    stretch: dict[str, Any] = {}
    try:
        bench.start()
        for rung in args.rungs:
            module = {"bast": "bench.ladder.bast_app:from_env", "fastapi": "bench.ladder.fastapi_app:from_env"}
            apps = [AppSpec(name, f"--factory {target}") for name, target in module.items()]
            if args.stretch and rung == 5:
                apps.append(AppSpec("stretch", "bench.fastapi_shop:app"))
            ran = bench.run_rung(rung, apps)
            for endpoint, entries in ran.items():
                if "stretch" in entries:
                    stretch[endpoint] = {"bast": entries["bast"], "stretch": entries.pop("stretch")}
            results[str(rung)] = ran
        data = {"meta": bench.meta(args.rungs, args.stretch), "results": results}
        if stretch:
            data["stretch"] = stretch
        args.out.write_text(json.dumps(data, indent=2) + "\n")
        log(f"wrote {args.out}")
    finally:
        bench.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
