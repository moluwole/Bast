"""Turn the JSON of `bench.ladder.run` into the results table of bench/RESULTS.md, and gate on a baseline.

    python -m bench.ladder.report write bench/ladder/results.json [--results bench/RESULTS.md]
    python -m bench.ladder.report check bench/ladder/results.json bench/ladder/baseline.json [--shard] [--retry again.json]
    python -m bench.ladder.report merge bench-results.json shard-1.json shard-2.json ...

`write` replaces what is between `<!-- ladder:start -->` and `<!-- ladder:end -->` (and nothing else);
`--marker NAME` uses `<!-- NAME:start -->` / `<!-- NAME:end -->` instead.
`check` gates on Bast relative to FastAPI measured in the same run, not on absolute numbers: hosted CI
runners land on different CPU models, which move both apps' absolute requests/s by up to 2.3x, while
the ratio between them holds (see "The CI gate" in bench/RESULTS.md). It fails when, at a rung and
endpoint, Bast's median requests/s divided by FastAPI's is more than 12% below the same ratio in the
baseline: exit 3 when such slower rows are all that is wrong (one more measurement on a fresh runner
may clear them), exit 1 when anything is broken. A rise of the p99 ratio beyond 15% is printed as a NOTE and never fails: on the runners it
moves by up to 60% between runs. A regression that slows both apps alike (the shared harness, Postgres,
a common dependency) does not trip the gate. A baseline whose `meta` has `"provisional": true` turns
slower ratios into WARNING lines and exit 0; a broken run (a rung and endpoint missing from either
side, nothing compared, a rising share of non-2xx responses from either app) still fails.

A rung added to the ladder since the baseline was taken cannot be in it before it merges: listed in `UNBASELINED`,
it is printed as a NOTE (`new_rungs`) and not ratio-gated until the next re-baseline (which empties the list), though
more than 1% non-2xx responses from either app still breaks the run. Any other rung or endpoint missing from the
baseline (one a re-baseline left out, a renamed endpoint) is a broken run.

The bench installs the versions of uv.lock. When a run's versions differ from the baseline's, a NOTE names each
(`version_notes`), so a drop that came with a lock update can be told from one of Bast's own; it never fails a run.

Rung 7 (a signed-in HTML page) is an ordinary rung and endpoint; the table adds a line saying what it measures.

Rung 6's job throughput sits under a top-level `jobs` key (absent when rung 6 did not run), one entry per
worker concurrency; the gate treats each as a key of its own and holds Bast's median jobs/s divided by
Celery's to the same 12% tolerance. When every job run carries `cpu_ms_per_job` (the worker's CPU per job), the
job table adds the median of it for each app; older JSON renders without those columns.

The cache rung (`bench.ladder.run --cache`, its own JSON with `"kind": "cache"` in its meta) is Bast against Bast, `Meta.cached`
off and on, and is outside the gate: `write` renders it between `<!-- cache:start -->` and `<!-- cache:end -->` and
`check` refuses it.

A run that failed writes `"partial": true` in its meta; `check` treats a partial run or baseline as broken.

A too-slow row whose runs spread widely (max - min over the median beyond NOISE_SPREAD, 30%, for either app) is
printed as NOISY, not REGRESSION: a label for the reader, it fails the same way. `check --retry AGAIN` takes the
second attempts of the shards that failed, each measured once more on a fresh runner and joined by `merge`: a row
fails only when it is too slow in both attempts (or its shard was not measured again), a row too slow only in the
second does not fail, and anything broken in either attempt fails (`second_attempt`); it exits 0 or 1. The
hosted runners' readings have heavy tails, which one draw cannot tell from a regression (see "Noisy runners" in
bench/RESULTS.md). `check --shard` checks one shard of a run: the baseline's keys it lacks are another shard's.

A slow runner cannot fail rung 1 on its own (`slow_runner`, SLOW_RUNNER_ROWS: the one row whose ratio follows the
runner's speed). No pull request changes FastAPI or Celery, so their rate measures the runner: an attempt ran on a slow
runner when its rival's median is below SLOW_RUNNER (0.75) of the row's reference rate in the baseline's
`meta.reference_rates` (keyed like the messages: "rung 1 POST /api/quote", "jobs concurrency 4"), and its ratio is at
most SLOW_RUNNER_DROP (15%) below the baseline's. Such a row, too slow in both attempts, both on slow runners, is printed
as SLOW-RUNNER and does not fail. Nothing is excused without a reference rate, or when half or more of the first
attempt's rows ran that slow (`stale_reference`: the rates, not the runners, moved); a NOTE says which. Each too-slow
message names the rival's rate, its share of the reference and the runner's CPU model.

`triage BASELINE FOLDER... --matrix OUT` reads one folder per shard (its `shard.json`, the leg's name, id and
bench.ladder.run arguments, and its `bench-results.json`) and writes bench.yml's `retry` matrix, `{"include": [...]}`
on one line: the legs whose shards need a second attempt by the rule `check --shard` exits 3 on
(`needs_second_attempt`). A shard with no complete results, or a broken one, is never measured again. It exits 1
when a `shard.json` is not a leg (a missing field, an id that is not lowercase letters, digits and dashes).

`merge` joins the JSON of shards of one ladder run (bench.yml runs rung groups, and rung 6 per worker
concurrency, on separate runners at the same time) into one file that `write` and `check` read like a whole run.
Every ratio stays within one shard, so within one runner: a rung and endpoint, a job concurrency or the stretch
app comes from exactly one shard. It refuses (exit 2, nothing written) a shard with no meta, a key two shards
measured, and complete shards whose settings differ (commit, runs, duration, connections, warm-up, approve pool,
jobs); a partial shard may lack those settings, but not name another commit. The merged meta has
the union of the shards' rungs, job concurrencies and worker commands, each shard's rungs, concurrencies, machine
and versions under `shards`, and `machine` naming every distinct runner. If any shard is partial the merged run
is partial too (its error names each failed shard): it goes to the partial path of the output (as a failed
run's does), a stale output from an earlier merge is removed, and `merge` exits 1. A shard
that left no file at all is not merge's to know about: its keys are missing, and `check` fails on that.

The medians are always recomputed from every run's raw numbers in the JSON.
"""

