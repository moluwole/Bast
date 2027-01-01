"""The long soak of GraphQL subscriptions (an hour or more): the subscriptions rung's soak, with every metric a
slow leak shows in sampled at a fixed interval, and a verdict on the run.

    python -m bench.ladder.soak_monitor --seconds 3900 [--warmup 300] [--subscribers 100] [--callers 10]
        [--churn 5] [--rate 20] [--sample-every 10] [--out DIR]
    python -m bench.ladder.soak_monitor --render DIR   # write the summary and charts again from DIR/results.json

It starts its own local server, as `bench.ladder.subscriptions` does (Granian, one worker, the memory broker,
SQLite, the same limits lifted), but for `bench.ladder.soak_app`: the rung's app with one more action,
`soak_stats`, which also answers the broker's subscriptions and the depth of each delivery queue. The server's
output goes to `DIR/server.log`. The load is the rung's soak (`subscriptions.measure_soak`): `--subscribers`
sockets over `--callers` callers; every second `--churn` of them are replaced (every other one aborted, with no
close frame), `--churn` others end their subscription and subscribe again, and one client is dropped right after
it subscribes; `--rate` ticks a second are created. That loop is repeated here rather than called, because this
soak also times every delivery: a receiver takes the tick's `n` from each `next` frame and its latency is the
time since just before the request that created tick `n` was sent (one clock, this process's).

Every `--sample-every` seconds it records (`samples`, and a line of `DIR/progress.jsonl` as it goes, so a run
cut short still has its data): the server's resident memory (`rss_mib`); open connections; active subscriptions
(`streams`, and `ready` of them); broker subscriptions (`hub_members`; `hub_keys`, the channels); the
delivery queues (`inbox`, `outbox_sum`/`outbox_max`, `pending_sum`/`pending_max`, and `queue_depth`, their
sum); asyncio tasks and file descriptors; the p50 and p99 of the deliveries since the sample before
(`latency_p50_ms`, `latency_p99_ms`, `deliveries`); and the 1-minute load average.

The verdict (`verdict`), the ticket's pass criteria:

- **Flat after warm-up.** Each series of `SERIES` is fitted (least squares) over the last `TAIL` seconds (never
  reaching back into the warm-up). It rises only when the slope is significant (the lower end of its 95%
  interval above 0) and material (the rise over the window above the series' share of the window's mean,
  `MATERIAL` or, for the two latency series, the 20% the p99 criterion allows, and above the series' floor).
  Samples 10 s apart are correlated, so the interval alone is too narrow: the materiality bar keeps noise from
  failing a run, at the price of a minimum detectable rise (`detectable` in each series' fit). A series with
  fewer than three samples in the window fails.
- **p99 holds.** The p99 of every delivery in the last `--span` seconds (600) is at most `P99_GROWTH` times
  the p99 of every delivery in the first `--span` seconds after `--warmup` (pooled, not a mean of the intervals').
- **No errors, no closes but the client's.** No `error` or `complete` frame, no socket the server closed, no
  failed publish and no more than `BUSY_SHARE` of them answered 503 (SQLite's lock wait: that tick is not sent
  again), no client-side failure (`client_errors`, a socket that could not be opened or written; `crash`, the
  soak ended early), no delivery later than `SENT_KEPT` (`stale`), no close decided by the server
  (`server_closes`: the client's own closes and aborts are not decided by it), no problem line in the server's
  log (`log_problems`: a traceback, a dropped publication, an event or check that ran past its bound: Bast's
  warnings reach the log through Python's last-resort handler, bare), and, once every socket is closed, nothing
  left behind (`subscriptions.leftovers`).
- **The load was the load asked for.** At least `RATE_SHARE` of `--rate` achieved, and deliveries after warm-up
  at least `DELIVERY_SHARE` of the ticks created times the subscriptions held (`delivery_ratio`; a socket
  between its unsubscribe and subscribe misses a tick, so it is a little under 1).

`outcome` is `pass` with no failure; `inconclusive` when every failure is a latency one (a latency series, or
the p99 criterion) and the machine's load average rose over the same window (more than `P99_GROWTH`) while the
server's own CPU did not (`server_cores`, last p99 window against the first, within `P99_GROWTH`): the client and
the server share the machine, so a latency rise then says nothing of the server; `fail` otherwise. The
thresholds were fixed before the one-hour run's results were read.

The summary (`DIR/summary.md`, with one SVG chart a metric beside it) and a page with the same charts
(`DIR/report.html`) are written from the results. Machine-dependent numbers, as the rung's: the client shares
the machine's CPU with the server, and the load average is in every sample. Not a gate.
"""

import argparse
import asyncio
import contextlib
import html
import itertools
import json
import os
import platform
import random
import re
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TextIO, cast

from bench.ladder.common import PROTECTIONS_OFF
from bench.ladder.realtime import _percentile, _usage  # pyright: ignore[reportPrivateUsage]
from bench.ladder.subscriptions import (
    BOARD_ID,
    DELETE_BATCH,
    ROOT,
    _open,  # pyright: ignore[reportPrivateUsage]
    leftovers,
    query,
    settle,
    t_975,
    trend,
    wait_ready,
)

TAIL: Final = 1800.0
"""Seconds at the end of the run in which every series must be flat."""
MATERIAL: Final = 0.05
"""The share of a series' mean that a rise over `TAIL` must pass to count."""
P99_GROWTH: Final = 1.2
"""How much higher the last window's p99 may be than the first's."""
SERIES: Final = {
    "rss_mib": (5.0, MATERIAL), "connections": (1.0, MATERIAL), "streams": (1.0, MATERIAL),
    "ready": (1.0, MATERIAL), "hub_keys": (1.0, MATERIAL), "hub_members": (1.0, MATERIAL),
    "queue_depth": (5.0, MATERIAL), "pending_max": (5.0, MATERIAL), "outbox_max": (5.0, MATERIAL),
    "tasks": (2.0, MATERIAL), "fds": (2.0, MATERIAL),
    "latency_p50_ms": (1.0, P99_GROWTH - 1), "latency_p99_ms": (2.0, P99_GROWTH - 1),
}
"""The series that must be flat, each with the floor (in its unit) and the share of its mean that a rise over
`TAIL` must pass to count. The latency series get the tolerance the p99 criterion gives (20%), not `MATERIAL`."""
LATENCY: Final = frozenset({"latency_p50_ms", "latency_p99_ms"})
"""The series a busier machine moves without the server changing: their failures alone, under a rising load,
are inconclusive."""
BUSY_SHARE: Final = 0.001
"""The share of publish attempts that may be answered 503."""
RATE_SHARE: Final = 0.95
"""The share of `--rate` the publisher must achieve."""
DELIVERY_SHARE: Final = 0.95
"""The share of the expected deliveries (ticks created times subscriptions held) that must arrive."""
SENT_KEPT: Final = 120.0
"""Seconds a publish's send time is kept for its deliveries; a delivery later than that is counted `stale`."""
PROBLEM: Final = re.compile(r"\b(?:ERROR|CRITICAL)\b|Traceback|\bException\b|were dropped|ran past|was cut to")
"""A line of the server's log that fails the run."""


