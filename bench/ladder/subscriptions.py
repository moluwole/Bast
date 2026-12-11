"""The subscriptions rung: how many events a second one Bast process delivers to N GraphQL subscribers, and how
long an event takes to reach the last of them.

    python -m bench.ladder.subscriptions --subscribers 200 --publishes 100 --runs 3
        [--selection flat|relation] [--callers N] [--open-loop [--max-in-flight 64]] [--no-realtime]
        [--url ws://host:port/graphql] [--out bench/ladder/results-subscriptions.json --label NAME]

Without `--url` it starts the rung's app (`bench.ladder.subscriptions_app`, SQLite) under Granian with one
worker on a free local port, as the realtime rung does, and stops it after. Needs `pip install -e ".[dev]"`
(Granian, the `websockets` and `httpx` clients). The load client runs in this process, so on one machine it
competes with the server for CPU: the numbers depend on the machine and on what else runs on it, are comparable
only from run to run on the same quiet machine, and are not a gate. With `--url` the server must be this app (a
`Tick` model with a `board`, `bump` action, realtime door), and `--callers` must be 1.

Each run starts a fresh server (a fresh database); the report gives every run and the median of each measure.
With `--out` and `--label` the report is stored under `configurations.<label>` of that file, beside the others.
Read the numbers as:

- **Latency is end to end.** For each publish: from just before the create request is sent until the last of
  the N subscribers has received the event (`e2e_p50_ms`, `e2e_p99_ms`), on this machine's one clock.
- **Closed loop.** One publisher creates a `Tick` over REST (`POST /api/ticks`) and waits for the answer before
  the next: the rate is what the server delivered at that pace, not a ceiling.
- **Open loop** (`--open-loop`). The same publishes with 1, 2, 4, ... creates in flight, until the delivered
  rate stops rising (two steps in a row under 5% above the best) or `--max-in-flight`: the best rate is the
  ceiling, reported with the in-flight count and latency it was reached at.
- **What each event costs.** After the commit the server publishes, re-reads the record once for each receiver
  group (distinct caller: actor and organization) among the subscribers, through their list scopes and `get`
  policy, and renders the query for each subscription. `--selection relation` adds the tick's `board` to the
  selection: one relation load per receiver group per event. `--callers N` spreads the sockets round-robin
  over N signed-in users, so N receiver groups and N re-reads (and relation loads) per event; with 1 (the
  default) every socket is anonymous, one group, the cheapest case.
- **The cheapest transport.** The server runs the memory broker, one worker, and `REALTIME_SEND_QUEUE=4096`;
  the per-caller and pending-handshake limits are lifted, because every socket comes from 127.0.0.1.
- **The server's footprint.** With a local server, its processes' peak resident memory and CPU seconds.
- **Unexpected closes** (a socket the server closed) are counted and that subscriber stops taking part; the run
  goes on. It should be 0.

Phases:

1. **subscribe**: open `--subscribers` graphql-transport-ws sockets (`--open-concurrency` handshakes in flight),
   `connection_init` (with a caller's token when `--callers` > 1), subscribe to `tickCreated`, then create
   warm-up ticks until every subscriber has received one (there is no acknowledgement of a subscription, so
   this is how the client knows they are all registered).
2. **fan-out**: create `--publishes` ticks, one in flight (closed loop), then, with `--open-loop`, the
   saturation steps above.
3. **realtime phase** (skipped with `--no-realtime`): the same number of sockets on the realtime door
   subscribe to one record and `bump` it `--publishes` times over the socket (an action that saves an
   existing record and `publish_record`s); each receiver reads the record again as itself. It is not a
   like-for-like comparison with the GraphQL phase, which creates a record over REST with a commit and renders
   a query per subscription: it is shown for scale only.
"""

import argparse
import asyncio
import contextlib
import json
import os
import platform
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from bench.ladder.realtime import _percentile, _usage  # pyright: ignore[reportPrivateUsage]  # the realtime rung's helpers

