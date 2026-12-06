"""Turn the JSON of `bench.ladder.run` into the results table of bench/RESULTS.md, and gate on a baseline.

    python -m bench.ladder.report write bench/ladder/results.json [--results bench/RESULTS.md]
    python -m bench.ladder.report check bench/ladder/results.json bench/ladder/baseline.json

`write` replaces what is between `<!-- ladder:start -->` and `<!-- ladder:end -->` (and nothing else);
`--marker NAME` uses `<!-- NAME:start -->` / `<!-- NAME:end -->` instead.
`check` exits 1 when a rung's Bast median requests/s is more than 10% below the baseline's, or its
median p99 more than 15% above it. It never compares Bast with FastAPI: that is the release gate,
read from the table. A baseline whose `meta` has `"provisional": true` (one not yet taken on the CI
runner) turns those slower numbers into WARNING lines and exit 0; a broken run (a rung and endpoint
missing from either side, nothing compared, a rising share of non-2xx responses) still fails.

Rung 6's job throughput sits under a top-level `jobs` key (absent when rung 6 did not run), one entry per
worker concurrency; the gate treats each as a key of its own and holds Bast's median jobs/s to the same
10% tolerance as requests/s. When every job run carries `cpu_ms_per_job` (the worker's CPU per job), the
job table adds the median of it for each app; older JSON renders without those columns.

A run that failed writes `"partial": true` in its meta; `check` treats a partial run or baseline as broken.

The medians are always recomputed from every run's raw numbers in the JSON.
"""

import argparse
import json
import statistics
import sys
from pathlib import Path
from typing import Any, Final

from bench.ladder import common

MARKER: Final = "ladder"
RPS_DROP: Final = 0.10
P99_RISE: Final = 0.15

Json = dict[str, Any]


def summarise(runs: list[Json]) -> dict[str, float]:
    """Median requests/s, p50 and p99 (ms) of a list of runs."""
    return {key: statistics.median(float(r[key]) for r in runs) for key in ("rps", "p50", "p99")}


def _summary(app: Json) -> dict[str, float]:
    return summarise(app["runs"])


def _non_2xx(app: Json) -> float:
    total = bad = 0
    for r in app["runs"]:
        for code, count in r["status"].items():
            total += count
            bad += count if not code.startswith("2") else 0
    return bad / total if total else 0.0


def _jobs_rate(app: Json) -> float:
    """Median jobs/s of a list of runs."""
    return statistics.median(float(r["jobs_per_s"]) for r in app["runs"])


def _cpu(app: Json) -> float:
    """Median worker CPU (ms) per job of a list of runs."""
    return statistics.median(float(r["cpu_ms_per_job"]) for r in app["runs"])


def _has_cpu(jobs: Json) -> bool:
    """Whether every job run of every app carries `cpu_ms_per_job`."""
    runs = [r for apps in jobs.values() for app in apps.values() for r in app["runs"]]
    return bool(runs) and all("cpu_ms_per_job" in r for r in runs)


def _workers(label: str) -> int:
    """The worker count of a "concurrency N" key."""
    return int(label.rsplit(" ", 1)[1])


def _jobs_lines(jobs: Json, commands: Json | None = None) -> list[str]:
    """The job-throughput table and the line naming the worker commands."""
    cpu = _has_cpu(jobs)
    lines = [
        "| workers | Bast jobs/s | FastAPI + Celery jobs/s | ratio | Bast ahead |"
        + (" Bast CPU ms/job | Celery CPU ms/job |" if cpu else ""),
        "|---:|---:|---:|---:|:---:|" + ("---:|---:|" if cpu else ""),
    ]
    for label, apps in sorted(jobs.items(), key=lambda item: _workers(item[0])):
        bast, rival = _jobs_rate(apps["bast"]), _jobs_rate(apps["fastapi"])
        ratio = f"{bast / rival:.2f}" if rival else "n/a"
        cells = [str(_workers(label)), f"{bast:,.0f}", f"{rival:,.0f}", ratio, "yes" if rival and bast > rival else "no"]
        if cpu:
            cells += [f"{_cpu(apps['bast']):.2f}", f"{_cpu(apps['fastapi']):.2f}"]
        lines.append("| " + " | ".join(cells) + " |")
    if commands:  # the exact commands the run used (meta["worker_commands"])
        lines += ["", "Workers, one process each:"]
        for label, apps in sorted(commands.items(), key=lambda item: _workers(item[0])):
            lines.append(f"- {_workers(label)}: Bast `{apps['bast']}`; Celery `{apps['fastapi']}`")
        return lines
    lines += [
        "",
        "Workers: `panther worker --concurrency N` for Bast; `celery -A bench.ladder.celery_app:celery worker` "
        "for Celery, with `--pool solo` for 1 and `--pool threads --concurrency 4` for 4.",
    ]
    return lines