import argparse
import copy
import json
import re
import statistics
import sys
from pathlib import Path
from typing import Any, Final, cast

from bench.ladder import common

MARKER: Final = "ladder"
RATIO_DROP: Final = 0.12
P99_RATIO_RISE: Final = 0.15
PAGE_RUNG: Final = 7
PAGE_NOTE: Final = (
    "Rung 7: `GET /orders` is a server-rendered HTML page signed in by a session cookie (Bast's `views`: a `@page` "
    "running the list action, then a Jinja2 template); the FastAPI twin loads the session in a dependency and renders "
    "the same template with `Jinja2Templates`."
)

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


def _runners(meta: Json) -> str:
    """The " on <CPU model>" of the run's machine, or " on N runners (<model>; ...)" when its shards ran on different
    CPU models; "" when the meta names no machine."""
    machines = [shard["machine"] for shard in meta.get("shards", []) if shard.get("machine")] or (
        [meta["machine"]] if meta.get("machine") else []
    )
    models = list(dict.fromkeys(_cpu_model(machine) for machine in machines))
    if not models:
        return ""
    return f" on {models[0]}" if len(models) == 1 else f" on {len(models)} runners ({'; '.join(models)})"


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
        f"Run on {meta['date']}{_runners(meta)} at commit `{meta['commit']}` with `python -m bench.ladder.run --runs {meta['runs']} "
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
    if str(PAGE_RUNG) in data["results"]:
        lines += ["", PAGE_NOTE]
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


NOISE_SPREAD: Final = 0.30
"""A slower row is NOISY when either app's runs spread (max - min over the median) beyond this: on the hosted runners
a healthy row spreads by 19% at most, while the rows that failed on a noisy runner spread by 37-56%."""


def spread(values: list[float]) -> float:
    """(max - min) / median of `values`: how far one app's runs of one row disagree."""
    middle = statistics.median(values)
    return (max(values) - min(values)) / middle if middle else 0.0


def _noise(apps: Json, key: str, rival: str) -> str | None:
    """The noise note of a row (its apps' spreads) when either app's runs spread beyond NOISE_SPREAD, else None."""
    spreads = {name: spread([float(r[key]) for r in apps[name]["runs"]]) for name in ("bast", "fastapi")}
    if max(spreads.values()) <= NOISE_SPREAD:
        return None
    return (f"noisy: Bast's runs spread {spreads['bast']:.0%}, {rival}'s {spreads['fastapi']:.0%} "
            f"(above {NOISE_SPREAD:.0%}), so the runner, not Bast, may be what moved")


def compare(current: Json, baseline: Json, shard: bool = False) -> tuple[list[str], list[str]]:
    """(broken, slower) against the baseline (Bast relative to FastAPI), one message each; a slower message
    of a noisy row (`_noise`) ends with its noise note. `shard`: `current` is one shard of a run, so the
    baseline's keys it does not have are another shard's, not missing.

    Broken: a partial file (a failed run; nothing else is compared), a rung and endpoint in one file and not the other, no comparison at all, and a share of
    non-2xx responses more than one percentage point above the baseline's (an app that starts
    answering fast errors looks faster). Slower: the requests/s or jobs/s ratio beyond the tolerance."""
    broken, rows = _compare(current, baseline, shard)
    return broken, [_noted(message, noise) for _, message, noise in rows]


