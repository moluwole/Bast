"""Turn the JSON of `bench.ladder.run` into the results table of bench/RESULTS.md, and gate on a baseline.

    python -m bench.ladder.report write bench/ladder/results.json [--results bench/RESULTS.md]
    python -m bench.ladder.report check bench/ladder/results.json bench/ladder/baseline.json

`write` replaces what is between `<!-- ladder:start -->` and `<!-- ladder:end -->` (and nothing else);
`--marker NAME` uses `<!-- NAME:start -->` / `<!-- NAME:end -->` instead.
`check` gates on Bast relative to FastAPI measured in the same run, not on absolute numbers: hosted CI
runners land on different CPU models, which move both apps' absolute requests/s by up to 2.3x, while
the ratio between them holds (see "The CI gate" in bench/RESULTS.md). It exits 1 when, at a rung and
endpoint, Bast's median requests/s divided by FastAPI's is more than 12% below the same ratio in the
baseline. A rise of the p99 ratio beyond 15% is printed as a NOTE and never fails: on the runners it
moves by up to 60% between runs. A regression that slows both apps alike (the shared harness, Postgres,
a common dependency) does not trip the gate. A baseline whose `meta` has `"provisional": true` turns
slower ratios into WARNING lines and exit 0; a broken run (a rung and endpoint missing from either
side, nothing compared, a rising share of non-2xx responses from either app) still fails.

Rung 6's job throughput sits under a top-level `jobs` key (absent when rung 6 did not run), one entry per
worker concurrency; the gate treats each as a key of its own and holds Bast's median jobs/s divided by
Celery's to the same 12% tolerance. When every job run carries `cpu_ms_per_job` (the worker's CPU per job), the
job table adds the median of it for each app; older JSON renders without those columns.

The cache rung (`bench.ladder.run --cache`, its own JSON with `"kind": "cache"` in its meta) is Bast against Bast, `Meta.cached`
off and on, and is outside the gate: `write` renders it between `<!-- cache:start -->` and `<!-- cache:end -->` and
`check` refuses it.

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
RATIO_DROP: Final = 0.12
P99_RATIO_RISE: Final = 0.15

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


def _cpu_model(machine: str) -> str:
    """The CPU model and count of a `meta["machine"]` string ("<model>, <n> CPUs and ..., ...")."""
    model, _, rest = machine.partition(", ")
    cpus = rest.split(" and ", 1)[0]
    return f"{model} ({cpus})" if cpus.endswith("CPUs") else model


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
        f"Run on {meta['date']}{f' on {_cpu_model(meta['machine'])}' if meta.get('machine') else ''} at commit `{meta['commit']}` with `python -m bench.ladder.run --runs {meta['runs']} "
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


CACHE_MARKER: Final = "cache"
CACHE_BASE: Final = "off"
"""The app the cache rung's ratios are taken against: the same shop without `Meta.cached`."""


def is_cache(data: Json) -> bool:
    """Whether `data` is the JSON of the cache rung (`bench.ladder.run --cache`) and not of the ladder."""
    return data.get("meta", {}).get("kind") == "cache"