def _features(rung: int) -> str:
    return "+".join(common.FEATURES[rung]) or "kernel"


def _rows(entries: Json, rung: int, other: str) -> list[tuple[str, bool, str]]:
    """(markdown row, Bast ahead on both, endpoint) for each endpoint of `entries` against `other`."""
    rows: list[tuple[str, bool, str]] = []
    for endpoint, apps in entries.items():
        bast, rival = _summary(apps["bast"]), _summary(apps[other])
        rps_ratio, p99_ratio = bast["rps"] / rival["rps"], bast["p99"] / rival["p99"]
        ahead_rps, ahead_p99 = bast["rps"] > rival["rps"], bast["p99"] < rival["p99"]
        cells = [
            f"{rung} ({_features(rung)})",
            endpoint,
            f"{bast['rps']:,.0f}",
            f"{rival['rps']:,.0f}",
            f"{rps_ratio:.2f}",
            f"{bast['p99']:.1f}",
            f"{rival['p99']:.1f}",
            f"{p99_ratio:.2f}",
            "yes" if ahead_rps else "no",
            "yes" if ahead_p99 else "no",
        ]
        rows.append(("| " + " | ".join(cells) + " |", ahead_rps and ahead_p99, endpoint))
    return rows


def _header(rival: str) -> list[str]:
    return [
        f"| rung | endpoint | Bast req/s | {rival} req/s | req/s ratio | Bast p99 (ms) | {rival} p99 (ms) "
        "| p99 ratio | Bast ahead (req/s) | Bast ahead (p99) |",
        "|---|---|---:|---:|---:|---:|---:|---:|:---:|:---:|",
    ]


def _rungs_flag(rungs: list[int]) -> str:
    ordered = sorted(rungs)
    contiguous = ordered == list(range(ordered[0], ordered[-1] + 1))
    return f"{ordered[0]}-{ordered[-1]}" if contiguous and len(ordered) > 1 else ",".join(map(str, ordered))


def _command_flags(meta: Json) -> str:
    """The `bench.ladder.run` flags beyond --runs/--duration/--connections that `meta` records and that the run was not left at the default for (all rungs; --jobs and --stretch when recorded)."""
    flags = ""
    rungs = meta.get("rungs")
    if rungs and sorted(rungs) != list(common.RUNGS):
        flags += f" --rungs {_rungs_flag(rungs)}"
    jobs = meta.get("jobs")
    if jobs is not None:
        flags += f" --jobs {jobs}"
    if meta.get("stretch"):
        flags += " --stretch"
    return flags


