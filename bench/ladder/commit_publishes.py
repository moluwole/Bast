"""Broker publishes per commit: one context saves K rows of a subscribed model (`Tick`, `created`), in process, on
SQLite, and this counts the broker publishes its commit makes, the time they take, and the rows committed per
second (the whole context, saves and commit and publishes), with the process CPU time it took (steadier than
wall time on a busy machine). With no subscriber connected (the default) this measures the sending side, which
every write of a subscribed model pays.

With `--subscriber`, one anonymous graphql-transport-ws subscriber to `tickCreated { id n }` is connected in the
same process (the test client's socket) and reads every event in the background, so the delivery (the re-read
as its receiver group, the query's run, the frame) shares the measured loop; `delivered_ms` is the time from the
start of the context until it has received every row the commit published, `delivered_cpu_ms` the process CPU
time to that point, and `subscriber_received` the events it received per commit. The subscriber shares the loop and
the process with the writer, so the delivery's cost lands in the same numbers: compare with a run without it, under
the same label, run back to back (`<label>/<broker>` beside `<label>-subscriber/<broker>`). Each median comes with
its range over the repeats (`*_range_ms`). The report gives the process's peak resident memory (for the whole run,
`ru_maxrss`) and the load average before and after.

    uv run python -m bench.ladder.commit_publishes [--rows 1 100 500 1000 5000] [--repeat 3] [--subscriber]
        [--redis redis://127.0.0.1:6379/0] [--out bench/ladder/results-commit-publishes.json --label after]

Without `--redis` the broker is `memory`; with it, `redis` (one PUBLISH round trip per broker message). Rows past
`bast.subscriptions.CHANGES_PER_COMMIT` (1,000) are not published, so a row above it measures the cap too. The
`single` line is the common shape, one save per commit: the CPU time of each of `--single` such contexts.
"""

import argparse
import asyncio
import json
import os
import statistics
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from bench.ladder.common import PROTECTIONS_OFF


SUBSCRIBER_QUERY = "subscription { tickCreated { id n } }"


async def _measure(rows: list[int], repeat: int, single: int, subscriber: bool = False) -> list[dict[str, Any]]:
    from contextlib import AsyncExitStack

    from bast._context import context, system
    from bast.hooks import get_hooks
    from bast import subscriptions
    from bast.testing import TestClient
    from bast.testing.database import create_tables
    from bench.ladder.subscriptions_app import BOARD_ID, Board, Tick, create_app

    app = create_app()
    await create_tables(app.database.engine)
    results: list[dict[str, Any]] = []
    received = [0]
    reader: asyncio.Task[None] | None = None
    async with TestClient(app) as client, AsyncExitStack() as stack:
        async with context(actor=system("bench"), org=None, label="bench"):
            await Board(id=BOARD_ID, name="main").save()
        if subscriber:
            socket = await stack.enter_async_context(client.anonymous().graphql_socket())
            events = await socket.subscribe(SUBSCRIBER_QUERY)
            async with context(actor=system("bench"), org=None, label="bench"):
                await Tick(n=-1, board_id=BOARD_ID).save()  # no acknowledgement: its first event says it is held
            await events.next(timeout=30)

            async def drain() -> None:
                while True:
                    await events.next(timeout=3600)
                    received[0] += 1

            reader = asyncio.create_task(drain())
            stack.callback(reader.cancel)
        runtime = get_hooks().realtime
        assert runtime is not None
        broker = runtime.broker
        publish = broker.publish
        counted = {"publishes": 0, "seconds": 0.0}

        async def counting(message: dict[str, Any]) -> None:
            started = time.perf_counter()
            await publish(message)
            counted["seconds"] += time.perf_counter() - started
            counted["publishes"] += 1

        broker.publish = counting  # type: ignore[method-assign]
        for count in rows:
            runs: list[dict[str, float]] = []
            for _ in range(repeat):
                counted.update(publishes=0, seconds=0.0)
                received[0] = 0
                started, cpu_started = time.perf_counter(), time.process_time()
                async with context(actor=system("bench"), org=None, label="bench"):
                    for n in range(count):
                        await Tick(n=n, board_id=BOARD_ID).save()
                elapsed, cpu = time.perf_counter() - started, time.process_time() - cpu_started
                run = {
                    "publishes": counted["publishes"], "publish_s": counted["seconds"], "total_s": elapsed, "cpu_s": cpu,
                }
                if reader is not None:
                    expected = min(count, subscriptions.CHANGES_PER_COMMIT)
                    deadline = time.monotonic() + 120
                    while received[0] < expected:
                        if reader.done():  # its error (the socket closed, say) ends the run
                            reader.result()
                            raise RuntimeError("the subscriber stopped reading")
                        if time.monotonic() > deadline:
                            raise RuntimeError(f"the subscriber received {received[0]} of {expected} events in 120 s")
                        await asyncio.sleep(0.001)
                    run["delivered_s"] = time.perf_counter() - started
                    run["delivered_cpu_s"] = time.process_time() - cpu_started
                    run["received"] = received[0]
                runs.append(run)
            total = statistics.median(run["total_s"] for run in runs)
            results.append({
                "rows": count,
                # Rows past the cap are not published (a Bast before the cap had none: every row published).
                "capped": count > getattr(subscriptions, "CHANGES_PER_COMMIT", count),
                "publishes_per_commit": int(statistics.median(run["publishes"] for run in runs)),
                "publish_ms": round(statistics.median(run["publish_s"] for run in runs) * 1000, 2),
                "commit_ms": round(total * 1000, 2),
                "commit_range_ms": _range(run["total_s"] for run in runs),
                "cpu_ms": round(statistics.median(run["cpu_s"] for run in runs) * 1000, 2),
                "cpu_range_ms": _range(run["cpu_s"] for run in runs),
                "rows_per_s": round(count / total, 1),
            })
            if subscriber:
                results[-1]["delivered_ms"] = round(statistics.median(run["delivered_s"] for run in runs) * 1000, 2)
                results[-1]["delivered_range_ms"] = _range(run["delivered_s"] for run in runs)
                results[-1]["delivered_cpu_ms"] = round(
                    statistics.median(run["delivered_cpu_s"] for run in runs) * 1000, 2)
                results[-1]["subscriber_received"] = int(statistics.median(run["received"] for run in runs))
        if single:
            cpu = time.process_time()
            for n in range(single):
                async with context(actor=system("bench"), org=None, label="bench"):
                    await Tick(n=n, board_id=BOARD_ID).save()
            results.append({"single": single, "cpu_us_per_commit": round((time.process_time() - cpu) / single * 1e6, 1)})
    await app.database.engine.dispose()
    return results