def noisy_slower(current: Json, baseline: Json, shard: bool = False) -> list[str]:
    """The slower messages of `compare` whose rows are noisy."""
    _, rows = _compare(current, baseline, shard)
    return [_noted(message, noise) for _, message, noise in rows if noise]


def _noted(message: str, noise: str | None) -> str:
    return f"{message}; {noise}" if noise else message


Row = tuple[tuple[str, str], str, "str | None"]
"""A slower row of `_compare`: its key (rung and endpoint, or "jobs" and the concurrency), message and noise note."""


def _compare(current: Json, baseline: Json, shard: bool) -> tuple[list[str], list[Row]]:
    """`compare`, with each slower row's key, message and noise note apart."""
    broken: list[str] = []
    slower: list[Row] = []
    partial = [name for name, data in (("this run", current), ("the baseline", baseline)) if data.get("meta", {}).get("partial")]
    if partial:  # a failed run's leftovers: some runs may be empty, nothing in it is a measurement to gate on
        return [f"{name} is partial (the run failed before finishing)" for name in partial], []
    now_keys, then_keys = _keys(current), _keys(baseline)
    now_jobs, then_jobs = _job_keys(current), _job_keys(baseline)
    for key in sorted((then_keys | then_jobs) - (now_keys | now_jobs), key=_order):
        if not shard:
            broken.append(f"{_label(key)}: in the baseline but missing from this run")
    fresh = set(_fresh_rungs(current, baseline))
    for key in sorted((now_keys | now_jobs) - (then_keys | then_jobs), key=_order):
        if key[0] in fresh:
            continue  # a new rung: `new_rungs` notes it, nothing to gate on until the next re-baseline
        broken.append(f"{_label(key)}: in this run but missing from the baseline")
    for rung in sorted(fresh, key=int):  # not ratio-gated yet, but a page answering errors is a broken run
        for endpoint, apps in current["results"][rung].items():
            for name, data in apps.items():
                if _non_2xx(data) > NON_2XX_RISE:
                    broken.append(
                        f"rung {rung} {endpoint}: {_non_2xx(data):.1%} of {name}'s responses were not 2xx "
                        f"(a new rung; the limit is {NON_2XX_RISE:.0%})"
                    )
    shared = now_keys & then_keys
    if not shared and not (shard and (now_jobs & then_jobs or fresh)):  # a shard may measure only a new rung
        broken.append("nothing to compare: this run and the baseline have no rung and endpoint in common")
    for _, label in sorted(now_jobs & then_jobs, key=_order):
        now_ratio, then_ratio = _jobs_ratio(current["jobs"][label]), _jobs_ratio(baseline["jobs"][label])
        if now_ratio is None or then_ratio is None:
            broken.append(f"jobs {label}: a median of 0 jobs/s, so there is no ratio to compare")
        elif now_ratio < then_ratio * (1 - RATIO_DROP):
            now_bast = _jobs_rate(current["jobs"][label]["bast"])
            slower.append((
                ("jobs", label),
                f"jobs {label}: Bast/Celery jobs/s ratio {now_ratio:.3f} against a baseline of {then_ratio:.3f} "
                f"({now_ratio / then_ratio - 1:+.1%}, the limit is -{RATIO_DROP:.0%}; Bast {now_bast:,.0f} jobs/s"
                f"{_runner_note(current, baseline, ('jobs', label))})",
                _noise(current["jobs"][label], "jobs_per_s", "Celery"),
            ))
    for rung, endpoint in sorted(shared, key=_order):
        apps, before = current["results"][rung][endpoint], baseline["results"][rung][endpoint]
        now, then = _ratios(apps), _ratios(before)
        if now["rps"] < then["rps"] * (1 - RATIO_DROP):
            slower.append((
                (rung, endpoint),
                f"rung {rung} {endpoint}: Bast/FastAPI requests/s ratio {now['rps']:.3f} against a baseline of "
                f"{then['rps']:.3f} ({now['rps'] / then['rps'] - 1:+.1%}, the limit is -{RATIO_DROP:.0%}; "
                f"Bast {_summary(apps['bast'])['rps']:,.0f} requests/s{_runner_note(current, baseline, (rung, endpoint))})",
                _noise(apps, "rps", "FastAPI"),
            ))
        for name in ("bast", "fastapi"):  # either app answering fast errors skews the ratio
            bad_now, bad_then = _non_2xx(apps[name]), _non_2xx(before[name])
            if bad_now > bad_then + NON_2XX_RISE:
                broken.append(
                    f"rung {rung} {endpoint}: {bad_now:.1%} of {name}'s responses were not 2xx against {bad_then:.1%} "
                    f"in the baseline (the limit is +{NON_2XX_RISE:.0%} points)"
                )
    return broken, slower