def render(data: Json) -> str:
    """The markdown between the markers."""
    meta: Json = data["meta"]
    rows: list[tuple[str, bool, str]] = []
    noisy: list[str] = []
    for rung, entries in sorted(data["results"].items(), key=lambda item: int(item[0])):
        rows += _rows(entries, int(rung), "fastapi")
        for endpoint, apps in entries.items():
            for name, app in apps.items():
                if _non_2xx(app) > 0.01:
                    noisy.append(f"{name} at rung {rung} {endpoint} ({_non_2xx(app):.1%})")
    lines = [
        f"Run on {meta['date']} at commit `{meta['commit']}` with `python -m bench.ladder.run --runs {meta['runs']} "
        f"--duration {meta['duration']} --connections {meta['connections']}"
        f"{_command_flags(meta)}`: the median of {meta['runs']} measured "
        f"runs of {meta['duration']} s per endpoint and app (after a 5 s warm-up), each app under Granian with 1 "
        "worker. Ratios are Bast divided by FastAPI: above 1 is better for req/s, below 1 for p99.",
        "",
        *_header("FastAPI"),
        *(row for row, _, _ in rows),
    ]
    ahead_both = sum(1 for _, both, _ in rows if both)
    lines += ["", f"Bast is ahead on both req/s and p99 in {ahead_both} of {len(rows)} rows."]
    if noisy:
        lines += ["", "More than 1% of responses were not 2xx for: " + "; ".join(noisy) + "."]
    stretch: Json | None = data.get("stretch")
    if stretch:
        lines += [
            "",
            "Stretch: the hand-tuned `bench/fastapi_shop.py` (SQLAlchemy Core, no Pydantic) at rung 5, not the "
            "typical-team target.",
            "",
            *_header("stretch"),
            *(row for row, _, _ in _rows(stretch, 5, "stretch")),
        ]
    jobs: Json | None = data.get("jobs")
    if jobs:
        lines += ["", "Rung 6: jobs/s is the median of the runs; ratios are Bast divided by Celery.", "", *_jobs_lines(jobs, meta.get("worker_commands"))]
    pool = f"{meta['approve_pool']:,}".replace(",", " ")
    lines += ["", f"Approve pool: {pool} pending orders, reset between runs."]
    versions = "; ".join(f"{name} {version}" for name, version in meta["versions"].items())
    lines += ["", f"- Machine: {meta['machine']}", f"- Versions: {versions}"]
    return "\n".join(lines)


def update(path: Path, block: str, marker: str = MARKER) -> None:
    """Put `block` between the `marker` markers of `path` (appending them when there are none)."""
    start, end = f"<!-- {marker}:start -->", f"<!-- {marker}:end -->"
    text = path.read_text() if path.exists() else ""
    head, found, rest = text.partition(start)
    if found:
        _, _, tail = rest.partition(end)
    else:
        head, tail = text.rstrip("\n") + ("\n\n" if text else ""), "\n"
    path.write_text(f"{head}{start}\n{block}\n{end}{tail}")


NON_2XX_RISE: Final = 0.01


def _keys(data: Json) -> set[tuple[str, str]]:
    return {(rung, endpoint) for rung, entries in data["results"].items() for endpoint in entries}


def _job_keys(data: Json) -> set[tuple[str, str]]:
    return {("jobs", label) for label in data.get("jobs", {})}


def _label(key: tuple[str, str]) -> str:
    return f"jobs {key[1]}" if key[0] == "jobs" else f"rung {key[0]} {key[1]}"


def _order(key: tuple[str, str]) -> tuple[int, int, str]:
    """Rungs by number, then the job keys by worker count."""
    return (1, _workers(key[1]), "") if key[0] == "jobs" else (0, int(key[0]), key[1])


def regressions(current: Json, baseline: Json) -> list[str]:
    """What is wrong against the baseline (Bast only), one message each: the broken-run problems of
    `compare`, then the slower numbers."""
    broken, slower = compare(current, baseline)
    return broken + slower


