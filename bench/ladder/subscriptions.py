"""The subscriptions rung: how many events a second one Bast process delivers to N GraphQL subscribers, and how
long each takes from the create to the receipt.

    python -m bench.ladder.subscriptions --subscribers 200 --publishes 200 --runs 3 [--url ws://host:port/graphql]
                                         [--out bench/ladder/results-subscriptions.json]

Without `--url` it starts the rung's app (`bench.ladder.subscriptions_app`, SQLite) under Granian with one
worker on a free local port, as the realtime rung does, and stops it after. Needs `pip install -e ".[dev]"`
(Granian, the `websockets` and `httpx` clients). The load client runs in this process, so on one machine it
competes with the server for CPU: the numbers are a floor for the server, comparable from run to run on the
same machine. With `--url` the server must be this app (a `Tick` model, `bump` action, realtime door).

Each run starts a fresh server (a fresh database) and does both phases; the report gives every run and the
median of each measure. Read the numbers as:

- **Closed loop.** One publisher creates a `Tick` over REST (`POST /ticks`) and waits for the answer before the
  next: the rate is what the server delivered at that pace, not an offered load it kept up with. An event is
  counted when the subscriber receives it.
- **What each event costs.** After the commit the server publishes, re-reads the record once for each distinct
  caller among the subscribers (their list scopes and `get` policy), and renders the query for each
  subscription. The callers here are all anonymous, so there is one re-read per event however many
  subscribers: it is the cheapest case the delivery path has. Authentication is not measured; many distinct
  callers would add a re-read each.
- **The cheapest transport.** The server runs the memory broker, one worker, and `REALTIME_SEND_QUEUE=4096`;
  the per-caller and pending-handshake limits are lifted, because every socket is one anonymous client.
- **One clock.** Latency is the receiver's clock minus the moment the create was sent; both are this machine's.
- **The server's footprint.** With a local server, its processes' peak resident memory and CPU seconds.
- **Unexpected closes** (a socket the server closed) are counted and that subscriber stops taking part; the run
  goes on. It should be 0: with lost sockets the rate counts fewer deliveries than it would have.

Phases:

1. **subscribe**: open `--subscribers` graphql-transport-ws sockets (`--open-concurrency` handshakes in flight),
   `connection_init`, subscribe `subscription { tickCreated { id n } }`, then create warm-up ticks until every
   subscriber has received one (there is no acknowledgement of a subscription, so this is how the client
   knows they are all registered).
2. **fan-out**: create `--publishes` ticks, one in flight: events delivered per second (publishes x
   subscribers / elapsed) and the p50/p99 from the create being sent to each subscriber receiving it.
3. **realtime comparison** (skipped with `--no-realtime`): the same number of sockets on the realtime door
   subscribe to one record and `bump` it `--publishes` times (an action that saves and `publish_record`s);
   each receiver reads the record again as itself. Same measures. It is the record fan-out the GraphQL
   subscription replaces, for the same N, not the same work: one record changing, not one created.
"""

import argparse
import asyncio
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
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from bench.ladder.realtime import _percentile, _usage  # pyright: ignore[reportPrivateUsage]  # the realtime rung's helpers

ROOT: Final = Path(__file__).resolve().parents[2]
SUBPROTOCOL: Final = "graphql-transport-ws"
QUERY: Final = "subscription { tickCreated { id n } }"

_closed: list[int] = [0]
"""Sockets the server closed during the current run (`measure` resets it)."""


def _ms(values: list[float]) -> dict[str, float]:
    return {
        "p50_ms": round(_percentile(values, 0.50) * 1000, 2),
        "p99_ms": round(_percentile(values, 0.99) * 1000, 2),
    }


@asynccontextmanager
async def _server() -> AsyncGenerator[tuple[str, int]]:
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
        subprocess.run([sys.executable, "-m", "bench.ladder.subscriptions_app"], cwd=ROOT, env=env, check=True)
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
            yield url, process.pid
        finally:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()


async def _open(url: str) -> Any:
    from websockets.asyncio.client import connect

    ws = await connect(url, subprotocols=[SUBPROTOCOL], max_queue=None, open_timeout=60, ping_interval=None)  # pyright: ignore[reportArgumentType]
    await ws.send('{"type":"connection_init","payload":{}}')
    ack = json.loads(await ws.recv())
    if ack.get("type") != "connection_ack":
        raise RuntimeError(f"connection refused: {ack}")
    return ws


async def _open_realtime(url: str) -> Any:
    from websockets.asyncio.client import connect

    ws = await connect(url, max_queue=None, open_timeout=60, ping_interval=None)
    await ws.send('{"type":"auth"}')
    ready = json.loads(await ws.recv())
    if ready.get("type") != "ready":
        raise RuntimeError(f"auth refused: {ready}")
    return ws