def _ratio_of(data: Json, key: tuple[str, str]) -> float | None:
    """The gated ratio of one row of `data`: Bast/Celery jobs/s for a jobs key, else Bast/FastAPI requests/s."""
    if key[0] == "jobs":
        return _jobs_ratio(data["jobs"][key[1]])
    return _ratios(data["results"][key[0]][key[1]])["rps"]


def second_attempt(
    current: Json, retry: Json, baseline: Json
) -> tuple[list[str], list[str], list[str], list[str]]:
    """(broken, slower, cleared, slow_runners) of a run whose failing shards were measured once more on fresh runners.

    `retry` joins those second attempts (`merge` of the shards that were measured again). A row too slow in
    `current` fails only when it is too slow in `retry` as well, or when `retry` did not measure it; otherwise it is
    cleared. A row too slow only in `retry` does not fail: its first measurement was within the limit. Anything
    broken in either attempt (partial, missing keys, a rise of non-2xx responses) fails, a re-measure never clears it.
    A row too slow in both attempts goes to `slow_runners`, which do not fail, instead of `slower` when both attempts
    ran on a slow runner for it (`slow_runner`): neither reading is evidence on its own, and nothing else measured it.
    """
    broken, rows = _compare(current, baseline, shard=False)
    if retry.get("meta", {}).get("partial"):
        return [*broken, "the second attempt is partial (a re-measured shard failed before finishing)"], [], [], []
    measured = _keys(retry) | _job_keys(retry)
    again: dict[tuple[str, str], str] = {}
    if measured:  # nothing was measured again when no shard failed: nothing to compare
        retry_broken, retry_rows = _compare(retry, baseline, shard=True)
        broken += [f"the second attempt: {message}" for message in retry_broken]
        again = {key: message for key, message, _ in retry_rows}
    slower: list[str] = []
    cleared: list[str] = []
    excused: list[str] = []
    stale = stale_reference(current, baseline)
    for key, message, noise in rows:
        if key not in measured:
            slower.append(f"{_noted(message, noise)}; not measured again (its shard has no second attempt)")
            continue
        second = _ratio_of(retry, key)
        if second is None:  # a median of 0 jobs/s: already in `broken` from the second attempt's own compare
            continue
        if key in again and not stale and slow_runner(current, baseline, key) and slow_runner(retry, baseline, key):
            excused.append(
                f"{_noted(message, noise)}; too slow in both attempts, but both attempts ran on slow runners (the second: "
                f"{again[key].split(': ', 1)[1]}), so neither is evidence on its own: re-run the workflow to measure "
                "it again; tests/bench/test_ladder_call_budget.py still holds Bast's Python work per request"
            )
        elif key in again:
            slower.append(f"{_noted(message, noise)}; too slow in both attempts (the second: {again[key].split(': ', 1)[1]})")
        else:
            cleared.append(f"{message}; within the limit in the second attempt, on a fresh runner (ratio {second:.3f})")
    return broken, slower, cleared, excused


SLOW_RUNNER: Final = 0.75
"""An attempt of a row ran on a slow runner when its rival's median (FastAPI's requests/s, or Celery's jobs/s for a
jobs row) is below this share of the row's reference rate (`meta.reference_rates` of the baseline: the rival's median
across CI's runners). No pull request changes the rivals, so their rate measures the runner. On rung 1 a runner that
slow (an EPYC 7763, 0.67 of the reference of December 2026) reads Bast/FastAPI about 2.5% lower than the others; see "The CI gate" in
bench/RESULTS.md."""

SLOW_RUNNER_DROP: Final = 0.15
"""A ratio more than this below the baseline is evidence even on a slow runner: the 12% limit plus about the slow
runners' bias on rung 1 (2.6% at the median, at a runner 0.67 of the reference)."""

SLOW_RUNNER_ROWS: Final[frozenset[str]] = frozenset({"rung 1 POST /api/quote"})
"""The rows a slow runner may excuse: those where slow runners read the ratio low. Elsewhere (rungs 2 to 6, the jobs
rows) it did not follow the runner's speed over 82 CI runs of December 2026 (correlation -0.24 to +0.27). With the locked
libraries jobs at concurrency 4 do ("The baseline" in bench/RESULTS.md); that row's baseline allows for it instead."""