def rising(points: list[tuple[float, float]], *, floor: float, share: float = MATERIAL) -> dict[str, float] | None:
    """The upward trend of `points` (t, value), if there is one: a slope whose 95% interval lies above 0, and a
    rise over the points' span above `floor` and `share` of their mean. None when flat (or falling)."""
    if len(points) < 3:
        return None
    fitted, error = trend(points)
    lower = fitted - t_975(len(points) - 2) * error
    span = points[-1][0] - points[0][0]
    rise = fitted * span
    mean = statistics.fmean(value for _, value in points)
    if lower <= 0 or rise <= max(floor, share * abs(mean)):
        return None
    return {"slope_per_min": round(fitted * 60, 4), "lower_95_per_min": round(lower * 60, 4),
            "rise_over_window": round(rise, 2), "mean": round(mean, 2)}


def tail(
    samples: list[dict[str, Any]], key: str, *, seconds: float, window: float = TAIL, warmup: float = 0.0,
) -> list[tuple[float, Any]]:
    """The (t, value) of `key` in the samples of the last `window` seconds of a `seconds`-long run, none of the
    `warmup` among them."""
    start = max(seconds - window, warmup)
    return [(s["t"], s[key]) for s in samples if s["t"] >= start and s.get(key) is not None]


def _between(samples: list[dict[str, Any]], key: str, start: float, end: float) -> list[float]:
    return [s[key] for s in samples if start <= s["t"] < end and s.get(key) is not None]


def delivery_ratio(samples: list[dict[str, Any]], *, warmup: float) -> float | None:
    """Deliveries received after `warmup` over those expected: each interval's new ticks times the subscriptions
    the server held at its end (None without two samples after it)."""
    after = [s for s in samples
             if s["t"] >= warmup and all(s.get(key) is not None for key in ("published", "received", "streams"))]
    expected = sum((now["published"] - then["published"]) * now["streams"] for then, now in itertools.pairwise(after))
    received = after[-1]["received"] - after[0]["received"] if len(after) >= 2 else 0
    return round(received / expected, 4) if expected else None


def controls(run: dict[str, Any]) -> dict[str, Any]:
    """What reads the p99 comparison and the trends beside the verdict: p50, the spread of the intervals' p99,
    the load average and the server's CPU (cores busy) in each p99 window, and the RSS change after warm-up."""
    samples, warmup, span, seconds = run["samples"], run["warmup"], run["span"], run["seconds"]
    out: dict[str, Any] = {}
    for name, (start, end) in {"first": (warmup, warmup + span), "last": (seconds - span, seconds + 1)}.items():
        p99s = _between(samples, "latency_p99_ms", start, end)
        loads = _between(samples, "load_1m", start, end)
        cpu = [(s["t"], s["cpu_s"]) for s in samples if start <= s["t"] < end and s.get("cpu_s") is not None]
        out[name] = {
            "p99_intervals_ms": ({"min": min(p99s), "median": statistics.median(p99s), "max": max(p99s)}
                                 if p99s else None),
            "load_1m_mean": round(statistics.fmean(loads), 2) if loads else None,
            "server_cores": (round((cpu[-1][1] - cpu[0][1]) / (cpu[-1][0] - cpu[0][0]), 3)
                             if len(cpu) >= 2 and cpu[-1][0] > cpu[0][0] else None),
        }
    rss = [(s["t"], s["rss_mib"]) for s in samples if s["t"] >= warmup and s.get("rss_mib") is not None]
    out["rss_change_after_warmup_mib"] = round(rss[-1][1] - rss[0][1], 1) if len(rss) >= 2 else None
    out["p50_first_ms"], out["p50_last_ms"] = run.get("p50_first_ms"), run.get("p50_last_ms")
    out["delivery_ratio"] = delivery_ratio(samples, warmup=warmup)
    return out


def p99_held(*, first: float | None, last: float | None) -> bool:
    """Whether the last window's p99 is within `P99_GROWTH` of the first's (lower is within); False without both.
    Compared in hundredths of a millisecond, as the p99s are given: exactly `P99_GROWTH` passes, whatever binary
    floating point makes of the product."""
    if first is None or last is None:
        return False
    return round(last * 100) <= round(first * P99_GROWTH * 100)


@dataclass
class Windows:
    """The deliveries' latencies (seconds) of the first `span` seconds after `warmup` and the last `span` of the
    run, by the time they arrived (seconds since the soak began)."""

    seconds: float
    warmup: float
    span: float
    first: list[float] = field(default_factory=list[float])
    last: list[float] = field(default_factory=list[float])

    def add(self, at: float, latency: float) -> None:
        if self.warmup <= at < self.warmup + self.span:
            self.first.append(latency)
        if at >= self.seconds - self.span:
            self.last.append(latency)


def _p(values: list[float], fraction: float) -> float | None:
    return round(_percentile(values, fraction) * 1000, 2) if values else None


def _tick(message: dict[str, Any]) -> int:
    """The `n` of the tick a `next` frame delivers (-1 when it has none)."""
    payload = cast("dict[str, Any]", message.get("payload") or {})
    data = cast("dict[str, Any]", payload.get("data") or {})
    tick = cast("dict[str, Any]", data.get("tickCreated") or {})
    n = tick.get("n", -1)
    return n if isinstance(n, int) else -1


def log_problems(text: str) -> list[str]:
    """The lines of the server's log that fail the run (`PROBLEM`)."""
    return [line.strip() for line in text.splitlines() if PROBLEM.search(line)]


