"""The realtime rung: how many WebSocket connections one Bast process holds, how many calls a second it
answers over them, and how fast a publication fans out to every subscriber.

    python -m bench.ladder.realtime --connections 1000 --duration 15 [--url ws://host:port/realtime]
                                    [--out bench/ladder/results-realtime.json]

Without `--url` it starts the rung's app (`bench.ladder.realtime_app`) under Granian with one worker on a
free local port, as the ladder runs each app, and stops it after. Needs `pip install -e ".[dev]"` (Granian,
the `websockets` client). The load client runs in this process, so on one machine it competes with the
server for CPU: the numbers are a floor for the server, comparable from run to run on the same machine.

Phases, on the same connections:

1. **connect**: open `--connections` sockets at once (`--open-concurrency` handshakes in flight) and
   authenticate each (anonymous): connections opened per second, and the p99 of open + auth.
2. **calls**: every connection calls `echo` in a loop, one call in flight each, for `--duration` seconds:
   calls answered per second (each is a message in and a message out), and the p50/p99 round trip.
3. **fan-out**: every connection subscribes to "ticks"; one more connection publishes `--publishes` ticks
   (calling `tick`, one in flight): messages delivered per second (publishes x subscribers / elapsed), and
   the p50/p99 from the publish call being sent to each subscriber receiving it.
"""

import argparse
import asyncio
import json
import os
import platform
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

ROOT: Final = Path(__file__).resolve().parents[2]


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]


def _ms(values: list[float]) -> dict[str, float]:
    return {
        "p50_ms": round(_percentile(values, 0.50) * 1000, 2),
        "p99_ms": round(_percentile(values, 0.99) * 1000, 2),
    }


@asynccontextmanager
async def _server() -> AsyncGenerator[str]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "APP_KEY": "bench-realtime-key-at-least-32-bytes-long",
        "REALTIME_BROKER": "memory",
        "REALTIME_MAX_CONNECTIONS_PER_USER": "1000000",  # anonymous sockets all count against 127.0.0.1
        "REALTIME_SEND_QUEUE": "4096",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "granian", "--interface", "asgi", "--factory", "--host", "127.0.0.1",
         "--port", str(port), "--workers", "1", "--backlog", "4096", "bench.ladder.realtime_app:create_app"],
        cwd=ROOT, env=env,
    )
    url = f"ws://127.0.0.1:{port}/realtime"
    try:
        deadline = time.monotonic() + 60
        while True:  # the main process listens before its worker serves: wait for a whole handshake and auth
            if process.poll() is not None:
                raise RuntimeError(f"Granian exited with code {process.returncode}")
            try:
                await (await _open(url)).close()
                break
            except (OSError, RuntimeError, TimeoutError):
                if time.monotonic() > deadline:
                    raise TimeoutError("Granian did not serve within 60 s") from None
                await asyncio.sleep(0.2)
        yield url
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()


async def _open(url: str) -> Any:
    from websockets.asyncio.client import connect

    ws = await connect(url, max_queue=None, open_timeout=60, ping_interval=None)
    await ws.send('{"type":"auth"}')
    ready = json.loads(await ws.recv())
    if ready.get("type") != "ready":
        raise RuntimeError(f"auth refused: {ready}")
    return ws


async def _connect_phase(url: str, count: int, concurrency: int) -> tuple[list[Any], dict[str, Any]]:
    gate = asyncio.Semaphore(concurrency)
    times: list[float] = []

    async def one() -> Any:
        async with gate:
            started = time.perf_counter()
            ws = await _open(url)
            times.append(time.perf_counter() - started)
            return ws

    started = time.perf_counter()
    sockets = await asyncio.gather(*(one() for _ in range(count)))
    elapsed = time.perf_counter() - started
    return list(sockets), {"connections": count, "seconds": round(elapsed, 3),
                           "connections_per_s": round(count / elapsed, 1), **_ms(times)}