STALE_SHARE: Final = 0.5
"""When this share or more of the first attempt's rows (those with a reference rate) ran below SLOW_RUNNER, the
reference rates are stale (a slower FastAPI release, a slower harness), not one runner slow: nothing is excused. The
first attempt spreads over five runners; over 82 CI runs at most 3 of its 12 rows (25%) were below, and in one of the
nine runs behind the present rates 6 of 13 (46%). The second
attempt is one shard on one runner, where a slow CPU puts most rows near the line, so it is not judged."""


def _rival_rate(data: Json, key: tuple[str, str]) -> float:
    """The rival's median of one row of `data`: Celery's jobs/s for a jobs key, else FastAPI's requests/s."""
    if key[0] == "jobs":
        return _jobs_rate(data["jobs"][key[1]]["fastapi"])
    return _summary(data["results"][key[0]][key[1]]["fastapi"])["rps"]


def reference_rate(baseline: Json, key: tuple[str, str]) -> float | None:
    """The row's reference rate in the baseline's `meta.reference_rates` (keyed by the row's label), or None."""
    rates: object = baseline.get("meta", {}).get("reference_rates")
    if not isinstance(rates, dict):
        return None
    value: object = cast(Json, rates).get(_label(key))
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def _below_reference(data: Json, baseline: Json, key: tuple[str, str]) -> bool | None:
    """Whether a row's rival ran below SLOW_RUNNER of its reference rate in `data`; None without a reference rate."""
    reference = reference_rate(baseline, key)
    return None if reference is None else _rival_rate(data, key) < SLOW_RUNNER * reference


def stale_reference(data: Json, baseline: Json) -> bool:
    """Whether STALE_SHARE or more of the rows of `data` that have a reference rate ran below SLOW_RUNNER of it."""
    shared = (_keys(data) & _keys(baseline)) | (_job_keys(data) & _job_keys(baseline))
    below = [b for b in (_below_reference(data, baseline, key) for key in shared) if b is not None]
    return bool(below) and sum(below) / len(below) >= STALE_SHARE


def slow_runner(data: Json, baseline: Json, key: tuple[str, str]) -> bool:
    """Whether this attempt of a row ran on a slow runner for it: a row of SLOW_RUNNER_ROWS whose rival ran below
    SLOW_RUNNER of its reference rate, with its ratio no more than SLOW_RUNNER_DROP below the baseline. False without a
    reference rate. (`second_attempt` also excuses nothing when the first attempt's reference rates look stale.)"""
    if _label(key) not in SLOW_RUNNER_ROWS or not _below_reference(data, baseline, key):
        return False
    now, then = _ratio_of(data, key), _ratio_of(baseline, key)
    if now is None or then is None:
        return False
    return now >= then * (1 - SLOW_RUNNER_DROP)


def _row_machine(meta: Json, key: tuple[str, str]) -> str | None:
    """The CPU model of the runner that measured a row: its shard's (`meta.shards`), else the run's machine."""
    for shard in meta.get("shards", []):
        if key[0] == "jobs":  # every shard's meta names the job concurrencies; only a rung 6 shard measures them
            mine = 6 in shard.get("rungs", []) and _workers(key[1]) in shard.get("job_concurrency", [])
        else:
            mine = int(key[0]) in shard.get("rungs", []) and not shard.get("jobs_only")
        if mine and shard.get("machine"):
            return _cpu_model(shard["machine"])
    return _cpu_model(meta["machine"]) if meta.get("machine") and not meta.get("shards") else None


def _runner_note(data: Json, baseline: Json, key: tuple[str, str]) -> str:
    """"; FastAPI <rate> requests/s, <share> of its reference <rate>[: a slow runner][, on <CPU>]" for a too-slow
    row's message: how fast the runner was for this row. Only the parts the files carry."""
    jobs = key[0] == "jobs"
    rate, reference = _rival_rate(data, key), reference_rate(baseline, key)
    note = f"; {'Celery' if jobs else 'FastAPI'} {rate:,.0f} {'jobs' if jobs else 'requests'}/s"
    if reference is not None:
        note += f", {rate / reference:.0%} of its reference {reference:,.0f}"
        if rate < SLOW_RUNNER * reference:
            note += ": a slow runner"
    machine = _row_machine(data.get("meta", {}), key)
    return f"{note}, on {machine}" if machine else note


UNBASELINED: Final[frozenset[str]] = frozenset()
"""Rungs added to the ladder since `baseline.json` was taken: measured and reported, not gated. Empty it when the
baseline is re-taken with them. Any other rung missing from the baseline (one a re-baseline left out, the top one
included) fails the run."""