def verdict(run: dict[str, Any]) -> dict[str, Any]:
    """The pass criteria applied to a run (see the module's docstring): `failures` names each criterion missed,
    `outcome` is pass, fail or inconclusive (latency failures alone under a rising load), and `passed` is whether
    it is pass. `controls` carries what to read the result with."""
    failures: list[str] = []
    latency_failures = 0
    series: dict[str, Any] = {}
    seconds, warmup = run["seconds"], run.get("warmup", 0.0)
    for key, (floor, share) in SERIES.items():
        points = tail(run["samples"], key, seconds=seconds, warmup=warmup)
        if len(points) < 3:
            series[key] = {"points": len(points), "flat": False}
            failures.append(f"{key}: {len(points)} samples in the last {TAIL:.0f} s, too few to tell")
            continue
        fitted, error = trend(points)
        span = points[-1][0] - points[0][0]
        mean = statistics.fmean(v for _, v in points)
        up = rising(points, floor=floor, share=share)
        series[key] = {"points": len(points), "slope_per_min": round(fitted * 60, 4), "mean": round(mean, 2),
                       "bar": round(max(floor, share * abs(mean)), 2),
                       # a rise counts once past the bar and once its fit's 95% interval clears 0: the larger of the
                       # two is the smallest rise this window could show
                       "detectable": round(max(floor, share * abs(mean), t_975(len(points) - 2) * error * span), 2),
                       "flat": up is None}
        if up is not None:
            series[key] |= up
            latency_failures += key in LATENCY
            failures.append(f"{key} rises over the last {TAIL / 60:.0f} min: {up['slope_per_min']}/min "
                            f"(+{up['rise_over_window']} on a mean of {up['mean']})")
    first, last = run["p99_first_ms"], run["p99_last_ms"]
    if not p99_held(first=first, last=last):
        latency_failures += first is not None and last is not None
        failures.append(f"p99 delivery latency: last window {last} ms against {first} ms in the first after warm-up "
                        f"(at most {P99_GROWTH:.0%} of it)")
    if run["errors"] or run["unexpected_closes"] or run["publish_errors"]:
        failures.append(f"{run['errors']} errors, {run['unexpected_closes']} unexpected closes, "
                        f"{run['publish_errors']} publish errors")
    if run.get("client_errors"):
        failures.append(f"{run['client_errors']} client errors (a socket that could not be opened or written)")
    if run.get("crash"):
        failures.append(f"the soak ended early: {run['crash']}")
    if run.get("stale"):
        failures.append(f"{run['stale']} deliveries later than {SENT_KEPT:.0f} s (or of no tick sent)")
    attempts = run.get("published", 0) + run.get("busy_503", 0)
    if attempts and run.get("busy_503", 0) > BUSY_SHARE * attempts:
        failures.append(f"{run['busy_503']} of {attempts} publishes answered 503 (at most {BUSY_SHARE:.1%})")
    achieved = run.get("achieved", {}).get("publishes_per_s")
    if achieved is not None and run.get("publish_rate") and achieved < RATE_SHARE * run["publish_rate"]:
        failures.append(f"publishes achieved {achieved}/s of {run['publish_rate']}/s asked (at least {RATE_SHARE:.0%})")
    if run["server_closes"]:
        failures.append(f"the server decided closes: {run['server_closes']}")
    failures += [f"server log: {line}" for line in run["log_problems"]]
    if "unavailable" in run["after"]:
        failures.append(f"what the server held after the soak could not be read: {run['after']['unavailable']}")
    else:
        failures += leftovers(run["after"])
    extra = controls(run)
    ratio = extra["delivery_ratio"]
    if ratio is None and any(s["t"] > warmup for s in run["samples"]):
        failures.append("the delivery ratio could not be computed (no published, received or streams after warm-up)")
    elif ratio is not None and ratio < DELIVERY_SHARE:
        failures.append(f"deliveries after warm-up were {ratio:.1%} of those expected (at least {DELIVERY_SHARE:.0%})")
    load = tail(run["samples"], "load_1m", seconds=seconds, warmup=warmup)
    load_rose = rising(load, floor=0.5, share=P99_GROWTH - 1) is not None
    first_load, last_load = extra["first"]["load_1m_mean"], extra["last"]["load_1m_mean"]
    load_rose = load_rose or (first_load is not None and last_load is not None and last_load > first_load * P99_GROWTH)
    # the load average counts the server too: a rise the server's own CPU accounts for excuses nothing
    first_cores, last_cores = extra["first"]["server_cores"], extra["last"]["server_cores"]
    server_rose = first_cores is None or last_cores is None or last_cores > first_cores * P99_GROWTH
    load_rose = load_rose and not server_rose
    outcome = ("pass" if not failures
               else "inconclusive" if latency_failures == len(failures) and load_rose else "fail")
    return {"passed": outcome == "pass", "outcome": outcome, "failures": failures, "series": series,
            "load_rose": load_rose, "controls": extra,
            "p99": {"first_ms": first, "last_ms": last,
                    "ratio": round(last / first, 3) if first and last is not None else None}}


@dataclass
class SoakServer:
    url: str
    pid: int
    tokens: list[str]
    log: Path


@asynccontextmanager
async def server(callers: int = 1, log: Path | None = None) -> AsyncGenerator[SoakServer]:
    """A local server of `soak_app` on a fresh database, as `subscriptions._server` starts the rung's, with
    `callers` signed-in users (1: anonymous); its output goes to `log` (a temporary file by default)."""
    from websockets.exceptions import ConnectionClosed, InvalidHandshake

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    users = callers if callers > 1 else 0
    with tempfile.TemporaryDirectory(prefix="bast-bench-soak-") as directory:
        log = log or Path(directory) / "server.log"
        env = {
            **os.environ,
            "PYTHONPATH": str(ROOT),
            **PROTECTIONS_OFF,
            "APP_KEY": "bench-subscriptions-key-at-least-32-bytes-long",
            "DATABASE_URL": f"sqlite+aiosqlite:///{directory}/bench.db",
            "REALTIME_BROKER": "memory",
            "REALTIME_MAX_CONNECTIONS_PER_USER": "1000000",
            "REALTIME_MAX_PENDING_PER_ADDRESS": "1000000",
            "REALTIME_MAX_PENDING": "1000000",
            "GRAPHQL_MAX_SUBSCRIPTIONS": str(DELETE_BATCH),
            "REALTIME_IDLE_TIMEOUT": "3600",
            "BENCH_REFUSED_FROM": str(users + 1),
        }
        env.pop("REALTIME_SEND_QUEUE", None)  # Bast's default send queue
        setup = subprocess.run(
            [sys.executable, "-m", "bench.ladder.subscriptions_app", "--callers", str(users)],
            cwd=ROOT, env=env, check=True, capture_output=True, text=True,
        )
        made = json.loads(setup.stdout.strip().splitlines()[-1])
        with log.open("w") as out:
            process = subprocess.Popen(
                [sys.executable, "-m", "granian", "--interface", "asgi", "--factory", "--host", "127.0.0.1",
                 "--port", str(port), "--workers", "1", "--backlog", "4096", "bench.ladder.soak_app:create_app"],
                cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT,
            )
            url = f"ws://127.0.0.1:{port}/graphql"
            try:
                deadline = time.monotonic() + 60
                while True:
                    if process.poll() is not None:
                        raise RuntimeError(f"Granian exited with code {process.returncode}: see {log}")
                    try:
                        await (await _open(url)).close()
                        break
                    except (OSError, RuntimeError, TimeoutError, InvalidHandshake, ConnectionClosed):
                        if time.monotonic() > deadline:
                            raise TimeoutError("Granian did not serve within 60 s") from None
                        await asyncio.sleep(0.2)
                yield SoakServer(url, process.pid, made["tokens"], log)
            finally:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()


async def soak_stats(http: Any) -> dict[str, Any]:
    answer = await http.post("/api/soak-stats", json={})
    answer.raise_for_status()
    return answer.json()


def _closes(now: dict[str, int], before: dict[str, int]) -> dict[str, int]:
    return {code: count - before.get(code, 0) for code, count in now.items() if count - before.get(code, 0)}


def _client_error_kind(exc: BaseException) -> str:
    """A client error's kind: its class, and for a closed socket the close code each side sent (`none` for a
    connection that dropped without a close frame)."""
    from websockets.exceptions import ConnectionClosed

    if isinstance(exc, ConnectionClosed):
        received = exc.rcvd.code if exc.rcvd is not None else "none"
        sent = exc.sent.code if exc.sent is not None else "none"
        return f"{type(exc).__name__} received {received} sent {sent}"
    return type(exc).__name__


