"""Turn the raw oha output of bench/run.sh into the results block of bench/RESULTS.md."""

import importlib.metadata as md
import json
import platform
import subprocess
import sys
from datetime import date
from pathlib import Path

raw, results, duration, connections, pg_image, oha_image = sys.argv[1:7]
RAW = Path(raw)
START, END = "<!-- results:start -->", "<!-- results:end -->"


def sh(*cmd: str) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, check=False).stdout.strip()


def load(app: str, kind: str) -> dict:
    return json.loads((RAW / f"{app}-{kind}.json").read_text())


def ms(seconds: float) -> str:
    return f"{seconds * 1000:.1f}"


def row(app: str, kind: str) -> str:
    data = load(app, kind)
    pct = data["latencyPercentiles"]
    codes = ", ".join(f"{code}: {count}" for code, count in sorted(data["statusCodeDistribution"].items()))
    rps = data["summary"]["requestsPerSec"]
    return f"| {app} | {rps:,.0f} | {ms(pct['p50'])} | {ms(pct['p99'])} | {codes} |"


bast_commit = sh("git", "rev-parse", "--short", "HEAD") + (" (dirty)" if sh("git", "status", "--porcelain", "--", ".", ":!bench/RESULTS.md") else "")
pg = (RAW / "pg-version.txt").read_text().strip()
lines = [
    START,
    f"Run on {date.today().isoformat()} with `bench/run.sh` (oha `-z {duration} -c {connections}` per endpoint, "
    "each app under Granian with 1 worker).",
    "",
    "### GET /api/orders?first=25 (10 000 orders in the organization)",
    "",
    "| app | requests/s | p50 (ms) | p99 (ms) | status codes |",
    "|---|---:|---:|---:|---|",
    row("bast", "list"),
    row("fastapi", "list"),
    "",
    "### POST /api/orders/{id}/approve (random pending order out of 2 000 000)",
    "",
    "| app | requests/s | p50 (ms) | p99 (ms) | status codes |",
    "|---|---:|---:|---:|---|",
    row("bast", "approve"),
    row("fastapi", "approve"),
    "",
    "Database state after each approve run (orders approved; audit rows by outcome):",
    "",
]
for app in ("bast", "fastapi"):
    lines.append(f"- {app}: " + "; ".join((RAW / f"{app}-approved.txt").read_text().split("\n")[:-1]))
lines += [
    "",
    "### Versions and machine",
    "",
    f"- Machine: {sh('sysctl', '-n', 'machdep.cpu.brand_string')}, {sh('sysctl', '-n', 'hw.ncpu')} cores, "
    f"{int(sh('sysctl', '-n', 'hw.memsize')) // 2**30} GiB; `{platform.platform()}`",
    f"- Python {platform.python_version()}; Bast {md.version('Bast')} at commit `{bast_commit}`; "
    f"FastAPI {md.version('fastapi')}; Starlette {md.version('starlette')}; Granian {md.version('granian')}; "
    f"SQLAlchemy {md.version('sqlalchemy')}; asyncpg {md.version('asyncpg')}; PyJWT {md.version('pyjwt')}; "
    f"orjson {md.version('orjson')}",
    f"- Postgres {pg} (`{pg_image}`, Docker); oha: `{oha_image}`; Docker {sh('docker', 'version', '--format', '{{.Server.Version}}')}",
    END,
]
path = Path(results)
block = "\n".join(lines)
text = path.read_text() if path.exists() else f"{START}\n{END}\n"
head, _, rest = text.partition(START)
_, _, tail = rest.partition(END)
path.write_text(head + block + tail)