def _fresh_rungs(current: Json, baseline: Json) -> list[str]:
    """The rungs of this run that are in `UNBASELINED` and that the baseline does not have."""
    return sorted((r for r in current["results"] if r in UNBASELINED and r not in baseline["results"]), key=int)


def new_rungs(current: Json, baseline: Json) -> list[str]:
    """The rungs this run measured that the baseline has never seen (`UNBASELINED`): printed, not gated, until a
    re-baseline."""
    return [
        f"rung {rung}: new since the baseline, so not gated (re-baseline from this workflow's bench-results "
        "artifact to gate it)"
        for rung in _fresh_rungs(current, baseline)
    ]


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


NOT_LIBRARIES: Final[frozenset[str]] = frozenset({"Bast", "Docker"})
"""The entries of `meta.versions` that `version_notes` leaves out: what is measured, and the runner's own."""


def version_notes(current: Json, baseline: Json) -> list[str]:
    """What this run measured with in another version than the baseline (a changed uv.lock, or a newer Postgres, Redis
    or Python image): printed, never gated. Nothing when either has no versions."""
    now, then = (data.get("meta", {}).get("versions") for data in (current, baseline))
    if not now or not then:
        return []
    changed = [
        f"{name} {then.get(name, 'none')} -> {now.get(name, 'none')}"
        for name in sorted((now.keys() | then.keys()) - NOT_LIBRARIES)
        if now.get(name) != then.get(name)
    ]
    return [f"other versions than the baseline's, so a changed ratio may not be Bast's: {', '.join(changed)}"] if changed else []


class MergeError(ValueError):
    """Shards that cannot be one run: a key measured twice, different settings, or no shard at all."""


SHARED_SETTINGS: Final = ("commit", "runs", "duration", "connections", "warmup", "approve_pool", "jobs")
"""What every complete shard of one run must agree on: the same checkout, measured the same way."""


def merge(shards: list[Json]) -> Json:
    """One run's JSON from the JSON of its shards (see the module docstring); raises MergeError."""
    if not shards:
        raise MergeError("no shard to merge")
    for number, shard in enumerate(shards):
        if not isinstance(shard.get("meta"), dict):
            raise MergeError(f"shard {number + 1} has no meta")
    complete = [shard for shard in shards if not shard["meta"].get("partial")]
    for setting in SHARED_SETTINGS:
        values = {json.dumps(shard["meta"].get(setting)) for shard in complete}
        if setting == "commit":  # a partial shard may lack the settings (its containers may have failed), not its checkout
            values |= {json.dumps(shard["meta"]["commit"]) for shard in shards if "commit" in shard["meta"]}
        if len(values) > 1:
            raise MergeError(f"the shards differ in {setting}: {', '.join(sorted(values))}")
    merged: Json = {"meta": {}, "results": {}}
    owner: dict[tuple[str, ...], int] = {}
    for number, shard in enumerate(shards):
        keys = [("results", rung, endpoint) for rung, entries in shard.get("results", {}).items() for endpoint in entries]
        keys += [("jobs", label) for label in shard.get("jobs", {})] + [("stretch", e) for e in shard.get("stretch", {})]
        for key in keys:
            if key in owner:
                raise MergeError(f"{' '.join(key)}: measured by more than one shard (shards {owner[key] + 1} and {number + 1})")
            owner[key] = number
        for rung, entries in shard.get("results", {}).items():
            merged["results"].setdefault(rung, {}).update(entries)
        for key in ("jobs", "stretch"):
            if shard.get(key):
                merged.setdefault(key, {}).update(shard[key])
    metas = [shard.get("meta", {}) for shard in shards]
    meta: Json = copy.deepcopy((complete or shards)[0].get("meta", {}))
    meta.pop("jobs_only", None)
    meta["rungs"] = sorted({rung for m in metas for rung in m.get("rungs", [])})
    meta["job_concurrency"] = sorted({c for m in metas for c in m.get("job_concurrency", [])})
    commands = {label: apps for m in metas for label, apps in m.get("worker_commands", {}).items()}
    if commands:
        meta["worker_commands"] = dict(sorted(commands.items(), key=lambda item: _workers(item[0])))
    else:
        meta.pop("worker_commands", None)
    meta["stretch"] = any(m.get("stretch") for m in metas)
    machines = list(dict.fromkeys(m["machine"] for m in metas if m.get("machine")))
    if machines:
        meta["machine"] = "; ".join(machines)
    meta["shards"] = [
        {key: m[key] for key in ("rungs", "job_concurrency", "jobs_only", "machine", "versions", "partial", "error") if key in m}
        for m in metas
    ]
    errors = [f"shard {number + 1}: {m.get('error', 'partial')}" for number, m in enumerate(metas) if m.get("partial")]
    if errors:
        meta |= {"partial": True, "error": "; ".join(errors)}
    else:
        meta.pop("partial", None)
        meta.pop("error", None)
    merged["meta"] = meta
    return merged