def compare(current: Json, baseline: Json) -> tuple[list[str], list[str]]:
    """(broken, slower) against the baseline (Bast only), one message each.

    Broken: a partial file (a failed run; nothing else is compared), a rung and endpoint in one file and not the other, no comparison at all, and a share of
    non-2xx responses more than one percentage point above the baseline's (an app that starts
    answering fast errors looks faster). Slower: requests/s or p99 beyond the tolerance."""
    broken: list[str] = []
    slower: list[str] = []
    partial = [name for name, data in (("this run", current), ("the baseline", baseline)) if data.get("meta", {}).get("partial")]
    if partial:  # a failed run's leftovers: some runs may be empty, nothing in it is a measurement to gate on
        return [f"{name} is partial (the run failed before finishing)" for name in partial], []
    now_keys, then_keys = _keys(current), _keys(baseline)
    now_jobs, then_jobs = _job_keys(current), _job_keys(baseline)
    for key in sorted((then_keys | then_jobs) - (now_keys | now_jobs), key=_order):
        broken.append(f"{_label(key)}: in the baseline but missing from this run")
    for key in sorted((now_keys | now_jobs) - (then_keys | then_jobs), key=_order):
        broken.append(f"{_label(key)}: in this run but missing from the baseline")
    shared = now_keys & then_keys
    if not shared:
        broken.append("nothing to compare: this run and the baseline have no rung and endpoint in common")
    for _, label in sorted(now_jobs & then_jobs, key=_order):
        now_rate = _jobs_rate(current["jobs"][label]["bast"])
        then_rate = _jobs_rate(baseline["jobs"][label]["bast"])
        if now_rate < then_rate * (1 - RPS_DROP):
            slower.append(
                f"jobs {label}: {now_rate:,.0f} jobs/s against a baseline of {then_rate:,.0f} "
                f"({now_rate / then_rate - 1:+.1%}, the limit is -{RPS_DROP:.0%})"
            )
    for rung, endpoint in sorted(shared, key=_order):
        apps, before = current["results"][rung][endpoint], baseline["results"][rung][endpoint]
        now, then = _summary(apps["bast"]), _summary(before["bast"])
        if now["rps"] < then["rps"] * (1 - RPS_DROP):
            slower.append(
                f"rung {rung} {endpoint}: {now['rps']:,.0f} requests/s against a baseline of {then['rps']:,.0f} "
                f"({now['rps'] / then['rps'] - 1:+.1%}, the limit is -{RPS_DROP:.0%})"
            )
        if now["p99"] > then["p99"] * (1 + P99_RISE):
            slower.append(
                f"rung {rung} {endpoint}: p99 {now['p99']:.1f} ms against a baseline of {then['p99']:.1f} ms "
                f"({now['p99'] / then['p99'] - 1:+.1%}, the limit is +{P99_RISE:.0%})"
            )
        bad_now, bad_then = _non_2xx(apps["bast"]), _non_2xx(before["bast"])
        if bad_now > bad_then + NON_2XX_RISE:
            broken.append(
                f"rung {rung} {endpoint}: {bad_now:.1%} of responses were not 2xx against {bad_then:.1%} in the "
                f"baseline (the limit is +{NON_2XX_RISE:.0%} points)"
            )
    return broken, slower


def is_provisional(baseline: Json) -> bool:
    """Whether the baseline is marked provisional (`"provisional": true` in its `meta`)."""
    return baseline.get("meta", {}).get("provisional") is True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bench.ladder.report", description=__doc__.split("\n\n")[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    write = commands.add_parser("write", help="write the results table into RESULTS.md")
    write.add_argument("results_json", type=Path)
    write.add_argument("--results", type=Path, default=Path("bench/RESULTS.md"))
    write.add_argument("--marker", default=MARKER, help="the <!-- NAME:start --> block to replace (default: ladder)")
    check = commands.add_parser("check", help="fail when Bast regressed against a baseline")
    check.add_argument("results_json", type=Path)
    check.add_argument("baseline_json", type=Path)
    args = parser.parse_args(argv)
    current: Json = json.loads(args.results_json.read_text())
    if args.command == "write":
        update(args.results, render(current), args.marker)
        print(f"wrote {args.results}")
        return 0
    baseline: Json = json.loads(args.baseline_json.read_text())
    broken, slower = compare(current, baseline)
    provisional = is_provisional(baseline)
    for message in broken:
        print(f"REGRESSION {message}")
    for message in slower:
        print(f"{'WARNING' if provisional else 'REGRESSION'} {message}")
    failed = broken + ([] if provisional else slower)
    if provisional and slower:
        print(
            f"{len(slower)} warning(s): the baseline is provisional, so slower numbers do not fail the gate "
            "(re-baseline from this workflow's bench-results artifact and drop the flag)"
        )
    print("no regression against the baseline" if not failed else f"{len(failed)} regression(s)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