async def soak(
    target: SoakServer, *, seconds: float, warmup: float = 300.0, span: float = 600.0, base: int = 100,
    churn: int = 5, rate: float = 20.0, sample_every: float = 10.0, progress: TextIO | None = None,
    transport: Any = None,
) -> dict[str, Any]:
    """The soak against `target` for `seconds`: the churn and publishes of `subscriptions.measure_soak`, every
    delivery timed, the server sampled every `sample_every` s (each sample also written to `progress` as a JSON
    line). Answers the run: the samples, the counts, the pooled p99 of the two windows (`Windows`), the server's
    close decisions over the run, the problem lines of its log, and what it held once every socket closed.
    `transport` is the HTTP client's (an `httpx` transport: the tests' stand-in for the server; None, the network)."""
    import httpx
    from websockets.exceptions import ConnectionClosed, InvalidHandshake

    client_failures = (ConnectionClosed, InvalidHandshake, OSError, RuntimeError, TimeoutError)

    url, tokens = target.url, target.tokens
    document = query("created")
    counts = Counter[str]()
    error_kinds = Counter[str]()  # client errors by step and kind
    live: dict[int, tuple[Any, asyncio.Task[None]]] = {}
    serial = itertools.count()
    ticks = itertools.count()
    chooser = random.Random(1)
    sent: dict[int, float] = {}
    interval: list[float] = []
    windows = Windows(seconds, warmup, span)
    clock: list[float] = [time.perf_counter()]  # the soak's start, reset once the base sockets are ready

    async def receive(ws: Any) -> None:
        while True:
            try:
                raw = await ws.recv()
            except ConnectionClosed:
                counts["unexpected_closes"] += 1
                return
            arrived = time.perf_counter()
            message = json.loads(raw)
            kind = message.get("type")
            if kind == "ping":
                await ws.send('{"type":"pong"}')
            elif kind == "next":
                counts["received"] += 1
                at = sent.get(_tick(message))
                if at is None:
                    counts["stale"] += 1
                    continue
                latency = arrived - at
                interval.append(latency)
                windows.add(arrived - clock[0], latency)
                counts["timed"] += 1
            elif kind in ("error", "complete"):
                counts["errors"] += 1

    async def add() -> None:
        index = next(serial)
        ws = await _open(url, tokens[index % len(tokens)] if tokens else None)
        task = asyncio.create_task(receive(ws))
        try:
            await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": document}}))
        except BaseException:  # the socket and its receiver go with the failure
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            ws.transport.abort()
            raise
        live[index] = (ws, task)
        counts["opened"] += 1

    async def remove(index: int, abrupt: bool = False) -> None:
        ws, task = live.pop(index)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if abrupt:
            ws.transport.abort()
            counts["aborted"] += 1
        else:
            await ws.close()
        counts["closed"] += 1

    async def die_subscribing() -> None:
        index = next(serial)
        ws = await _open(url, tokens[index % len(tokens)] if tokens else None)
        await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": document}}))
        ws.transport.abort()
        counts["died_subscribing"] += 1

    async def resubscribe(index: int) -> None:
        ws, task = live[index]
        if task.done():  # the server closed it: counted by its receiver (a failure), and replaced
            await remove(index)
            await add()
            return
        await ws.send(json.dumps({"id": "1", "type": "complete"}))
        await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": document}}))
        counts["resubscribed"] += 1

    samples: list[dict[str, Any]] = []
    stop = asyncio.Event()
    async with httpx.AsyncClient(base_url=url.replace("ws://", "http://", 1).removesuffix("/graphql"),
                                 timeout=60, transport=transport) as http:

        async def publisher() -> None:
            at = time.monotonic()
            while not stop.is_set():
                n = next(ticks)
                sent[n] = time.perf_counter()
                try:
                    answer = await http.post("/api/ticks", json={"n": n, "board_id": BOARD_ID})
                    status = answer.status_code
                    counts["published" if status < 300 else "busy_503" if status == 503 else "publish_errors"] += 1
                except httpx.HTTPError:
                    counts["publish_errors"] += 1
                if n % 200 == 0:
                    oldest = time.perf_counter() - SENT_KEPT
                    for old in [key for key, value in sent.items() if value < oldest]:
                        del sent[old]
                at += 1 / rate
                await asyncio.sleep(max(at - time.monotonic(), 0))

        async def attempt(name: str, step: Any) -> None:
            """One step of the churn; a socket that cannot be opened or written is counted, by step and kind (see
            `_client_error_kind`), and the soak goes on."""
            try:
                await step
            except client_failures as exc:
                counts["client_errors"] += 1
                error_kinds[f"{name}: {_client_error_kind(exc)}"] += 1

        async def churner() -> None:
            at = time.monotonic()
            while not stop.is_set():
                at += 1.0
                await asyncio.sleep(max(at - time.monotonic(), 0))
                chosen = chooser.sample(sorted(live), min(2 * churn, len(live)))
                for turn, index in enumerate(chosen[:churn]):
                    await attempt("remove", remove(index, abrupt=turn % 2 == 0))
                for _ in range(churn):
                    await attempt("add", add())
                await attempt("die_subscribing", die_subscribing())
                for index in chosen[churn:]:
                    if index in live:
                        await attempt("resubscribe", resubscribe(index))

        async def sample() -> None:
            usage = _usage(target.pid)
            held = await soak_stats(http)
            latencies = interval[:]
            interval.clear()
            row = {
                "t": round(time.perf_counter() - clock[0], 1),
                "rss_mib": round(usage[0] / 1024, 1) if usage is not None else None,
                "cpu_s": round(usage[1], 2) if usage is not None else None,
                **{key: held[key] for key in ("connections", "streams", "ready", "hub_keys", "hub_members", "inbox",
                                              "outbox_sum", "outbox_max", "pending_sum", "pending_max",
                                              "queue_depth", "tasks", "fds")},
                "latency_p50_ms": _p(latencies, 0.50), "latency_p99_ms": _p(latencies, 0.99),
                "deliveries": len(latencies), "published": counts["published"], "received": counts["received"],
                "errors": counts["errors"] + counts["publish_errors"], "unexpected_closes": counts["unexpected_closes"],
                "server_closes": sum(_closes(held["closes"], baseline["closes"]).values()),
                "load_1m": round(os.getloadavg()[0], 2),
            }
            samples.append(row)
            if progress is not None:
                progress.write(json.dumps(row) + "\n")
                progress.flush()

        baseline = await soak_stats(http)
        usage = _usage(target.pid)
        rss_before = round(usage[0] / 1024, 1) if usage is not None else None
        for _ in range(base):
            await add()
        await wait_ready(http, base)
        clock[0] = time.perf_counter()
        workers = [asyncio.create_task(publisher()), asyncio.create_task(churner())]
        crash: str | None = None  # why the soak ended early: the run is still reported, and fails

        def stopped() -> str | None:
            for worker in workers:
                if worker.done():
                    error = worker.exception()
                    return f"a soak worker stopped early: {error!r}"
            return None

        try:
            while time.perf_counter() - clock[0] < seconds and crash is None:
                await sample()
                crash = stopped()
                await asyncio.sleep(min(sample_every, max(seconds - (time.perf_counter() - clock[0]), 0)))
            if crash is None:
                await sample()
                crash = stopped()
        except Exception as exc:  # a sample that could not be taken (the server gone, say)
            crash = f"sampling failed: {exc!r}"
        finally:
            stop.set()
            elapsed = time.perf_counter() - clock[0]
            churned = counts["closed"]
            await asyncio.gather(*workers, return_exceptions=True)
        # the server's close decisions before the client closes the rest (the closes of the soak itself)
        closes: dict[str, int] = {}
        after: dict[str, Any]
        try:
            closes = _closes((await soak_stats(http))["closes"], baseline["closes"])
        except Exception as exc:
            crash = crash or f"the server's stats could not be read: {exc!r}"
        for index in list(live):
            with contextlib.suppress(Exception):
                await remove(index)
        try:
            after = await settle(http, baseline)
        except Exception as exc:
            after = {"unavailable": repr(exc)}
        usage = _usage(target.pid)
        rss_after = round(usage[0] / 1024, 1) if usage is not None else None
    await asyncio.sleep(0.5)  # the server's last log lines
    return {
        "seconds": seconds, "warmup": warmup, "span": span, "base": base, "churn_per_s": churn,
        "publish_rate": rate, "sample_every": sample_every, "elapsed_s": round(elapsed, 1),
        "achieved": {"publishes_per_s": round(counts["published"] / elapsed, 2),
                     "replaced_per_s": round(churned / elapsed, 2),
                     "resubscribed_per_s": round(counts["resubscribed"] / elapsed, 2)},
        "opened": counts["opened"], "closed": churned, "aborted": counts["aborted"],
        "client_errors": counts["client_errors"], "client_error_kinds": dict(error_kinds), "crash": crash,
        "resubscribed": counts["resubscribed"], "died_subscribing": counts["died_subscribing"],
        "published": counts["published"], "busy_503": counts["busy_503"], "publish_errors": counts["publish_errors"],
        "received": counts["received"], "latency_count": counts["timed"], "stale": counts["stale"],
        "errors": counts["errors"], "unexpected_closes": counts["unexpected_closes"], "server_closes": closes,
        "p50_first_ms": _p(windows.first, 0.50), "p99_first_ms": _p(windows.first, 0.99),
        "first_window_deliveries": len(windows.first),
        "p50_last_ms": _p(windows.last, 0.50), "p99_last_ms": _p(windows.last, 0.99),
        "last_window_deliveries": len(windows.last),
        "rss_mib_before": rss_before, "rss_mib_after": rss_after,
        "log_problems": log_problems(target.log.read_text()),
        "after": after, "samples": samples,
    }