def partial_path(out: Path) -> Path:
    """Where a partial run goes: next to `out`, `.partial` before its extension (as bench.ladder.run does)."""
    return out.with_name(f"{out.stem}.partial{out.suffix or '.json'}")


def _merge_files(out: Path, inputs: list[Path]) -> int:
    try:
        shards = [json.loads(path.read_text()) for path in inputs]
        merged = merge(shards)
    except (OSError, ValueError) as exc:  # MergeError and json.JSONDecodeError are ValueErrors
        _say(f"MERGE REFUSED {exc}")
        return 2
    target = partial_path(out) if merged["meta"].get("partial") else out
    if target != out:  # an earlier merge's joined file is not this run's
        out.unlink(missing_ok=True)
    target.write_text(json.dumps(merged, indent=2) + "\n")
    if merged["meta"].get("partial"):
        _say(f"wrote {target}: a shard is partial ({json.dumps(merged['meta']['error'])}); {out} is not written")
        return 1
    _say(f"wrote {target} from {len(inputs)} shard(s)")
    return 0


def _say(text: str) -> None:
    """Print `text` on one line: names and errors come from the results files, and a line of theirs starting
    with `::` would be a GitHub workflow command in the CI log."""
    print(" ".join(text.splitlines()))


def needs_second_attempt(current: Json, baseline: Json) -> bool:
    """Whether one shard's results are worth measuring once more on a fresh runner: too-slow rows are all that is
    wrong with them (what `check --shard` exits 3 on). A broken shard is never measured again."""
    if is_cache(current) or is_cache(baseline):
        return False
    broken, slower = compare(current, baseline, shard=True)
    return not broken and bool(slower) and not is_provisional(baseline)


LEG_ID: Final = re.compile(r"[a-z0-9][a-z0-9-]*")
"""A leg's id names its artifacts (bench-results-<id>, retry-results-<id>)."""


def _leg(folder: Path) -> Json:
    """The `shard.json` a shard leg wrote next to its results: its name, id and bench.ladder.run arguments."""
    leg = json.loads((folder / "shard.json").read_text())
    if not isinstance(leg, dict) or not all(isinstance(cast(Json, leg).get(key), str) for key in ("name", "id", "args")):
        raise ValueError(f"{folder}/shard.json: needs a name, an id and args, each a string")
    leg = cast(Json, leg)
    if not LEG_ID.fullmatch(leg["id"]):
        raise ValueError(f"{folder}/shard.json: the id {json.dumps(leg['id'])} is not lowercase letters, digits and dashes")
    return {key: leg[key] for key in ("name", "id", "args")}


def _triage_files(baseline_path: Path, folders: list[Path], matrix: Path) -> int:
    """Write the `retry` job's matrix ({"include": [legs]}, one line) of the shards that need a second attempt."""
    baseline: Json = json.loads(baseline_path.read_text())
    legs: list[Json] = []
    refused = 0
    for folder in folders:
        try:
            leg = _leg(folder)
        except (OSError, ValueError) as exc:
            _say(f"REFUSED {exc}")
            refused += 1
            continue
        results = folder / "bench-results.json"
        if not results.is_file():
            _say(f"{leg['name']}: no complete results (the ladder job fails on its rows): not measured again")
            continue
        try:
            again = needs_second_attempt(json.loads(results.read_text()), baseline)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:  # not a results file
            _say(f"{leg['name']}: unreadable results ({exc!r}): not measured again")
            continue
        _say(f"{leg['name']}: {'only too-slow rows, so measured once more' if again else 'not measured again'}")
        if again:
            legs.append(leg)
    matrix.write_text(json.dumps({"include": legs}) + "\n")
    return 1 if refused else 0