ROOT: Final = Path(__file__).resolve().parents[2]
SUBPROTOCOL: Final = "graphql-transport-ws"
SELECTIONS: Final = {
    "flat": "subscription { tickCreated { id n } }",
    "relation": "subscription { tickCreated { id n board { id name } } }",
}
BOARD_ID: Final = 1
ROUND_TIMEOUT: Final = 120.0
"""Seconds a round of publishes may take to reach every subscriber before it is reported incomplete."""
NOTE: Final = (
    "Machine-dependent numbers: the load client and the server share this machine's CPU, so they are a floor for "
    "the server, comparable only run to run on the same quiet machine. Not a gate. Latency is end to end: from "
    "before the publishing request until the last of the N subscribers receives the event. The realtime phase "
    "is not like-for-like (it publishes over the socket on an existing record; the GraphQL phase creates over "
    "REST with a commit)."
)

_closed: list[int] = [0]
"""Sockets the server closed during the current run (`measure` resets it)."""


def _ms(values: list[float]) -> dict[str, float]:
    return {
        "e2e_p50_ms": round(_percentile(values, 0.50) * 1000, 2),
        "e2e_p99_ms": round(_percentile(values, 0.99) * 1000, 2),
    }


@asynccontextmanager
async def _server(callers: int = 1) -> AsyncGenerator[tuple[str, int, list[str]]]:
    """A local server on a fresh database: its URL, pid, and one access token per caller (none for 1)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="bast-bench-subscriptions-") as directory:
        env = {
            **os.environ,
            "PYTHONPATH": str(ROOT),
            "APP_KEY": "bench-subscriptions-key-at-least-32-bytes-long",
            "DATABASE_URL": f"sqlite+aiosqlite:///{directory}/bench.db",
            "REALTIME_BROKER": "memory",
            "REALTIME_MAX_CONNECTIONS_PER_USER": "1000000",  # anonymous sockets all count against 127.0.0.1
            "REALTIME_MAX_PENDING_PER_ADDRESS": "1000000",  # every handshake comes from 127.0.0.1 at once
            "REALTIME_MAX_PENDING": "1000000",
            "REALTIME_SEND_QUEUE": "4096",
        }
        setup = subprocess.run(
            [sys.executable, "-m", "bench.ladder.subscriptions_app", "--callers", str(callers if callers > 1 else 0)],
            cwd=ROOT, env=env, check=True, capture_output=True, text=True,
        )
        tokens: list[str] = json.loads(setup.stdout.strip().splitlines()[-1])["tokens"]
        process = subprocess.Popen(
            [sys.executable, "-m", "granian", "--interface", "asgi", "--factory", "--host", "127.0.0.1",
             "--port", str(port), "--workers", "1", "--backlog", "4096", "bench.ladder.subscriptions_app:create_app"],
            cwd=ROOT, env=env,
        )
        url = f"ws://127.0.0.1:{port}/graphql"
        try:
            deadline = time.monotonic() + 60
            while True:  # the main process listens before its worker serves: wait for a whole handshake and ack
                if process.poll() is not None:
                    raise RuntimeError(f"Granian exited with code {process.returncode}")
                try:
                    await (await _open(url)).close()
                    break
                except (OSError, RuntimeError, TimeoutError):
                    if time.monotonic() > deadline:
                        raise TimeoutError("Granian did not serve within 60 s") from None
                    await asyncio.sleep(0.2)
            yield url, process.pid, tokens
        finally:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()


async def _open(url: str, token: str | None = None) -> Any:
    from websockets.asyncio.client import connect

    ws = await connect(url, subprotocols=[SUBPROTOCOL], max_queue=None, open_timeout=60, ping_interval=None)  # pyright: ignore[reportArgumentType]
    payload = {"token": token} if token is not None else {}
    await ws.send(json.dumps({"type": "connection_init", "payload": payload}))
    ack = json.loads(await ws.recv())
    if ack.get("type") != "connection_ack":
        raise RuntimeError(f"connection refused: {ack}")
    return ws


async def _open_realtime(url: str, token: str | None = None) -> Any:
    from websockets.asyncio.client import connect

    ws = await connect(url, max_queue=None, open_timeout=60, ping_interval=None)
    await ws.send('{"type":"auth"}')
    ready = json.loads(await ws.recv())
    if ready.get("type") != "ready":
        raise RuntimeError(f"auth refused: {ready}")
    return ws


async def _open_all(opener: Any, url: str, count: int, concurrency: int, tokens: list[str]) -> tuple[list[Any], float]:
    """`count` sockets; socket i signs in with `tokens[i % len(tokens)]`, or anonymously with no tokens."""
    gate = asyncio.Semaphore(concurrency)

    async def one(index: int) -> Any:
        async with gate:
            try:
                return await opener(url, tokens[index % len(tokens)] if tokens else None)
            except OSError as exc:
                if exc.errno == 24:  # EMFILE
                    raise SystemExit(
                        f"Out of file descriptors opening {count} sockets: raise the limit (ulimit -n {count * 2 + 256}) "
                        "and run again"
                    ) from None
                raise

    started = time.perf_counter()
    sockets = await asyncio.gather(*(one(index) for index in range(count)))
    return list(sockets), time.perf_counter() - started


class _Fanout:
    """One fan-out phase: a receiver per socket, a publisher, and the clock. Publishes go in rounds; a round
    ends when every live subscriber has received every one of its publishes (or after `ROUND_TIMEOUT`)."""

    def __init__(self, sockets: list[Any]) -> None:
        self.sockets = sockets
        self.alive = len(sockets)
        self.sent: dict[int, float] = {}
        self.last: dict[int, float] = {}
        self.warm: list[asyncio.Event] = [asyncio.Event() for _ in sockets]
        self.round: set[int] = set()
        self.received = 0
        self.done = asyncio.Event()
        self.next_n = 0
        self.receivers: list[asyncio.Task[None]] = []

    def decode(self, message: dict[str, Any]) -> int | None:
        """The `n` an incoming frame carries, or None for a frame that is not an event."""
        raise NotImplementedError

    async def subscribe(self) -> None:
        raise NotImplementedError

    async def publish(self, n: int) -> None:
        raise NotImplementedError

    def _check(self) -> None:
        if self.round and self.received >= len(self.round) * self.alive:
            self.done.set()

    async def receive(self, ws: Any, warm: asyncio.Event) -> None:
        from websockets.exceptions import ConnectionClosed

        while True:
            try:
                message = json.loads(await ws.recv())
            except ConnectionClosed:
                _closed[0] += 1
                self.alive -= 1
                warm.set()
                self._check()
                return
            if message.get("type") == "ping":
                await ws.send('{"type":"pong"}')
                continue
            n = self.decode(message)
            if n is None:
                continue
            warm.set()
            if n in self.round:
                now = time.perf_counter()
                self.last[n] = max(self.last.get(n, 0.0), now)
                self.received += 1
                self._check()

    async def start(self) -> None:
        """Start the receivers, subscribe, and publish warm-up events (n = -1) until every socket has one."""
        self.receivers = [asyncio.create_task(self.receive(ws, warm)) for ws, warm in zip(self.sockets, self.warm, strict=True)]
        await self.subscribe()
        deadline = time.monotonic() + 120
        while not all(warm.is_set() for warm in self.warm):
            if time.monotonic() > deadline:
                raise TimeoutError("not every subscription received a warm-up event within 120 s")
            await self.publish(-1)
            await asyncio.sleep(0.25)

    async def stop(self) -> None:
        for task in self.receivers:
            task.cancel()
        await asyncio.gather(*self.receivers, return_exceptions=True)

    async def run_round(self, publishes: int, in_flight: int) -> dict[str, Any]:
        """Publish `publishes` events with at most `in_flight` publishing requests outstanding."""
        numbers = list(range(self.next_n, self.next_n + publishes))
        self.next_n += publishes
        self.received = 0
        self.done.clear()
        self.round = set(numbers)
        gate = asyncio.Semaphore(in_flight)

        async def one(n: int) -> None:
            async with gate:
                self.sent[n] = time.perf_counter()
                await self.publish(n)

        started = time.perf_counter()
        await asyncio.gather(*(one(n) for n in numbers))
        complete = True
        try:
            await asyncio.wait_for(self.done.wait(), ROUND_TIMEOUT)
        except TimeoutError:
            complete = False
        delivered = self.received
        self.round = set()
        ends = [self.last[n] for n in numbers if n in self.last]
        elapsed = max(max(ends, default=started) - started, 1e-9)
        delays = [self.last[n] - self.sent[n] for n in numbers if n in self.last]
        result: dict[str, Any] = {
            "in_flight": in_flight, "publishes": publishes, "subscribers": self.alive, "delivered": delivered,
            "seconds": round(elapsed, 3), "delivered_per_s": round(delivered / elapsed, 1), **_ms(delays),
        }
        if not complete:
            result["incomplete"] = True
        return result


class _GraphQLFanout(_Fanout):
    def __init__(self, sockets: list[Any], base: str, query: str) -> None:
        super().__init__(sockets)
        import httpx

        self.query = query
        self.http = httpx.AsyncClient(base_url=base, timeout=60, limits=httpx.Limits(max_connections=256))

    def decode(self, message: dict[str, Any]) -> int | None:
        if message.get("type") != "next":
            if message.get("type") in ("error", "complete"):
                raise RuntimeError(f"subscription ended: {message}")
            return None
        payload = message["payload"]
        if payload.get("errors") or payload.get("data") is None:
            raise RuntimeError(f"event failed: {payload}")
        return int(payload["data"]["tickCreated"]["n"])

    async def subscribe(self) -> None:
        for ws in self.sockets:
            await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": self.query}}))

    async def publish(self, n: int) -> None:
        answer = await self.http.post("/api/ticks", json={"n": n, "board_id": BOARD_ID})
        if answer.status_code >= 300:
            raise RuntimeError(f"create failed: {answer.status_code} {answer.text}")

    async def close(self) -> None:
        await self.http.aclose()


class _RealtimeFanout(_Fanout):
    def __init__(self, sockets: list[Any], publisher: Any, tick_id: int) -> None:
        super().__init__(sockets)
        self.publisher = publisher
        self.tick_id = tick_id

    def decode(self, message: dict[str, Any]) -> int | None:
        if message.get("type") != "message":
            return None
        return int(message["data"]["n"])

    async def subscribe(self) -> None:
        for index, ws in enumerate(self.sockets):
            await ws.send(json.dumps({"type": "subscribe", "id": f"s{index}", "channel": f"ticks.{self.tick_id}"}))

    async def publish(self, n: int) -> None:
        await self.publisher.send(json.dumps({"type": "call", "id": f"b{n}", "action": "bump",
                                              "input": {"tick_id": self.tick_id, "n": n}}))
        answer = json.loads(await self.publisher.recv())
        if answer.get("type") != "result":
            raise RuntimeError(f"bump failed: {answer}")


def _base(url: str) -> str:
    return url.replace("ws://", "http://", 1).replace("wss://", "https://", 1).removesuffix("/graphql")


def in_flight_steps(maximum: int) -> list[int]:
    """1, 2, 4, ... up to and including `maximum`."""
    steps = [1]
    while steps[-1] * 2 <= maximum:
        steps.append(steps[-1] * 2)
    if steps[-1] != maximum:
        steps.append(maximum)
    return steps


def saturated(rates: Iterable[float]) -> bool:
    """Whether the delivered rate has stopped rising: the last two steps were each under 5% above the best
    before them."""
    rates = list(rates)
    if len(rates) < 3:
        return False
    best = max(rates[:-2])
    return all(rate < best * 1.05 for rate in rates[-2:])


async def _graphql_phase(
    url: str, subscribers: int, publishes: int, concurrency: int, query: str, tokens: list[str], open_loop: bool,
    max_in_flight: int,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    sockets, opened = await _open_all(_open, url, subscribers, concurrency, tokens)
    fanout = _GraphQLFanout(sockets, _base(url), query)
    saturation: dict[str, Any] | None = None
    try:
        await fanout.start()
        closed = await fanout.run_round(publishes, 1)
        if open_loop:
            steps: list[dict[str, Any]] = []
            for in_flight in in_flight_steps(max_in_flight):
                steps.append(await fanout.run_round(publishes, in_flight))
                if saturated(step["delivered_per_s"] for step in steps):
                    break
            ceiling = max(steps, key=lambda step: step["delivered_per_s"])
            saturation = {"ceiling": ceiling, "steps": steps}
    finally:
        await fanout.stop()
        await fanout.close()
        await asyncio.gather(*(ws.close() for ws in sockets), return_exceptions=True)
    return {"open_seconds": round(opened, 3), **closed}, saturation


async def _realtime_phase(url: str, subscribers: int, publishes: int, concurrency: int) -> dict[str, Any]:
    import httpx

    realtime_url = url.removesuffix("/graphql") + "/realtime"
    async with httpx.AsyncClient(base_url=_base(url), timeout=60) as http:
        created = await http.post("/api/ticks", json={"n": -2, "board_id": BOARD_ID})
        tick_id = created.json()["id"]
    sockets, opened = await _open_all(_open_realtime, realtime_url, subscribers, concurrency, [])
    publisher = await _open_realtime(realtime_url)
    fanout = _RealtimeFanout(sockets, publisher, tick_id)
    try:
        await fanout.start()
        result = await fanout.run_round(publishes, 1)
    finally:
        await fanout.stop()
        await publisher.close()
        await asyncio.gather(*(ws.close() for ws in sockets), return_exceptions=True)
    return {"open_seconds": round(opened, 3), **result}


async def measure(
    url: str,
    subscribers: int,
    publishes: int,
    open_concurrency: int,
    realtime: bool = True,
    pid: int | None = None,
    *,
    selection: str = "flat",
    tokens: list[str] | None = None,
    open_loop: bool = False,
    max_in_flight: int = 64,
) -> dict[str, Any]:
    peak = 0
    sampling = True

    async def sample() -> None:
        nonlocal peak
        while sampling and pid is not None:
            usage = _usage(pid)
            if usage is not None:
                peak = max(peak, usage[0])
            await asyncio.sleep(0.5)

    _closed[0] = 0
    before = _usage(pid) if pid is not None else None
    sampler = asyncio.create_task(sample())
    try:
        graphql, saturation = await _graphql_phase(
            url, subscribers, publishes, open_concurrency, SELECTIONS[selection], tokens or [], open_loop, max_in_flight
        )
        graphql_closed, _closed[0] = _closed[0], 0
        comparison = await _realtime_phase(url, subscribers, publishes, open_concurrency) if realtime else None
        realtime_closed = _closed[0]
    finally:
        sampling = False
        with contextlib.suppress(asyncio.CancelledError):
            await sampler
    after = _usage(pid) if pid is not None else None
    server = None
    if before is not None and after is not None:
        server = {"peak_rss_mib": round(peak / 1024, 1), "cpu_seconds": round(after[1] - before[1], 1)}
    return {"graphql": graphql, "open_loop": saturation, "realtime": comparison,
            "unexpected_closes": {"graphql": graphql_closed, "realtime": realtime_closed if realtime else None},
            "server": server}


HEADLINE: Final = ("delivered_per_s", "e2e_p50_ms", "e2e_p99_ms")


def _median(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """The median of each headline measure across `runs`."""
    medians: dict[str, Any] = {}
    for phase in ("graphql", "realtime"):
        if all(run[phase] is not None for run in runs):
            medians[phase] = {key: round(statistics.median(run[phase][key] for run in runs), 1) for key in HEADLINE}
    if all(run["open_loop"] is not None for run in runs):
        ceilings = [run["open_loop"]["ceiling"] for run in runs]
        medians["open_loop_ceiling"] = {
            key: round(statistics.median(c[key] for c in ceilings), 1) for key in (*HEADLINE, "in_flight")
        }
    medians["unexpected_closes"] = {
        phase: sum(run["unexpected_closes"][phase] or 0 for run in runs) for phase in ("graphql", "realtime")
    }
    medians["incomplete_rounds"] = sum(
        1 for run in runs for step in _rounds(run) if step.get("incomplete")
    )
    servers = [run["server"] for run in runs if run["server"] is not None]
    if servers:
        medians["server"] = {
            "peak_rss_mib": round(statistics.median(s["peak_rss_mib"] for s in servers), 1),
            "cpu_seconds": round(statistics.median(s["cpu_seconds"] for s in servers), 1),
        }
    return medians


def _rounds(run: dict[str, Any]) -> list[dict[str, Any]]:
    rounds = [run["graphql"]]
    if run["open_loop"] is not None:
        rounds += run["open_loop"]["steps"]
    if run["realtime"] is not None:
        rounds.append(run["realtime"])
    return rounds


def _load() -> list[float] | None:
    return [round(value, 2) for value in os.getloadavg()] if hasattr(os, "getloadavg") else None


async def _main(args: argparse.Namespace) -> dict[str, Any]:
    if args.url and args.callers > 1:
        raise SystemExit("--callers above 1 needs the local server (it creates the users): drop --url")
    load_before = _load()
    runs: list[dict[str, Any]] = []
    options = {"selection": args.selection, "open_loop": args.open_loop, "max_in_flight": args.max_in_flight}
    for _ in range(args.runs):
        if args.url:
            runs.append(await measure(args.url, args.subscribers, args.publishes, args.open_concurrency,
                                      not args.no_realtime, **options))
        else:
            async with _server(args.callers) as (url, pid, tokens):
                runs.append(await measure(url, args.subscribers, args.publishes, args.open_concurrency,
                                          not args.no_realtime, pid, tokens=tokens, **options))
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return {
        "meta": {
            "date": datetime.now(UTC).isoformat(timespec="seconds"),
            "commit": commit,
            "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
            "load_average_before": load_before,
            "load_average_after": _load(),
            "server": args.url or "local Granian, 1 worker, memory broker, SQLite",
            "args": {"subscribers": args.subscribers, "publishes": args.publishes,
                     "open_concurrency": args.open_concurrency, "runs": args.runs, "selection": args.selection,
                     "callers": args.callers, "open_loop": args.open_loop,
                     "max_in_flight": args.max_in_flight if args.open_loop else None,
                     "realtime": not args.no_realtime},
            "send_queue": None if args.url else 4096,
        },
        "median": _median(runs),
        "runs": runs,
    }


def store(path: Path, label: str, report: dict[str, Any]) -> None:
    """Put `report` under `configurations.<label>` of the results file at `path`, keeping the others."""
    existing: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
    configurations: dict[str, Any] = existing.get("configurations", {})
    configurations[label] = report
    path.write_text(json.dumps({"note": NOTE, "configurations": configurations}, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--subscribers", type=int, default=200)
    parser.add_argument("--publishes", type=int, default=100)
    parser.add_argument("--open-concurrency", type=int, default=200)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--selection", choices=sorted(SELECTIONS), default="flat",
                        help="flat: id and n; relation: also the tick's board (a belongs-to)")
    parser.add_argument("--callers", type=int, default=1,
                        help="distinct callers (receiver groups) the sockets are spread over; 1: all anonymous")
    parser.add_argument("--open-loop", action="store_true",
                        help="after the closed loop, raise the creates in flight until the delivered rate stops rising")
    parser.add_argument("--max-in-flight", type=int, default=64)
    parser.add_argument("--no-realtime", action="store_true", help="skip the realtime door's phase")
    parser.add_argument("--url", default=None, help="the app's ws://host:port/graphql (default: start a local one)")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--label", default=None, help="with --out: store the report under configurations.<label>")
    args = parser.parse_args()
    if args.callers < 1:
        parser.error("--callers must be at least 1")
    report = asyncio.run(_main(args))
    text = json.dumps(report, indent=2)
    print(text)
    if args.out is not None:
        if args.label:
            store(args.out, args.label, report)
        else:
            args.out.write_text(text + "\n")
    summary = report["median"]
    graphql = summary["graphql"]
    line = (f"median of {args.runs}: graphql closed loop: {graphql['delivered_per_s']} events/s "
            f"(e2e p50 {graphql['e2e_p50_ms']} ms, p99 {graphql['e2e_p99_ms']} ms)")
    if "open_loop_ceiling" in summary:
        ceiling = summary["open_loop_ceiling"]
        line += (f"; open-loop ceiling: {ceiling['delivered_per_s']} events/s at {ceiling['in_flight']} in flight "
                 f"(e2e p50 {ceiling['e2e_p50_ms']} ms, p99 {ceiling['e2e_p99_ms']} ms)")
    if "realtime" in summary:
        line += (f"; realtime (not like-for-like): {summary['realtime']['delivered_per_s']} msg/s "
                 f"(e2e p50 {summary['realtime']['e2e_p50_ms']} ms, p99 {summary['realtime']['e2e_p99_ms']} ms)")
    print(f"\n{line}; unexpected closes: {summary['unexpected_closes']}; "
          f"incomplete rounds: {summary['incomplete_rounds']}", file=sys.stderr)


if __name__ == "__main__":
    main()