def render_cache(data: Json) -> str:
    """The markdown of the cache rung between its markers: per endpoint, each variant's median req/s and p99 and the ratio to the uncached one."""
    meta: Json = data["meta"]
    lines = [
        f"Run on {meta['date']}{f' on {_cpu_model(meta['machine'])}' if meta.get('machine') else ''} at commit `{meta['commit']}` with "
        f"`python -m bench.ladder.run --cache --runs {meta['runs']} --duration {meta['duration']} "
        f"--connections {meta['connections']}`: the median of {meta['runs']} measured runs of {meta['duration']} s per "
        f"endpoint and app (after a 5 s warm-up), each app under Granian with 1 worker. Ratios are the cached app divided "
        f"by the uncached one (`{CACHE_BASE}`): above 1 is better for req/s, below 1 for p99.",
        "",
        "| endpoint | app | req/s | p99 (ms) | req/s ratio | p99 ratio | non-2xx |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for entries in data["results"]["cache"].items():
        endpoint, apps = entries
        base = _summary(apps[CACHE_BASE])
        for name, app in apps.items():
            now = _summary(app)
            ratios = ("1.00", "1.00") if name == CACHE_BASE else (f"{now['rps'] / base['rps']:.2f}", f"{now['p99'] / base['p99']:.2f}")
            lines.append(
                f"| {endpoint} | {name} | {now['rps']:,.0f} | {now['p99']:.1f} | {ratios[0]} | {ratios[1]} | {_non_2xx(app):.1%} |"
            )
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


def _ratios(apps: Json) -> dict[str, float]:
    """Bast's median requests/s and p99 divided by FastAPI's, for one rung and endpoint."""
    bast, rival = _summary(apps["bast"]), _summary(apps["fastapi"])
    return {key: bast[key] / rival[key] for key in ("rps", "p99")}


def _jobs_ratio(apps: Json) -> float | None:
    """Bast's median jobs/s divided by Celery's (None when either is 0)."""
    bast, rival = _jobs_rate(apps["bast"]), _jobs_rate(apps["fastapi"])
    return bast / rival if bast and rival else None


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
    """What is wrong against the baseline (Bast relative to FastAPI), one message each: the broken-run problems of
    `compare`, then the slower numbers."""
    broken, slower = compare(current, baseline)
    return broken + slower


def compare(current: Json, baseline: Json) -> tuple[list[str], list[str]]:
    """(broken, slower) against the baseline (Bast relative to FastAPI), one message each.

    Broken: a partial file (a failed run; nothing else is compared), a rung and endpoint in one file and not the other, no comparison at all, and a share of
    non-2xx responses more than one percentage point above the baseline's (an app that starts
    answering fast errors looks faster). Slower: the requests/s or jobs/s ratio beyond the tolerance."""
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
        now_ratio, then_ratio = _jobs_ratio(current["jobs"][label]), _jobs_ratio(baseline["jobs"][label])
        if now_ratio is None or then_ratio is None:
            broken.append(f"jobs {label}: a median of 0 jobs/s, so there is no ratio to compare")
        elif now_ratio < then_ratio * (1 - RATIO_DROP):
            now_bast = _jobs_rate(current["jobs"][label]["bast"])
            slower.append(
                f"jobs {label}: Bast/Celery jobs/s ratio {now_ratio:.3f} against a baseline of {then_ratio:.3f} "
                f"({now_ratio / then_ratio - 1:+.1%}, the limit is -{RATIO_DROP:.0%}; Bast {now_bast:,.0f} jobs/s)"
            )
    for rung, endpoint in sorted(shared, key=_order):
        apps, before = current["results"][rung][endpoint], baseline["results"][rung][endpoint]
        now, then = _ratios(apps), _ratios(before)
        if now["rps"] < then["rps"] * (1 - RATIO_DROP):
            slower.append(
                f"rung {rung} {endpoint}: Bast/FastAPI requests/s ratio {now['rps']:.3f} against a baseline of "
                f"{then['rps']:.3f} ({now['rps'] / then['rps'] - 1:+.1%}, the limit is -{RATIO_DROP:.0%}; "
                f"Bast {_summary(apps['bast'])['rps']:,.0f} requests/s)"
            )
        for name in ("bast", "fastapi"):  # either app answering fast errors skews the ratio
            bad_now, bad_then = _non_2xx(apps[name]), _non_2xx(before[name])
            if bad_now > bad_then + NON_2XX_RISE:
                broken.append(
                    f"rung {rung} {endpoint}: {bad_now:.1%} of {name}'s responses were not 2xx against {bad_then:.1%} "
                    f"in the baseline (the limit is +{NON_2XX_RISE:.0%} points)"
                )
    return broken, slower


def p99_notes(current: Json, baseline: Json) -> list[str]:
    """The rungs and endpoints whose Bast/FastAPI p99 ratio rose beyond the tolerance: printed, never gated."""
    if current.get("meta", {}).get("partial") or baseline.get("meta", {}).get("partial"):
        return []
    notes: list[str] = []
    for rung, endpoint in sorted(_keys(current) & _keys(baseline), key=_order):
        now = _ratios(current["results"][rung][endpoint])["p99"]
        then = _ratios(baseline["results"][rung][endpoint])["p99"]
        if now > then * (1 + P99_RATIO_RISE):
            notes.append(
                f"rung {rung} {endpoint}: p99 Bast/FastAPI ratio {now:.2f} against a baseline of {then:.2f} "
                f"({now / then - 1:+.1%}; above +{P99_RATIO_RISE:.0%}, but p99 does not gate)"
            )
    return notes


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
    check = commands.add_parser("check", help="fail when Bast fell behind FastAPI by more than the baseline did")
    check.add_argument("results_json", type=Path)
    check.add_argument("baseline_json", type=Path)
    args = parser.parse_args(argv)
    current: Json = json.loads(args.results_json.read_text())
    if args.command == "write":
        if is_cache(current):  # its own block, unless --marker names one
            marker = CACHE_MARKER if args.marker == MARKER else args.marker
            update(args.results, render_cache(current), marker)
        else:
            update(args.results, render(current), args.marker)
        print(f"wrote {args.results}")
        return 0
    baseline: Json = json.loads(args.baseline_json.read_text())
    if is_cache(current) or is_cache(baseline):
        print("REGRESSION the cache rung is not part of the gate: check takes the ladder's results")
        return 1
    broken, slower = compare(current, baseline)
    provisional = is_provisional(baseline)
    for message in broken:
        print(f"REGRESSION {message}")
    for message in slower:
        print(f"{'WARNING' if provisional else 'REGRESSION'} {message}")
    for message in p99_notes(current, baseline):
        print(f"NOTE {message}")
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