def _slow_runner_notes(current: Json, retry: Json, baseline: Json) -> list[str]:
    """Why no attempt could count as on a slow runner: a row of SLOW_RUNNER_ROWS without a reference rate, or an
    attempt whose reference rates look stale."""
    notes: list[str] = []
    for label in sorted(SLOW_RUNNER_ROWS):
        key = next((k for k in _keys(current) | _job_keys(current) if _label(k) == label), None)
        if key is not None and reference_rate(baseline, key) is None:
            notes.append(f"{label} has no reference rate in the baseline's meta.reference_rates, so no attempt of it "
                         "counts as on a slow runner (see SLOW_RUNNER in bench/ladder/report.py)")
    if stale_reference(current, baseline):
        notes.append(f"the reference rates look stale in this run: {STALE_SHARE:.0%} or more of its rows' rivals ran "
                     f"below {SLOW_RUNNER:.0%} of them, so no attempt counts as on a slow runner "
                     "(re-take meta.reference_rates)")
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
    check.add_argument(
        "--shard", action="store_true", help="the results are one shard of a run: the baseline's other keys are not missing"
    )
    check.add_argument(
        "--retry",
        type=Path,
        help="the second attempts of the shards that failed, joined: a row fails only when it is too slow in both",
    )
    triage = commands.add_parser("triage", help="the shards to measure once more: too-slow rows are their only trouble")
    triage.add_argument("baseline_json", type=Path)
    triage.add_argument("folders", type=Path, nargs="+", help="one folder per shard: its shard.json and results")
    triage.add_argument("--matrix", type=Path, required=True, help="where to write the retry job's matrix")
    join = commands.add_parser("merge", help="join the JSON of a run's shards into one file")
    join.add_argument("out", type=Path)
    join.add_argument("shards", type=Path, nargs="+")
    args = parser.parse_args(argv)
    if args.command == "check" and args.shard and args.retry:
        parser.error("--retry checks a whole run's two attempts; it does not take --shard")
    if args.command == "merge":
        return _merge_files(args.out, args.shards)
    if args.command == "triage":
        return _triage_files(args.baseline_json, args.folders, args.matrix)
    current: Json = json.loads(args.results_json.read_text())
    if args.command == "write":
        if is_cache(current):  # its own block, unless --marker names one
            marker = CACHE_MARKER if args.marker == MARKER else args.marker
            update(args.results, render_cache(current), marker)
        else:
            update(args.results, render(current), args.marker)
        _say(f"wrote {args.results}")
        return 0
    baseline: Json = json.loads(args.baseline_json.read_text())
    if is_cache(current) or is_cache(baseline):
        _say("REGRESSION the cache rung is not part of the gate: check takes the ladder's results")
        return 1
    retry: Json | None = json.loads(args.retry.read_text()) if args.retry else None
    cleared: list[str] = []
    excused: list[str] = []
    if retry is None:
        broken, slower = compare(current, baseline, args.shard)
    else:
        broken, slower, cleared, excused = second_attempt(current, retry, baseline)
    noisy = set(noisy_slower(current, baseline, args.shard))
    provisional = is_provisional(baseline)
    _say(f"this run{_runners(current.get('meta', {})) or ' (no machine recorded)'}")
    if retry is not None and (_keys(retry) or _job_keys(retry)):
        _say(f"second attempt{_runners(retry.get('meta', {})) or ' (no machine recorded)'}")
    for message in broken:
        _say(f"REGRESSION {message}")
    for message in slower:
        noisy_row = any(message.startswith(row) for row in noisy)
        _say(f"{'WARNING' if provisional else 'NOISY' if noisy_row else 'REGRESSION'} {message}")
    for message in cleared:
        _say(f"CLEARED {message}")
    for message in excused:
        _say(f"SLOW-RUNNER {message}")
    for message in (*new_rungs(current, baseline), *version_notes(current, baseline), *p99_notes(current, baseline)):
        _say(f"NOTE {message}")
    if retry is not None and (slower or excused):
        for message in _slow_runner_notes(current, retry, baseline):
            _say(f"NOTE {message}")
    failed = broken + ([] if provisional else slower)
    if provisional and slower:
        _say(
            f"{len(slower)} warning(s): the baseline is provisional, so slower numbers do not fail the gate "
            "(re-baseline from this workflow's bench-results artifact and drop the flag)"
        )
    if failed and not broken and retry is None:  # only slower rows: a second draw on a fresh runner may clear them
        if args.shard:
            then = "measure the shard once more on a fresh runner; a row fails only when it is too slow in both"
        else:
            then = ("no second attempt was given (in CI the `retry` job should have measured the shard again); "
                    "re-run the failing shard (or the workflow) to measure it once more")
        _say(f"{len(failed)} slower row(s), nothing broken: {then}")
        return 3
    if failed:
        _say(f"{len(failed)} regression(s)")
    elif excused:
        rows = "1 row" if len(excused) == 1 else f"{len(excused)} rows"
        _say(f"no regression against the baseline ({rows} too slow only on slow runners, not failed)")
    else:
        _say("no regression against the baseline")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