async def _open_all(opener: Any, url: str, count: int, concurrency: int) -> tuple[list[Any], float]:
    gate = asyncio.Semaphore(concurrency)

    async def one() -> Any:
        async with gate:
            try:
                return await opener(url)
            except OSError as exc:
                if exc.errno == 24:  # EMFILE
                    raise SystemExit(
                        f"Out of file descriptors opening {count} sockets: raise the limit (ulimit -n {count * 2 + 256}) "
                        "and run again"
                    ) from None
                raise

    started = time.perf_counter()
    sockets = await asyncio.gather(*(one() for _ in range(count)))
    return list(sockets), time.perf_counter() - started


class _Fanout:
    """One fan-out phase: a receiver per socket, a publisher, and the clock."""

    def __init__(self, sockets: list[Any], publishes: int) -> None:
        self.sockets = sockets
        self.publishes = publishes
        self.sent: dict[int, float] = {}
        self.delays: list[float] = []
        self.warm: list[asyncio.Event] = [asyncio.Event() for _ in sockets]
        self.last = 0.0

    def decode(self, message: dict[str, Any]) -> int | None:
        """The `n` an incoming frame carries, or None for a frame that is not an event."""
        raise NotImplementedError

    async def receive(self, ws: Any, warm: asyncio.Event) -> None:
        from websockets.exceptions import ConnectionClosed

        seen = 0
        while seen < self.publishes:
            try:
                message = json.loads(await asyncio.wait_for(ws.recv(), 120))
            except ConnectionClosed:
                _closed[0] += 1
                warm.set()
                return
            if message.get("type") == "ping":
                await ws.send('{"type":"pong"}')
                continue
            n = self.decode(message)
            if n is None:
                continue
            warm.set()
            if n >= 0:
                now = time.perf_counter()
                self.delays.append(now - self.sent[n])
                self.last = max(self.last, now)
                seen += 1

    async def publish(self, n: int) -> None:
        raise NotImplementedError

    async def run(self) -> dict[str, Any]:
        receivers = [asyncio.create_task(self.receive(ws, warm)) for ws, warm in zip(self.sockets, self.warm, strict=True)]
        try:
            await self.subscribe()
            deadline = time.monotonic() + 120
            while not all(warm.is_set() for warm in self.warm):  # warm-up events (n = -1) until all are registered
                if time.monotonic() > deadline:
                    raise TimeoutError("not every subscription received a warm-up event within 120 s")
                self.sent[-1] = time.perf_counter()
                await self.publish(-1)
                await asyncio.sleep(0.25)
            started = time.perf_counter()
            for n in range(self.publishes):
                self.sent[n] = time.perf_counter()
                await self.publish(n)
            await asyncio.gather(*receivers)
        finally:
            for task in receivers:
                task.cancel()
            await asyncio.gather(*receivers, return_exceptions=True)
        elapsed = max(self.last - started, 1e-9)
        delivered = len(self.delays)
        return {"publishes": self.publishes, "subscribers": len(self.sockets), "delivered": delivered,
                "seconds": round(elapsed, 3), "delivered_per_s": round(delivered / elapsed, 1), **_ms(self.delays)}

    async def subscribe(self) -> None:
        raise NotImplementedError


class _GraphQLFanout(_Fanout):
    def __init__(self, sockets: list[Any], publishes: int, base: str) -> None:
        super().__init__(sockets, publishes)
        import httpx

        self.http = httpx.AsyncClient(base_url=base, timeout=60)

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
            await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": QUERY}}))

    async def publish(self, n: int) -> None:
        answer = await self.http.post("/api/ticks", json={"n": n})
        if answer.status_code >= 300:
            raise RuntimeError(f"create failed: {answer.status_code} {answer.text}")

    async def close(self) -> None:
        await self.http.aclose()


class _RealtimeFanout(_Fanout):
    def __init__(self, sockets: list[Any], publishes: int, publisher: Any, tick_id: int) -> None:
        super().__init__(sockets, publishes)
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


async def _graphql_phase(url: str, subscribers: int, publishes: int, concurrency: int) -> dict[str, Any]:
    sockets, opened = await _open_all(_open, url, subscribers, concurrency)
    fanout = _GraphQLFanout(sockets, publishes, _base(url))
    try:
        result = await fanout.run()
    finally:
        await fanout.close()
        await asyncio.gather(*(ws.close() for ws in sockets), return_exceptions=True)
    return {"open_seconds": round(opened, 3), **result}