# --- the summary and its charts ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Chart:
    id: str
    title: str
    unit: str
    keys: tuple[str, ...]


CHARTS: Final = (
    Chart("rss", "Server RSS", "MiB", ("rss_mib",)),
    Chart("connections", "Open connections", "connections", ("connections",)),
    Chart("subscriptions", "Active subscriptions", "subscriptions", ("streams", "ready")),
    Chart("broker", "Broker subscriptions", "Hub entries", ("hub_members", "hub_keys")),
    Chart("queues", "Delivery-queue depth", "messages", ("queue_depth", "pending_max")),
    Chart("latency", "Delivery latency", "ms", ("latency_p50_ms", "latency_p99_ms")),
    Chart("tasks", "Server tasks and file descriptors", "count", ("tasks", "fds")),
    Chart("load", "Machine load average", "1-minute load, 10 CPUs", ("load_1m",)),
    Chart("cpu", "Server CPU", "cores busy", ("server_cores",)),
)
"""One chart a metric; at most two series a chart (each with its own colour, in a fixed order)."""
LABELS: Final = {
    "rss_mib": "RSS", "connections": "connections", "streams": "subscriptions", "ready": "past their check",
    "hub_members": "connection-key entries", "hub_keys": "channels", "queue_depth": "all queues (sum)",
    "pending_max": "fullest subscription", "latency_p50_ms": "p50", "latency_p99_ms": "p99", "tasks": "tasks",
    "fds": "file descriptors", "load_1m": "load", "server_cores": "server",
}
_W, _H, _L, _R, _T, _B = 720, 230, 56, 132, 16, 34


def _nice(top: float) -> float:
    if top <= 0:
        return 1.0
    magnitude = 10 ** len(str(int(top))) / 10
    for step in (1, 2, 2.5, 5, 10):
        if step * magnitude >= top:
            return step * magnitude
    return 10 * magnitude


def _fmt(value: float) -> str:
    return f"{value:,.0f}" if abs(value) >= 100 or value == int(value) else f"{value:,.1f}"