async def _call_phase(sockets: list[Any], duration: float) -> dict[str, Any]:
    latencies: list[float] = []
    stop = time.perf_counter() + duration

    async def loop(ws: Any, index: int) -> None:
        n = 0
        while time.perf_counter() < stop:
            n += 1
            started = time.perf_counter()
            await ws.send(json.dumps({"type": "call", "id": f"c{n}", "action": "echo", "input": {"text": str(index)}}))
            answer = json.loads(await ws.recv())
            if answer.get("type") != "result":
                raise RuntimeError(f"call failed: {answer}")
            latencies.append(time.perf_counter() - started)

    started = time.perf_counter()
    await asyncio.gather(*(loop(ws, i) for i, ws in enumerate(sockets)))
    elapsed = time.perf_counter() - started
    return {"calls": len(latencies), "seconds": round(elapsed, 3),
            "calls_per_s": round(len(latencies) / elapsed, 1), **_ms(latencies)}


async def _fanout_phase(url: str, sockets: list[Any], publishes: int) -> dict[str, Any]:
    for index, ws in enumerate(sockets):
        await ws.send(json.dumps({"type": "subscribe", "id": f"s{index}", "channel": "ticks"}))
    for ws in sockets:
        answer = json.loads(await ws.recv())
        if answer.get("type") != "subscribed":
            raise RuntimeError(f"subscribe failed: {answer}")
    delays: list[float] = []

    async def receive(ws: Any) -> None:
        for _ in range(publishes):
            message = json.loads(await asyncio.wait_for(ws.recv(), 120))
            delays.append(time.time() - message["data"]["sent"])

    receivers = [asyncio.create_task(receive(ws)) for ws in sockets]
    publisher = await _open(url)
    started = time.perf_counter()
    try:
        for n in range(publishes):
            await publisher.send(json.dumps({"type": "call", "id": f"t{n}", "action": "tick",
                                             "input": {"n": n, "sent": time.time()}}))
            json.loads(await publisher.recv())
        await asyncio.gather(*receivers)
    finally:
        await publisher.close()
    elapsed = time.perf_counter() - started
    delivered = publishes * len(sockets)
    return {"publishes": publishes, "subscribers": len(sockets), "delivered": delivered,
            "seconds": round(elapsed, 3), "delivered_per_s": round(delivered / elapsed, 1), **_ms(delays)}


async def measure(url: str, connections: int, duration: float, publishes: int, open_concurrency: int) -> dict[str, Any]:
    sockets, connect = await _connect_phase(url, connections, open_concurrency)
    try:
        calls = await _call_phase(sockets, duration)
        fanout = await _fanout_phase(url, sockets, publishes)
    finally:
        await asyncio.gather(*(ws.close() for ws in sockets), return_exceptions=True)
    return {"connect": connect, "calls": calls, "fanout": fanout}


async def _main(args: argparse.Namespace) -> dict[str, Any]:
    if args.url:
        results = await measure(args.url, args.connections, args.duration, args.publishes, args.open_concurrency)
    else:
        async with _server() as url:
            results = await measure(url, args.connections, args.duration, args.publishes, args.open_concurrency)
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return {
        "meta": {
            "date": datetime.now(UTC).isoformat(timespec="seconds"),
            "commit": commit,
            "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
            "load_average": os.getloadavg() if hasattr(os, "getloadavg") else None,
            "server": args.url or "local Granian, 1 worker, memory broker",
            "args": {"connections": args.connections, "duration": args.duration, "publishes": args.publishes,
                     "open_concurrency": args.open_concurrency},
        },
        **results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--connections", type=int, default=1000)
    parser.add_argument("--duration", type=float, default=15.0)
    parser.add_argument("--publishes", type=int, default=50)
    parser.add_argument("--open-concurrency", type=int, default=200)
    parser.add_argument("--url", default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    report = asyncio.run(_main(args))
    text = json.dumps(report, indent=2)
    print(text)
    if args.out is not None:
        args.out.write_text(text + "\n")
    summary = report
    print(f"\nconnect: {summary['connect']['connections_per_s']} conn/s (p99 {summary['connect']['p99_ms']} ms); "
          f"calls: {summary['calls']['calls_per_s']}/s (p99 {summary['calls']['p99_ms']} ms); "
          f"fan-out: {summary['fanout']['delivered_per_s']} msg/s (p99 {summary['fanout']['p99_ms']} ms)",
          file=sys.stderr)


if __name__ == "__main__":
    main()