async def _realtime_phase(url: str, subscribers: int, publishes: int, concurrency: int) -> dict[str, Any]:
    import httpx

    realtime_url = url.removesuffix("/graphql") + "/realtime"
    async with httpx.AsyncClient(base_url=_base(url), timeout=60) as http:
        created = await http.post("/api/ticks", json={"n": -2})
        tick_id = created.json()["id"]
    sockets, opened = await _open_all(_open_realtime, realtime_url, subscribers, concurrency)
    publisher = await _open_realtime(realtime_url)
    fanout = _RealtimeFanout(sockets, publishes, publisher, tick_id)
    try:
        result = await fanout.run()
    finally:
        await publisher.close()
        await asyncio.gather(*(ws.close() for ws in sockets), return_exceptions=True)
    return {"open_seconds": round(opened, 3), **result}


async def measure(
    url: str, subscribers: int, publishes: int, open_concurrency: int, realtime: bool = True, pid: int | None = None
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
        graphql = await _graphql_phase(url, subscribers, publishes, open_concurrency)
        graphql_closed, _closed[0] = _closed[0], 0
        comparison = await _realtime_phase(url, subscribers, publishes, open_concurrency) if realtime else None
        realtime_closed = _closed[0]
    finally:
        sampling = False
        await sampler
    after = _usage(pid) if pid is not None else None
    server = None
    if before is not None and after is not None:
        server = {"peak_rss_mib": round(peak / 1024, 1), "cpu_seconds": round(after[1] - before[1], 1)}
    return {"graphql": graphql, "realtime": comparison, "unexpected_closes": {"graphql": graphql_closed,
            "realtime": realtime_closed if realtime else None}, "server": server}


def _median(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """The median of each headline measure across `runs`."""
    medians: dict[str, Any] = {}
    for phase in ("graphql", "realtime"):
        if all(run[phase] is not None for run in runs):
            medians[phase] = {key: round(statistics.median(run[phase][key] for run in runs), 1)
                              for key in ("delivered_per_s", "p50_ms", "p99_ms")}
    medians["unexpected_closes"] = {
        phase: sum(run["unexpected_closes"][phase] or 0 for run in runs) for phase in ("graphql", "realtime")
    }
    servers = [run["server"] for run in runs if run["server"] is not None]
    if servers:
        medians["server"] = {
            "peak_rss_mib": round(statistics.median(s["peak_rss_mib"] for s in servers), 1),
            "cpu_seconds": round(statistics.median(s["cpu_seconds"] for s in servers), 1),
        }
    return medians


async def _main(args: argparse.Namespace) -> dict[str, Any]:
    runs: list[dict[str, Any]] = []
    for _ in range(args.runs):
        if args.url:
            runs.append(await measure(args.url, args.subscribers, args.publishes, args.open_concurrency, not args.no_realtime))
        else:
            async with _server() as (url, pid):
                runs.append(await measure(url, args.subscribers, args.publishes, args.open_concurrency,
                                          not args.no_realtime, pid))
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return {
        "meta": {
            "date": datetime.now(UTC).isoformat(timespec="seconds"),
            "commit": commit,
            "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
            "load_average": os.getloadavg() if hasattr(os, "getloadavg") else None,
            "server": args.url or "local Granian, 1 worker, memory broker, SQLite",
            "args": {"subscribers": args.subscribers, "publishes": args.publishes,
                     "open_concurrency": args.open_concurrency, "runs": args.runs, "realtime": not args.no_realtime},
            "send_queue": None if args.url else 4096,
        },
        "median": _median(runs),
        "runs": runs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--subscribers", type=int, default=200)
    parser.add_argument("--publishes", type=int, default=100)
    parser.add_argument("--open-concurrency", type=int, default=200)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--no-realtime", action="store_true", help="skip the realtime door's record fan-out comparison")
    parser.add_argument("--url", default=None, help="the app's ws://host:port/graphql (default: start a local one)")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    report = asyncio.run(_main(args))
    text = json.dumps(report, indent=2)
    print(text)
    if args.out is not None:
        args.out.write_text(text + "\n")
    summary = report["median"]
    line = (f"median of {args.runs}: graphql: {summary['graphql']['delivered_per_s']} events/s "
            f"(p50 {summary['graphql']['p50_ms']} ms, p99 {summary['graphql']['p99_ms']} ms)")
    if "realtime" in summary:
        line += (f"; realtime: {summary['realtime']['delivered_per_s']} msg/s "
                 f"(p50 {summary['realtime']['p50_ms']} ms, p99 {summary['realtime']['p99_ms']} ms)")
    print(f"\n{line}; unexpected closes: {summary['unexpected_closes']}", file=sys.stderr)


if __name__ == "__main__":
    main()
