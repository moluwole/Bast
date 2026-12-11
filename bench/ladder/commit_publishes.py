"""Broker publishes per commit: one context saves K rows of a subscribed model (`Tick`, `created`), in process, on
SQLite, and this counts the broker publishes its commit makes, the time they take, and the rows committed per
second (the whole context, saves and commit and publishes), with the process CPU time it took (steadier than
wall time on a busy machine). No subscriber is connected: this measures the sending
side, which every write of a subscribed model pays.

    uv run python -m bench.ladder.commit_publishes [--rows 1 100 500 1000 5000] [--repeat 3]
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
from pathlib import Path
from typing import Any


async def _measure(rows: list[int], repeat: int, single: int) -> list[dict[str, Any]]:
    from bast._context import context, system
    from bast.hooks import get_hooks
    from bast import subscriptions
    from bast.testing import TestClient
    from bast.testing.database import create_tables
    from bench.ladder.subscriptions_app import BOARD_ID, Board, Tick, create_app

    app = create_app()
    await create_tables(app.database.engine)
    results: list[dict[str, Any]] = []
    async with TestClient(app):
        async with context(actor=system("bench"), org=None, label="bench"):
            await Board(id=BOARD_ID, name="main").save()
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
                started, cpu = time.perf_counter(), time.process_time()
                async with context(actor=system("bench"), org=None, label="bench"):
                    for n in range(count):
                        await Tick(n=n, board_id=BOARD_ID).save()
                elapsed, cpu = time.perf_counter() - started, time.process_time() - cpu
                runs.append({
                    "publishes": counted["publishes"], "publish_s": counted["seconds"], "total_s": elapsed, "cpu_s": cpu,
                })
            total = statistics.median(run["total_s"] for run in runs)
            results.append({
                "rows": count,
                # Rows past the cap are not published (a Bast before the cap had none: every row published).
                "capped": count > getattr(subscriptions, "CHANGES_PER_COMMIT", count),
                "publishes_per_commit": int(statistics.median(run["publishes"] for run in runs)),
                "publish_ms": round(statistics.median(run["publish_s"] for run in runs) * 1000, 2),
                "commit_ms": round(total * 1000, 2),
                "cpu_ms": round(statistics.median(run["cpu_s"] for run in runs) * 1000, 2),
                "rows_per_s": round(count / total, 1),
            })
        if single:
            cpu = time.process_time()
            for n in range(single):
                async with context(actor=system("bench"), org=None, label="bench"):
                    await Tick(n=n, board_id=BOARD_ID).save()
            results.append({"single": single, "cpu_us_per_commit": round((time.process_time() - cpu) / single * 1e6, 1)})
    await app.database.engine.dispose()
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, nargs="+", default=[1, 100, 500, 1000, 5000])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--single", type=int, default=400, help="one-save commits for the `single` line (0: none)")
    parser.add_argument("--redis", default=None, help="a Redis URL: use the redis broker (default: memory)")
    parser.add_argument("--out", type=Path, default=None, help="add the result to this JSON file, under --label")
    parser.add_argument("--label", default="run")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        os.environ.setdefault("APP_KEY", "bench-" + "k" * 40)
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{folder}/bench.db"
        os.environ["REALTIME_BROKER"] = "redis" if args.redis else "memory"
        if args.redis:
            os.environ["REDIS_URL"] = args.redis
        results = asyncio.run(_measure(args.rows, args.repeat, args.single))
    report = {"broker": os.environ["REALTIME_BROKER"], "results": results}
    print(json.dumps(report, indent=2))
    if args.out is not None:
        stored: dict[str, Any] = json.loads(args.out.read_text()) if args.out.exists() else {}
        stored[f"{args.label}/{report['broker']}"] = report
        args.out.write_text(json.dumps(stored, indent=2) + "\n")


if __name__ == "__main__":
    main()