def chart_svg(run: dict[str, Any], chart: Chart, *, standalone: bool = False) -> str:
    """A line chart of `chart`'s series over the run (minutes), the warm-up shaded and the last `TAIL` seconds
    marked; `standalone` gives the SVG its own colours (for a file), otherwise it uses the page's."""
    samples = run["samples"]
    seconds = max(run["seconds"], max((s["t"] for s in samples), default=0))
    values = [s[k] for s in samples for k in chart.keys if s.get(k) is not None]
    low = min(0.0, min(values, default=0.0))
    high = _nice(max(values, default=1.0) * 1.08)
    if chart.id == "rss" and values:  # memory: start the axis near the data so a creep is visible
        low = max(0.0, (min(values) // 20) * 20 - 20)
    width, height = _W - _L - _R, _H - _T - _B

    def x(t: float) -> float:
        return _L + width * t / seconds

    def y(v: float) -> float:
        return _T + height * (1 - (v - low) / (high - low or 1))

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_W} {_H}" role="img" class="chart" '
             f'data-chart="{chart.id}" aria-label="{html.escape(chart.title)} over the run">']
    if standalone:
        parts.append(
            "<style>svg{--grid:#e4e4e4;--axis:#666666;--ink:#191919;--band:#f2f2f2;--s1:#257de0;--s2:#f47230;"
            "font-family:system-ui,sans-serif;background:#fff}"
            "@media (prefers-color-scheme:dark){svg{--grid:#333;--axis:#9c9c9c;--ink:#efefef;--band:#242424;"
            "--s1:#338ced;--s2:#e76624;background:#191919}}</style>")
    parts.append(f'<rect x="{_L}" y="{_T}" width="{x(run["warmup"]) - _L:.1f}" height="{height}" '
                 'fill="var(--band)"/>')
    parts.append(f'<text x="{_L + 4}" y="{_T + 12}" font-size="10" fill="var(--axis)">warm-up</text>')
    for step in range(5):
        value = low + (high - low) * step / 4
        parts.append(f'<line x1="{_L}" x2="{_L + width}" y1="{y(value):.1f}" y2="{y(value):.1f}" '
                     'stroke="var(--grid)" stroke-width="1"/>')
        parts.append(f'<text x="{_L - 6}" y="{y(value) + 3:.1f}" font-size="10" text-anchor="end" '
                     f'fill="var(--axis)">{_fmt(value)}</text>')
    for minute in range(0, int(seconds // 60) + 1, 10):
        parts.append(f'<text x="{x(minute * 60):.1f}" y="{_T + height + 16}" font-size="10" text-anchor="middle" '
                     f'fill="var(--axis)">{minute}</text>')
    parts.append(f'<text x="{_L + width / 2}" y="{_H - 2}" font-size="10" text-anchor="middle" '
                 'fill="var(--axis)">minutes into the soak</text>')
    if seconds > TAIL:  # a run shorter than the flat window has its whole length in it
        edge = x(seconds - TAIL)
        parts.append(f'<line x1="{edge:.1f}" x2="{edge:.1f}" y1="{_T}" y2="{_T + height}" stroke="var(--axis)" '
                     'stroke-width="1.5" stroke-dasharray="6 4"/>')
        parts.append(f'<text x="{edge + 4:.1f}" y="{_T + 12}" font-size="10" fill="var(--axis)">'
                     f'last {TAIL / 60:g} min</text>')
    ends: list[tuple[float, str, str]] = []
    for slot, key in enumerate(chart.keys, start=1):
        points = [(s["t"], s[key]) for s in samples if s.get(key) is not None]
        if not points:
            continue
        path = " ".join(f"{'M' if i == 0 else 'L'}{x(t):.1f},{y(v):.1f}" for i, (t, v) in enumerate(points))
        parts.append(f'<path d="{path}" fill="none" stroke="var(--s{slot})" stroke-width="2" '
                     'stroke-linejoin="round" stroke-linecap="round"/>')
        ends.append((y(points[-1][1]), f"{LABELS[key]} {_fmt(points[-1][1])}", f"var(--s{slot})"))
    ends.sort()
    for i in range(1, len(ends)):  # keep two end labels apart
        if ends[i][0] - ends[i - 1][0] < 13:
            ends[i] = (ends[i - 1][0] + 13, ends[i][1], ends[i][2])
    for label_y, text, colour in ends:
        parts.append(f'<rect x="{_L + width + 8}" y="{label_y - 4:.1f}" width="10" height="3" rx="1" fill="{colour}"/>')
        parts.append(f'<text x="{_L + width + 22}" y="{label_y + 3:.1f}" font-size="11" '
                     f'fill="var(--ink)">{html.escape(text)}</text>')
    parts.append(f'<rect class="hit" x="{_L}" y="{_T}" width="{width}" height="{height}" fill="transparent"/>')
    parts.append("</svg>")
    return "".join(parts)


CAVEATS: Final = (
    "One machine, shared: the client and the server share the CPU with each other and with the other work on it "
    "(the load average is in every sample and in the controls). The numbers compare only run to run on a quiet "
    "machine, and they are not a gate.",
    "Latency is end to end through the client's one event loop: from just before the request that creates a tick "
    "until a receiver has read its frame. A stall in the client counts, and a publish slot the client started "
    "late is not counted (the schedule itself is open loop). A p99 failure alone is not evidence against the server.",
    "macOS resident memory moves by tens of MiB from sample to sample under memory pressure. The RSS series can "
    "show a leak no smaller than its minimum detectable rise; tasks, file descriptors, connections and the Hub's "
    "entries are the exact counts to lean on.",
    "The memory broker, one Granian worker, SQLite: no Redis subscription, reconnect or cross-process fan-out was "
    "exercised. `hub_members` (connection-key entries in the Hub) stands in for broker subscriptions, over one "
    "channel; the queue depths are read once a sample, so a backlog shorter than the interval does not show.",
    "Churn replaces about 5% of the sockets a second, so a socket lives about 20 s: per-connection-age growth "
    "(state kept for as long as a connection lives) is not what this soak tests. The churn runs in lockstep, once a "
    "second, and the socket dropped while subscribing has no receiver: what the server sends it is unseen.",
    "The load average counts the soak's own server and client, so it is a weak control; a latency failure is only "
    "called inconclusive when the load rose and the server's own CPU did not. The first p99 window (5 to 15 "
    "minutes) and the last (55 to 65) can sit under different loads on a shared machine.",
    "The delivery ratio is approximate: each interval is weighed by the subscriptions held at its end, and a socket "
    "between its unsubscribe and subscribe misses the ticks in flight. Its value is quoted; under 99% is worth "
    "explaining even where it passes.",
    "The ticks table and SQLite's WAL grow by about 72,000 rows over the hour: a slow latency creep may be a real "
    "signal of the product, not noise. A matched server-log line is read by hand before it is called a defect.",
)
"""What every summary of the soak says beside its verdict."""
_OUTCOME: Final = {"pass": "PASS", "fail": "FAIL", "inconclusive": "INCONCLUSIVE"}


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"


def report_tables(run: dict[str, Any]) -> list[tuple[str, str, list[str], list[list[str]]]]:
    """The summary's tables (title, note, header, rows), for the Markdown summary and the page alike."""
    result = run["verdict"]
    extra = result.get("controls") or controls(run)
    p99 = result["p99"]
    attempts = run.get("published", 0) + run.get("busy_503", 0)
    criteria = [
        ["Every series flat over the last 30 min", _yes(all(f["flat"] for f in result["series"].values()))],
        [f"p99, last 10 min against first 10 min after warm-up (at most {P99_GROWTH:.0%})",
         f"{p99['last_ms']} ms against {p99['first_ms']} ms (ratio {p99['ratio']})"],
        ["Errors, unexpected closes, failed publishes",
         f"{run['errors']}, {run['unexpected_closes']}, {run['publish_errors']}"],
        ["Client errors (by step and kind); the soak ended early",
         f"{run.get('client_errors', 0)}"
         + "".join(f", {kind} ×{n}" for kind, n in sorted(run.get("client_error_kinds", {}).items()))
         + f"; {run.get('crash') or 'no'}"],
        [f"Publishes answered 503, not sent again (at most {BUSY_SHARE:.1%})",
         f"{run.get('busy_503', 0)} of {attempts}"],
        [f"Publishes achieved (at least {RATE_SHARE:.0%} of {run.get('publish_rate')}/s)",
         f"{run.get('achieved', {}).get('publishes_per_s')}/s"],
        [f"Deliveries after warm-up against expected (at least {DELIVERY_SHARE:.0%})",
         f"{extra['delivery_ratio']:.2%}" if extra["delivery_ratio"] is not None else "n/a"],
        [f"Deliveries later than {SENT_KEPT:.0f} s", str(run.get("stale", 0))],
        ["Closes the server decided", str(run["server_closes"] or "none")],
        ["Problem lines in the server's log", str(len(run["log_problems"]))],
        ["Held after every socket closed", json.dumps(run["after"])],
    ]
    counts = [
        ["Replaced sockets / resubscribes a second",
         f"{run['achieved']['replaced_per_s']} / {run['achieved']['resubscribed_per_s']}"],
        ["Sockets opened / closed by the churn (aborted)", f"{run['opened']} / {run['closed']} ({run['aborted']})"],
        ["Dropped while subscribing", str(run["died_subscribing"])],
        ["Ticks created", str(run["published"])],
        ["Deliveries received (timed)", f"{run['received']} ({run['latency_count']})"],
        ["Deliveries in the first / last p99 window",
         f"{run.get('first_window_deliveries')} / {run.get('last_window_deliveries')}"],
        ["Server RSS before / after", f"{run['rss_mib_before']} / {run['rss_mib_after']} MiB"],
        ["Load average (1 min) min / median / max", _load_range(run["samples"])],
    ]

    def window(name: str) -> list[str]:
        part = extra[name]
        spread = part["p99_intervals_ms"]
        return [name, str(extra[f"p50_{name}_ms"]),
                f"{spread['min']} / {spread['median']} / {spread['max']}" if spread else "n/a",
                str(part["load_1m_mean"]), str(part["server_cores"])]

    reading = [window("first"), window("last")]
    series = [[f"`{key}`", str(fit["points"]), str(fit.get("mean", "")), str(fit.get("slope_per_min", "")),
               str(fit.get("bar", "")), str(fit.get("detectable", "")), _yes(fit["flat"])]
              for key, fit in result["series"].items()]
    return [
        ("Pass criteria", "", ["Criterion", "Result"], criteria),
        ("Reading the p99 comparison",
         "For each 10-minute p99 window: the pooled p50 (if it moves with p99, suspect the machine), the spread of "
         "the 10-second intervals' p99, the load average, and the server's CPU in cores. The load average rose over "
         f"the last 30 minutes: {_yes(result.get('load_rose', False))}. RSS change after warm-up: "
         f"{extra['rss_change_after_warmup_mib']} MiB.",
         ["Window", "p50 ms", "Interval p99 min / median / max ms", "Load (1 min)", "Server cores"], reading),
        ("Counts", "", ["Measure", "Value"], counts),
        ("Each series over the last 30 minutes",
         "The least-squares slope, with the samples' mean. A series rises only if its slope is significant (the "
         "95% interval lies above 0) and material: the rise over the window is more than the minimum detectable "
         "bar: the larger of the series' floor and 5% of its mean (20% for the latency series). The smallest rise "
         "this window could show is the larger of that bar and the rise its fit's 95% interval must clear.",
         ["Series", "Points", "Mean", "Slope a minute", "Materiality bar", "Smallest detectable rise", "Flat"],
         series),
    ]


def _verdict_note(meta: dict[str, Any]) -> str:
    """Where the verdict came from, when it was written again (`--render`) by other code than measured the run."""
    rendered = meta.get("rendered_commit")
    return f" (verdict and summary written at `{rendered}` with `--render`)" if rendered else ""


def _lede(run: dict[str, Any]) -> str:
    meta = run["meta"]
    return (f"{run['base']} sockets over {meta['args'].get('callers')} callers for {run['seconds'] / 60:g} minutes "
            f"({run['warmup'] / 60:g} min warm-up). Each second, {run['churn_per_s']} sockets were replaced (every "
            f"other one aborted), {run['churn_per_s']} resubscribed, and one dropped while subscribing; "
            f"{run['publish_rate']:g} ticks were created a second. Sampled every {run['sample_every']:g} s. Server: "
            f"{meta['server']}; the client ran on the same machine. Run with `python -m bench.ladder.soak_monitor`.")


def summary_markdown(run: dict[str, Any]) -> str:
    """The run summary: the outcome, the configuration, the tables of `report_tables`, the caveats, and the charts
    (one SVG a metric, beside the summary)."""
    result = run["verdict"]
    meta = run["meta"]
    outcome = _OUTCOME[result.get("outcome", "pass" if result["passed"] else "fail")]
    lines = ["# One-hour soak: GraphQL subscriptions", "",
             f"**{outcome}**: {meta['date']}, measured at commit `{meta.get('measurement_commit') or meta['commit']}`"
             f"{_verdict_note(meta)}, {meta['machine']}. Ticket 17tnw2bt8fk.", "",
             _lede(run), ""]
    if result["failures"]:
        lines += ["## Failures", ""] + [f"- {failure}" for failure in result["failures"]] + [""]
    for title, note, header, rows in report_tables(run):
        lines += [f"## {title}", ""] + ([note, ""] if note else [])
        lines += ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
        lines += ["| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |" for row in rows] + [""]
    lines += ["## Caveats", ""] + [f"- {caveat}" for caveat in CAVEATS] + [""]
    lines += ["## Charts", "", "The warm-up is shaded, and the dashed line marks the start of the last 30 minutes.", ""]
    for chart in CHARTS:
        lines += [f"### {chart.title} ({chart.unit})", "", f"![{chart.title}](charts/{chart.id}.svg)", ""]
    return "\n".join(lines)


def _load_range(samples: list[dict[str, Any]]) -> str:
    loads = [s["load_1m"] for s in samples if s.get("load_1m") is not None]
    if not loads:
        return "n/a"
    return f"{min(loads)} / {statistics.median(loads)} / {max(loads)}"


_PAGE_STYLE: Final = """
.viz-root{color-scheme:light;--surface:#ffffff;--ink:#191919;--axis:#666666;--grid:#e4e4e4;--band:#f2f2f2;
--s1:#257de0;--s2:#f47230;--good:#008a17;--bad:#d1242f;font:14px/1.5 system-ui,sans-serif;color:var(--ink);
background:var(--surface);max-width:980px;margin:0 auto;padding:24px}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;
--surface:#191919;--ink:#efefef;--axis:#9c9c9c;--grid:#333333;--band:#242424;--s1:#338ced;--s2:#e76624;
--good:#0aac23;--bad:#eb6263}}
:root[data-theme="dark"] .viz-root{color-scheme:dark;--surface:#191919;--ink:#efefef;--axis:#9c9c9c;
--grid:#333333;--band:#242424;--s1:#338ced;--s2:#e76624;--good:#0aac23;--bad:#eb6263}
body{margin:0;background:var(--surface)} h1{font-size:22px;margin:0 0 4px} h2{font-size:17px;margin:28px 0 8px}
.verdict{display:inline-block;font-weight:600;padding:2px 10px;border-radius:4px;border:1px solid currentColor}
.pass{color:var(--good)} .fail{color:var(--bad)} .muted{color:var(--axis)}
table{border-collapse:collapse;width:100%;margin:8px 0} th,td{text-align:left;padding:4px 8px;
border-bottom:1px solid var(--grid);vertical-align:top} th{color:var(--axis);font-weight:500}
.grid{display:grid;grid-template-columns:1fr;gap:18px} figure{margin:0;position:relative}
figcaption{font-weight:600;margin-bottom:2px} svg.chart{width:100%;height:auto;display:block}
.tip{position:absolute;pointer-events:none;background:var(--surface);border:1px solid var(--grid);
border-radius:4px;padding:4px 8px;font-size:12px;display:none;white-space:nowrap;box-shadow:0 1px 4px #0002}
details summary{cursor:pointer;color:var(--axis)} code{font-size:12px}
"""

_PAGE_SCRIPT: Final = """
const data = JSON.parse(document.getElementById('soak-data').textContent);
const L = %d, W = %d, T = %d, H = %d;
document.querySelectorAll('figure').forEach(fig => {
  const svg = fig.querySelector('svg'), tip = fig.querySelector('.tip');
  const chart = data.charts.find(c => c.id === svg.dataset.chart);
  const ns = 'http://www.w3.org/2000/svg';
  const line = document.createElementNS(ns, 'line');
  line.setAttribute('y1', T); line.setAttribute('y2', T + H); line.setAttribute('stroke', 'var(--axis)');
  line.setAttribute('stroke-width', '1'); line.style.display = 'none'; svg.appendChild(line);
  svg.addEventListener('mousemove', ev => {
    const box = svg.getBoundingClientRect(), scale = box.width / %d;
    const px = (ev.clientX - box.left) / scale;
    const t = Math.max(0, Math.min(1, (px - L) / W)) * data.seconds;
    let best = data.samples[0];
    for (const s of data.samples) if (Math.abs(s.t - t) < Math.abs(best.t - t)) best = s;
    const x = L + W * best.t / data.seconds;
    line.setAttribute('x1', x); line.setAttribute('x2', x); line.style.display = '';
    tip.innerHTML = `<b>${(best.t / 60).toFixed(1)} min</b><br>` + chart.keys.map(k =>
      `${data.labels[k]}: ${best[k] ?? 'n/a'}`).join('<br>');
    tip.style.display = 'block';
    tip.style.left = Math.min(ev.clientX - box.left + 12, box.width - 170) + 'px';
    tip.style.top = (ev.clientY - box.top + 12) + 'px';
  });
  svg.addEventListener('mouseleave', () => { tip.style.display = 'none'; line.style.display = 'none'; });
});
""" % (_L, _W - _L - _R, _T, _H - _T - _B, _W)


def _cell(text: str) -> str:
    """A table cell's text as HTML: escaped, with `code` spans."""
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", html.escape(text))


def render_html(run: dict[str, Any]) -> str:
    """A page with the outcome, the tables of `report_tables`, a chart a metric (hover for each sample's values),
    the caveats and the samples."""
    result = run["verdict"]
    meta = run["meta"]
    outcome = result.get("outcome", "pass" if result["passed"] else "fail")
    failures = "".join(f"<li>{html.escape(f)}</li>" for f in result["failures"])
    tables = "".join(
        f"<h2>{html.escape(title)}</h2>" + (f'<p class="muted">{html.escape(note)}</p>' if note else "")
        + "<table><tr>" + "".join(f"<th>{html.escape(h)}</th>" for h in header) + "</tr>"
        + "".join("<tr>" + "".join(f"<td>{_cell(c)}</td>" for c in row) + "</tr>" for row in rows) + "</table>"
        for title, note, header, rows in report_tables(run))
    figures = "".join(
        f'<figure><figcaption>{html.escape(c.title)} <span class="muted">({html.escape(c.unit)})</span>'
        f'</figcaption>{chart_svg(run, c)}<div class="tip"></div></figure>' for c in CHARTS)
    caveats = "".join(f"<li>{_cell(caveat)}</li>" for caveat in CAVEATS)
    columns = ["t", "rss_mib", "connections", "streams", "hub_members", "hub_keys", "queue_depth", "pending_max",
               "latency_p50_ms", "latency_p99_ms", "deliveries", "tasks", "fds", "load_1m"]
    table = "".join("<tr>" + "".join(f"<td>{s.get(k, '')}</td>" for k in columns) + "</tr>" for s in run["samples"])
    data = json.dumps({"seconds": max(run["seconds"], max((s["t"] for s in run["samples"]), default=0)),
                       "samples": run["samples"], "labels": LABELS,
                       "charts": [{"id": c.id, "keys": list(c.keys)} for c in CHARTS]}).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>One-hour soak: GraphQL subscriptions</title><style>{_PAGE_STYLE}</style></head>
<body><main class="viz-root">
<h1>One-hour soak: GraphQL subscriptions</h1>
<p><span class="verdict {'pass' if outcome == 'pass' else 'fail'}">{_OUTCOME[outcome]}</span>
<span class="muted">{html.escape(meta['date'])} · measured at commit
<code>{html.escape(meta.get('measurement_commit') or meta['commit'])}</code>{_cell(_verdict_note(meta))} ·
{html.escape(meta['machine'])} · ticket 17tnw2bt8fk</span></p>
<p>{_cell(_lede(run))}</p>
{f'<h2>Failures</h2><ul>{failures}</ul>' if failures else ''}
{tables}
<h2>Charts</h2><p class="muted">The warm-up is shaded, and the dashed line marks the start of the last 30 minutes.
Hover over a chart to see each sample's values.</p>
<div class="grid">{figures}</div>
<h2>Caveats</h2><ul>{caveats}</ul>
<details><summary>Every sample (table view)</summary><table><tr>{''.join(f'<th>{c}</th>' for c in columns)}</tr>
{table}</table></details>
</main><script type="application/json" id="soak-data">{data}</script><script>{_PAGE_SCRIPT}</script></body></html>
"""


def with_cores(samples: list[dict[str, Any]]) -> None:
    """Set each sample's `server_cores`: the server's CPU seconds since the sample before, a second (None for the
    first, or without `cpu_s`)."""
    if samples:
        samples[0]["server_cores"] = None
    for before, now in itertools.pairwise(samples):
        ok = before.get("cpu_s") is not None and now.get("cpu_s") is not None and now["t"] > before["t"]
        now["server_cores"] = round((now["cpu_s"] - before["cpu_s"]) / (now["t"] - before["t"]), 3) if ok else None


def write_outputs(run: dict[str, Any], directory: Path) -> None:
    """`results.json`, `summary.md`, `charts/*.svg` and `report.html` of `run` in `directory`."""
    with_cores(run["samples"])
    run["verdict"] = verdict(run)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "results.json").write_text(json.dumps(run, indent=1) + "\n")
    (directory / "charts").mkdir(exist_ok=True)
    for chart in CHARTS:
        (directory / "charts" / f"{chart.id}.svg").write_text(chart_svg(run, chart, standalone=True) + "\n")
    summary = summary_markdown(run)
    if (directory / "analysis.md").exists():  # a reading of the run written by hand, beside the generated summary
        summary = summary.replace("\n\n", "\n\nRead with [the analysis of this run](analysis.md).\n\n", 1)
    (directory / "summary.md").write_text(summary + "\n")
    (directory / "report.html").write_text(render_html(run))


def _commit() -> str:
    return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                          text=True).stdout.strip()


async def _main(args: argparse.Namespace) -> dict[str, Any]:
    args.out.mkdir(parents=True, exist_ok=True)
    load_before = os.getloadavg()[0]
    measured = _commit()  # the code that runs: HEAD may move while an hour goes by
    with (args.out / "progress.jsonl").open("w") as progress:
        async with server(args.callers, args.out / "server.log") as target:
            run = await soak(target, seconds=args.seconds, warmup=args.warmup, span=args.span, base=args.subscribers,
                             churn=args.churn, rate=args.rate, sample_every=args.sample_every, progress=progress)
    run["meta"] = {
        "date": datetime.now(UTC).isoformat(timespec="seconds"), "commit": measured, "measurement_commit": measured,
        "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
        "server": "local Granian, 1 worker, memory broker, SQLite, default send queue",
        "load_average_before": round(load_before, 2), "load_average_after": round(os.getloadavg()[0], 2),
        "args": {"seconds": args.seconds, "warmup": args.warmup, "span": args.span, "subscribers": args.subscribers,
                 "callers": args.callers, "churn": args.churn, "rate": args.rate, "sample_every": args.sample_every},
    }
    return run


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=3900.0, help="the soak's length, warm-up included")
    parser.add_argument("--warmup", type=float, default=300.0)
    parser.add_argument("--span", type=float, default=600.0, help="the p99 windows' length")
    parser.add_argument("--subscribers", type=int, default=100)
    parser.add_argument("--callers", type=int, default=10)
    parser.add_argument("--churn", type=int, default=5)
    parser.add_argument("--rate", type=float, default=20.0)
    parser.add_argument("--sample-every", type=float, default=10.0)
    parser.add_argument("--out", type=Path, default=ROOT / "bench" / "ladder" / "soak-1h")
    parser.add_argument("--render", type=Path, default=None, metavar="DIR",
                        help="write the summary and charts again from DIR/results.json; run nothing")
    parser.add_argument("--measured-at", default=None, metavar="COMMIT",
                        help="with --render: the commit whose code measured the run, where results.json does not say")
    args = parser.parse_args()
    if args.render is not None:
        run = json.loads((args.render / "results.json").read_text())
        run["meta"]["rendered_commit"] = _commit()
        if args.measured_at:
            run["meta"]["measurement_commit"] = args.measured_at
        write_outputs(run, args.render)
    else:
        if args.seconds < args.warmup + 2 * args.span:
            parser.error("--seconds must cover the warm-up and both p99 windows")
        run = asyncio.run(_main(args))
        write_outputs(run, args.out)
    result = run["verdict"]
    print(json.dumps({"passed": result["passed"], "failures": result["failures"], "p99": result["p99"]}, indent=2))
    if not result["passed"]:
        sys.exit(1)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        main()