def _range(seconds: Iterable[float]) -> list[float]:
    """The smallest and largest of `seconds`, in milliseconds."""
    values = list(seconds)
    return [round(min(values) * 1000, 2), round(max(values) * 1000, 2)]


def _peak_rss_mib() -> float:
    """This process's peak resident memory so far (`ru_maxrss`: bytes on macOS, KiB elsewhere)."""
    import resource
    import sys

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)


def _load() -> list[float] | None:
    return [round(value, 2) for value in os.getloadavg()] if hasattr(os, "getloadavg") else None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, nargs="+", default=[1, 100, 500, 1000, 5000])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--single", type=int, default=400, help="one-save commits for the `single` line (0: none)")
    parser.add_argument("--subscriber", action="store_true", help="connect one tickCreated subscriber in process")
    parser.add_argument("--redis", default=None, help="a Redis URL: use the redis broker (default: memory)")
    parser.add_argument("--out", type=Path, default=None, help="add the result to this JSON file, under --label")
    parser.add_argument("--label", default="run")
    args = parser.parse_args()
    load_before = _load()
    with tempfile.TemporaryDirectory() as folder:
        os.environ.setdefault("APP_KEY", "bench-" + "k" * 40)
        os.environ.update(PROTECTIONS_OFF)  # its app has auth, without mail or rate_limits
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{folder}/bench.db"
        os.environ["REALTIME_BROKER"] = "redis" if args.redis else "memory"
        if args.redis:
            os.environ["REDIS_URL"] = args.redis
        results = asyncio.run(_measure(args.rows, args.repeat, args.single, args.subscriber))
    report = {"broker": os.environ["REALTIME_BROKER"], "subscriber": args.subscriber,
              "load_average": {"before": load_before, "after": _load()},
              "peak_rss_mib": _peak_rss_mib(), "results": results}
    print(json.dumps(report, indent=2))
    if args.out is not None:
        stored: dict[str, Any] = json.loads(args.out.read_text()) if args.out.exists() else {}
        label = f"{args.label}-subscriber" if args.subscriber else args.label
        stored[f"{label}/{report['broker']}"] = report
        args.out.write_text(json.dumps(stored, indent=2) + "\n")


if __name__ == "__main__":
    main()
