"""bench/ladder/run.py: the runner's pure parts (no Docker)."""

import argparse
import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from bench.ladder import common, run

T0 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
SEED = {"manager_token": "token"}


def test_jobs_per_s_counts_the_gaps_between_the_first_and_last_job() -> None:
    assert run.jobs_per_s(10, T0, T0 + timedelta(seconds=3)) == 3.0


def test_jobs_per_s_needs_two_jobs() -> None:
    with pytest.raises(ValueError):
        run.jobs_per_s(1, T0, T0)


def test_jobs_per_s_needs_time_to_pass() -> None:
    with pytest.raises(ValueError):
        run.jobs_per_s(10, T0, T0)


def test_expected_jobs_counts_only_the_2xx_approves() -> None:
    assert run.expected_jobs({"200": 9900, "403": 100}) == 9900
    assert run.expected_jobs({"200": 5, "201": 2, "409": 7, "500": 1}) == 7
    assert run.expected_jobs({}) == 0


def test_job_window_reads_count_and_epochs_from_psql() -> None:
    first, last = T0.timestamp(), (T0 + timedelta(seconds=2.5)).timestamp()
    assert run.job_window(f"42|{first}|{last}") == (42, T0, T0 + timedelta(seconds=2.5))


def test_job_window_with_no_rows_is_empty() -> None:
    assert run.job_window("0||") == (0, None, None)


def test_job_timeout_is_two_minutes_plus_the_jobs_at_twenty_a_second() -> None:
    assert run.job_timeout(10_000) == 620
    assert run.job_timeout(2) < 130  # a finite bound even for the smallest fill: a stuck drain fails, never hangs


def test_bast_worker_command() -> None:
    assert run.worker_command("bast", 1) == "APP_MODULE=bench.ladder.bast_app:from_env panther worker --concurrency 1"
    assert run.worker_command("bast", 4) == "APP_MODULE=bench.ladder.bast_app:from_env panther worker --concurrency 4"


def test_celery_worker_command_is_solo_at_one_and_threads_above() -> None:
    base = "celery -A bench.ladder.celery_app:celery worker --without-heartbeat --without-gossip --without-mingle"
    assert run.worker_command("fastapi", 1) == f"{base} --pool solo"
    assert run.worker_command("fastapi", 4) == f"{base} --pool threads --concurrency 4"


def test_worker_command_rejects_an_unknown_app() -> None:
    with pytest.raises(ValueError):
        run.worker_command("stretch", 1)


def test_rung_6_measures_the_approve_endpoint_only() -> None:
    todo = run.endpoints(6, SEED, run.POOL_STEP)
    assert [e.name for e in todo] == ["POST /api/orders/{id}/approve"]
    (approve,) = todo
    assert approve.approve and approve.method == "POST"
    assert "Authorization: Bearer token" in approve.headers
    assert f"X-Organization: {common.APPROVE_ORG}" in approve.headers


def test_rung_5_still_measures_list_and_approve() -> None:
    assert [e.name for e in run.endpoints(5, SEED, run.POOL_STEP)] == [
        "GET /api/orders?first=25",
        "POST /api/orders/{id}/approve",
    ]


def test_parse_rungs_reaches_rung_7() -> None:
    assert run.parse_rungs("1-6") == [1, 2, 3, 4, 5, 6]
    assert run.parse_rungs("1-7") == [1, 2, 3, 4, 5, 6, 7]
    assert run.parse_rungs("7") == [7]
    with pytest.raises(argparse.ArgumentTypeError):
        run.parse_rungs("1-8")


def test_rung_7_measures_the_signed_in_page_only() -> None:
    (page,) = run.endpoints(7, SEED, run.POOL_STEP)
    assert page.name == "GET /orders" and page.method == "GET" and page.path == "/orders"
    assert page.headers == (f"Cookie: __Host-bast_session={common.MANAGER_SESSION}",)
    assert not page.approve and page.body is None


def test_rung_7_app_environment_has_no_queue() -> None:
    env = run.Bench(1, 5, 64).app_env(7)
    assert env["DATABASE_URL"] == run.DB_URL and env["LADDER_RUNG"] == "7"
    assert "REDIS_URL" not in env and "QUEUE_DRIVER" not in env


def test_defaults_run_every_rung_with_ten_thousand_jobs() -> None:
    args = run.parser().parse_args([])
    assert args.rungs == list(common.RUNGS)
    assert args.jobs == 10_000


def test_jobs_must_be_at_least_two() -> None:
    assert run.parser().parse_args(["--jobs", "2"]).jobs == 2
    for bad in ("1", "0", "-5", "many"):
        with pytest.raises(SystemExit):
            run.parser().parse_args(["--jobs", bad])


def test_concurrency_order_rotates_with_the_run() -> None:
    assert run.JOB_CONCURRENCY == (1, 4)
    assert [run.concurrency_order(n) for n in range(5)] == [(1, 4), (4, 1), (1, 4), (4, 1), (1, 4)]


# A /proc/<pid>/stat line: the comm field (in parentheses) may hold spaces and parentheses; utime and
# stime are the 14th and 15th fields (cutime 7 and cstime 9 are the children's, not counted).
STAT = "42 (celery worker) x) S 1 42 42 0 -1 4194560 100 0 0 0 1500 250 7 9 20 0 1 0 3000 1000 200"


def test_cpu_ticks_are_utime_plus_stime() -> None:
    assert run.cpu_ticks(STAT) == 1750
    assert run.cpu_ticks("7 (sh) R 1 7 7 0 -1 0 0 0 0 0 3 4 0 0 20 0 1 0 10 10 10") == 7


def test_cpu_ms_per_job() -> None:
    # 1 500 ticks at 100 a second = 15 s of CPU over 10 000 jobs = 1.5 ms a job
    assert run.cpu_ms_per_job(250, 1750, 100, 10_000) == pytest.approx(1.5)
    with pytest.raises(ValueError):
        run.cpu_ms_per_job(0, 10, 100, 0)


def test_rung_6_app_environment_has_the_redis_queue() -> None:
    bench = run.Bench(1, 5, 64)
    env = bench.app_env(6)
    assert env["QUEUE_DRIVER"] == "redis" and env["REDIS_URL"] == run.REDIS_URL
    assert env["DATABASE_URL"] == run.DB_URL and env["LADDER_RUNG"] == "6"
    assert "REDIS_URL" not in bench.app_env(5)


def fill(status: dict[str, int], errors: dict[str, int] | None = None) -> dict[str, object]:
    return {"statusCodeDistribution": status, "errorDistribution": errors or {}}


def test_fill_jobs_counts_the_2xx_approves() -> None:
    assert run.fill_jobs(fill({"200": 1990, "403": 10})) == 1990


def test_fill_jobs_refuses_transport_errors() -> None:
    with pytest.raises(ValueError, match="connection closed"):
        run.fill_jobs(fill({"200": 1990}, {"connection closed": 1}))


def test_fill_jobs_needs_two_jobs() -> None:
    with pytest.raises(ValueError):
        run.fill_jobs(fill({"200": 1, "403": 1999}))


def test_check_drain_accepts_every_job_succeeded_and_settled() -> None:
    run.check_drain(2000, 2000, 2000, {"succeeded": 2000})


def test_check_drain_refuses_a_denied_job() -> None:
    with pytest.raises(ValueError, match="denied PolicyDenied"):
        run.check_drain(2000, 2000, 2000, {"succeeded": 1999, "denied PolicyDenied": 1})


def test_check_drain_refuses_an_overshoot() -> None:
    with pytest.raises(ValueError, match="2001"):
        run.check_drain(2000, 2001, 2001, {"succeeded": 2001})


def test_check_drain_refuses_a_count_still_moving() -> None:
    with pytest.raises(ValueError, match="still"):
        run.check_drain(2000, 2000, 2003, {"succeeded": 2003})


def test_parse_outcomes_reads_psql_rows() -> None:
    assert run.parse_outcomes("succeeded||1999\ndenied|PolicyDenied|1") == {"succeeded": 1999, "denied PolicyDenied": 1}
    assert run.parse_outcomes("") == {}


def test_worker_commands_names_every_concurrency_and_app() -> None:
    commands = run.worker_commands()
    assert list(commands) == ["concurrency 1", "concurrency 4"]
    assert commands["concurrency 4"] == {"bast": run.worker_command("bast", 4), "fastapi": run.worker_command("fastapi", 4)}


class WaitBench(run.Bench):
    """`wait_for_jobs` without Docker: the job count goes through `counts` (the last one repeats), the
    worker is up or not, and the outcome query says every counted job succeeded."""

    def __init__(self, counts: list[int], alive: bool = True) -> None:
        super().__init__(1, 5, 1)
        self.counts, self.alive, self.polls = counts, alive, 0

    def job_rows(self) -> tuple[int, datetime | None, datetime | None]:
        self.polls += 1
        assert self.polls < 500, "wait_for_jobs kept polling: it would hang"
        return (self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]), None, None

    def exec_py(self, script: str, env: dict[str, str] | None = None, timeout: float | None = 600) -> str:
        if "kill -0" in script:
            return "up" if self.alive else ""
        return "worker log line"

    def psql(self, sql: str) -> str:
        return f"succeeded||{self.counts[0]}"


@pytest.fixture
def fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run, "JOB_POLL_SECONDS", 0.001)


@pytest.mark.usefixtures("fast_poll")
def test_wait_for_jobs_times_out_loudly() -> None:
    with pytest.raises(RuntimeError, match="(?s)3 of 10 jobs after 0 s.*worker log line"):
        WaitBench([3]).wait_for_jobs(10, timeout=0.02)


@pytest.mark.usefixtures("fast_poll")
def test_wait_for_jobs_fails_when_the_worker_exits() -> None:
    with pytest.raises(RuntimeError, match="(?s)worker exited after 3 of 10 jobs.*worker log line"):
        WaitBench([3], alive=False).wait_for_jobs(10, timeout=60)


@pytest.mark.usefixtures("fast_poll")
def test_wait_for_jobs_returns_once_every_job_is_in() -> None:
    bench = WaitBench([5, 10])
    bench.wait_for_jobs(10, timeout=60)
    assert bench.polls == 3  # 5, 10, then the settle poll


@pytest.mark.usefixtures("fast_poll")
def test_wait_for_jobs_refuses_a_drain_still_growing() -> None:
    with pytest.raises(RuntimeError, match="still growing"):
        WaitBench([10, 11]).wait_for_jobs(10, timeout=60)


class JobBench(run.Bench):
    """`measure_jobs` without Docker: `fills` are oha's answers in turn; the worker reports
    `ticks` (start, end) and the drain spans 2 s."""

    def __init__(self, fills: list[dict[str, object]], ticks: tuple[int, int] = (50, 2050)) -> None:
        super().__init__(1, 5, 1)
        self.fills, self.ticks = fills, list(ticks)
        self.resets = 0
        self.expected: list[int] = []

    def reset(self, rung: int) -> None:
        self.resets += 1

    def oha(self, endpoint: run.Endpoint, seconds: int | None = None, requests: int | None = None) -> dict[str, Any]:
        return self.fills.pop(0)  # type: ignore[return-value]

    @contextmanager
    def working(self, rung: int, app: str, concurrency: int) -> Generator[None]:
        yield

    def wait_for_jobs(self, expected: int, timeout: float) -> None:
        self.expected.append(expected)

    def job_rows(self) -> tuple[int, datetime | None, datetime | None]:
        return self.expected[-1], T0, T0 + timedelta(seconds=2)

    def worker_cpu_ticks(self) -> int:
        return self.ticks.pop(0)

    def clock_ticks(self) -> int:
        return 100


APPROVE = run.endpoints(6, SEED, run.POOL_STEP)[0]


def test_measure_jobs_records_start_rate_and_cpu() -> None:
    bench = JobBench([fill({"200": 1001, "403": 9})])
    one = bench.measure_jobs(6, "bast", APPROVE, 1)
    assert one["jobs"] == 1001 and one["jobs_per_s"] == 500 and one["seconds"] == 2
    assert one["cpu_ms_per_job"] == pytest.approx(2000 / 100 * 1000 / 1001)  # 20 s of CPU over 1 001 jobs
    assert datetime.fromisoformat(one["started"]).tzinfo is not None
    assert bench.resets == 1


def test_measure_jobs_retries_a_fill_with_transport_errors_once() -> None:
    bench = JobBench([fill({"200": 990}, {"connection closed": 1}), fill({"200": 1001})])
    assert bench.measure_jobs(6, "bast", APPROVE, 4)["jobs"] == 1001
    assert bench.resets == 2  # reset, fill, reset again, fill again


def test_measure_jobs_fails_on_a_second_fill_with_transport_errors() -> None:
    bench = JobBench([fill({"200": 990}, {"connection closed": 1}), fill({"200": 995}, {"timeout": 2})])
    with pytest.raises(RuntimeError, match="timeout"):
        bench.measure_jobs(6, "bast", APPROVE, 1)
    assert bench.resets == 2 and bench.expected == []  # no worker started


def test_measure_jobs_does_not_retry_a_fill_that_queued_too_little() -> None:
    bench = JobBench([fill({"403": 1000}), fill({"200": 1001})])
    with pytest.raises(RuntimeError, match="queued 0 jobs"):
        bench.measure_jobs(6, "bast", APPROVE, 1)
    assert bench.resets == 1


class RungBench(run.Bench):
    """`run_rung` without Docker: records the order of the job measurements."""

    def __init__(self, runs: int, **kw: Any) -> None:
        super().__init__(runs, 5, 1, **kw)
        self.order: list[tuple[str, int]] = []
        self.measured = 0

    def prepare(self, rung: int) -> dict[str, Any]:
        return SEED

    @contextmanager
    def serving(self, rung: int, spec: run.AppSpec) -> Generator[None]:
        yield

    def measure(self, rung: int, endpoint: run.Endpoint) -> dict[str, Any]:
        self.measured += 1
        return {"rps": 1.0, "p50": 1.0, "p99": 1.0, "status": {"200": 1}}

    def measure_jobs(self, rung: int, app: str, approve: run.Endpoint, concurrency: int) -> dict[str, Any]:
        self.order.append((app, concurrency))
        return {"jobs_per_s": 1.0, "jobs": 2, "seconds": 1.0}


APPS = [run.AppSpec("bast", "-"), run.AppSpec("fastapi", "-")]


def test_run_rung_rotates_the_concurrency_order_with_the_run() -> None:
    bench = RungBench(2)
    bench.run_rung(6, APPS)
    assert bench.order == [
        ("bast", 1), ("bast", 4), ("fastapi", 1), ("fastapi", 4),  # run 1: bast first, 1 then 4
        ("fastapi", 4), ("fastapi", 1), ("bast", 4), ("bast", 1),  # run 2: fastapi first, 4 then 1
    ]


def test_run_rung_7_has_no_job_phase() -> None:
    bench = RungBench(2)
    result = bench.run_rung(7, APPS)
    assert list(result) == ["GET /orders"]
    assert [len(result["GET /orders"][app.name]["runs"]) for app in APPS] == [2, 2]
    assert bench.order == [] and bench.jobs == {}


class FailingBench(RungBench):
    """A run that fails in its second run of rung 6, after one run of results."""

    def start(self) -> None:
        pass

    def stop(self) -> None:
        self.stopped = True

    def measure_jobs(self, rung: int, app: str, approve: run.Endpoint, concurrency: int) -> dict[str, Any]:
        if len(self.order) == 4:
            raise RuntimeError("the worker exited")
        return super().measure_jobs(rung, app, approve, concurrency)

    def meta(self, rungs: list[int], stretch: bool) -> dict[str, Any]:
        return {"date": "2026-12-06", "commit": "abc1234", "rungs": rungs}


def failing_bench(runs: int | None = None, start: bool = True) -> Callable[..., run.Bench]:
    """A stand-in for `run.Bench` that makes a FailingBench (of `runs` runs, or the command line's), or fails
    the test when `start` is False and the run gets as far as making one."""

    def make(cli_runs: int, duration: int, connections: int, jobs: int, **kw: Any) -> run.Bench:
        if not start:
            pytest.fail("the run must not start")
        return FailingBench(cli_runs if runs is None else runs, **kw)

    return make


def test_partial_path_sits_next_to_out() -> None:
    assert run.partial_path(Path("bench/ladder/results.json")) == Path("bench/ladder/results.partial.json")
    assert run.partial_path(Path("bench-results.json")) == Path("bench-results.partial.json")
    assert run.partial_path(Path("out")) == Path("out.partial.json")


COMPLETE = '{"meta": {"commit": "a complete run"}, "results": {}}\n'


def test_a_failed_run_writes_what_it_gathered_as_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "results.json"
    out.write_text(COMPLETE)  # the committed record a failed run must not replace
    monkeypatch.setattr(run, "Bench", failing_bench())
    with pytest.raises(RuntimeError, match="the worker exited"):
        run.main(["--rungs", "6", "--runs", "2", "--out", str(out)])
    assert out.read_text() == COMPLETE
    data = json.loads((tmp_path / "results.partial.json").read_text())
    assert data["meta"]["partial"] is True and "the worker exited" in data["meta"]["error"]
    assert data["meta"]["commit"] == "abc1234"
    approve = data["results"]["6"]["POST /api/orders/{id}/approve"]
    assert len(approve["fastapi"]["runs"]) == 2 and len(approve["bast"]["runs"]) == 1  # run 2: fastapi went first
    assert len(data["jobs"]["concurrency 1"]["bast"]["runs"]) == 1


def test_a_finished_run_is_not_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "results.json"
    monkeypatch.setattr(run, "Bench", failing_bench(1))
    assert run.main(["--rungs", "6", "--runs", "1", "--out", str(out)]) == 0
    assert "partial" not in json.loads(out.read_text())["meta"]


def test_a_finished_run_removes_a_stale_partial_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out, stale = tmp_path / "results.json", tmp_path / "results.partial.json"
    stale.write_text('{"meta": {"partial": true}}')
    monkeypatch.setattr(run, "Bench", failing_bench(1))
    assert run.main(["--rungs", "6", "--runs", "1", "--out", str(out)]) == 0
    assert out.exists() and not stale.exists()


def _git(root: Path, *args: str) -> None:
    # Isolated from the developer's git config: commit signing or hooks there must not break the test.
    run.sh("git", "-C", str(root), "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args)


def test_tree_dirty_ignores_the_run_outputs_but_not_other_changes(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "bench" / "ladder").mkdir(parents=True)
    tracked = tmp_path / "bench" / "ladder" / "run.py"
    tracked.write_text("x = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "init")
    assert run.tree_dirty(tmp_path) is False
    (tmp_path / "bench" / "RESULTS.md").write_text("table\n")
    (tmp_path / "bench" / "ladder" / "results.json").write_text("{}\n")
    (tmp_path / "bench" / "ladder" / "results.partial.json").write_text("{}\n")  # a failed run's leftovers
    (tmp_path / "bench" / "ladder" / "results-rung6.partial.json").write_text("{}\n")
    assert run.tree_dirty(tmp_path) is False
    tracked.write_text("x = 2\n")
    assert run.tree_dirty(tmp_path) is True


def test_nothing_lands_in_the_checkout_before_a_measurement() -> None:
    # Anything a leg puts in its checkout before measuring would make the attempt's meta.commit "<sha> (dirty)"
    # (tree_dirty), and `report merge` would refuse the attempts.
    jobs = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github" / "workflows" / "bench.yml").read_text())["jobs"]
    for job in ("shard", "retry"):
        steps = jobs[job]["steps"]
        measure = next(i for i, step in enumerate(steps) if "bench.ladder.run" in step.get("run", ""))
        before = steps[:measure]
        assert all("download-artifact" not in step.get("uses", "") for step in before), job
        assert all("shard.json" not in step.get("run", "") for step in before), job  # the shard names itself after


def test_measure_with_no_successful_responses_says_so() -> None:
    answer = {
        "summary": {"requestsPerSec": 0.0},
        "latencyPercentiles": {"p50": None, "p99": None},
        "statusCodeDistribution": {},
        "errorDistribution": {"connection refused": 64},
    }
    bench = JobBench([answer, answer])
    with pytest.raises(RuntimeError, match="no successful responses for rung 6"):
        bench.measure(6, APPROVE)


# --- running one shard of the ladder (bench.yml runs rung groups, and rung 6 per worker concurrency, in parallel)


def test_parse_job_concurrency_takes_a_subset_of_job_concurrency() -> None:
    assert run.parse_job_concurrency("1,4") == (1, 4)
    assert run.parse_job_concurrency("4") == (4,)
    assert run.parse_job_concurrency("4,1") == (1, 4)  # always in JOB_CONCURRENCY's order


@pytest.mark.parametrize("bad", ["", "2", "1,2", "x", "4,4", "1,"])
def test_parse_job_concurrency_refuses_anything_else(bad: str) -> None:
    with pytest.raises(SystemExit):
        run.parser().parse_args(["--job-concurrency", bad])


def test_defaults_measure_requests_and_every_job_concurrency() -> None:
    args = run.parser().parse_args([])
    assert args.job_concurrency == run.JOB_CONCURRENCY
    assert args.jobs_only is False


def test_jobs_only_needs_rung_6_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run, "Bench", failing_bench(start=False))
    for rungs in ("5", "5-6", "1-6"):
        with pytest.raises(SystemExit):
            run.main(["--rungs", rungs, "--jobs-only", "--out", str(tmp_path / "out.json")])


def test_run_rung_measures_only_the_chosen_job_concurrency() -> None:
    bench = RungBench(2, job_concurrency=(4,))
    bench.run_rung(6, APPS)
    assert bench.order == [("bast", 4), ("fastapi", 4), ("fastapi", 4), ("bast", 4)]
    assert list(bench.jobs) == ["concurrency 4"]


def test_run_rung_jobs_only_measures_no_requests() -> None:
    bench = RungBench(1, job_concurrency=(1,), jobs_only=True)
    assert bench.run_rung(6, APPS) == {}
    assert bench.measured == 0
    assert bench.order == [("bast", 1), ("fastapi", 1)]


def test_a_jobs_only_run_writes_jobs_and_no_rung_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "results.json"
    monkeypatch.setattr(run, "Bench", failing_bench(1))
    assert run.main(["--rungs", "6", "--runs", "1", "--jobs-only", "--job-concurrency", "1", "--out", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["results"] == {}
    assert list(data["jobs"]) == ["concurrency 1"]


def test_job_meta_records_the_chosen_concurrency_and_jobs_only() -> None:
    assert run.job_meta([1, 2], (1, 4), False) == {"job_concurrency": [1, 4], "jobs_only": False}
    meta = run.job_meta([6], (4,), True)
    assert meta["job_concurrency"] == [4] and meta["jobs_only"] is True
    assert meta["worker_commands"] == {"concurrency 4": run.worker_commands()["concurrency 4"]}


def test_every_rung_app_environment_names_the_protections_it_leaves_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # The ladder's apps run as deployed apps (no APP_ENV: production), with auth from rung 3 but no mail and no
    # rate_limits: each names in AUTH_PROTECTIONS_OFF exactly what it leaves off, and starts (17tnw2bv6un).
    from bast.auth.protections import check_protections
    from bast.auth.switch import AUTH_ACTIONS
    from bast.settings import Settings

    monkeypatch.delenv("APP_ENV", raising=False)
    for rung in common.RUNGS:
        env = run.Bench(1, 5, 64).app_env(rung)
        assert "APP_ENV" not in env, rung
        if "auth" not in common.FEATURES[rung]:
            assert "AUTH_PROTECTIONS_OFF" not in env, rung  # no sign-in, nothing to leave off
            continue
        assert env["AUTH_PROTECTIONS_OFF"] == "EMAIL_VERIFICATION,LOGIN_LOCKOUT_ATTEMPTS,SESSION_MAX_AGE", rung
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
        assert settings.app_env == "production"
        check_protections(settings, frozenset(AUTH_ACTIONS), frozenset(common.FEATURES[rung]))  # every action on


# --- the libraries: the exact versions of uv.lock

def _started(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What `Bench.start` runs inside the app container, one item per shell command, without Docker."""
    ran: list[str] = []

    def sh(*cmd: str, check: bool = True, timeout: float | None = None) -> str:
        if cmd[:2] == ("docker", "exec") and cmd[-3:-1] == ("sh", "-c"):
            ran.extend(part.strip() for part in cmd[-1].split("&&"))
        return "PONG"

    def ready(*_: object, **__: object) -> argparse.Namespace:
        return argparse.Namespace(returncode=0)

    monkeypatch.setattr(run, "sh", sh)
    monkeypatch.setattr("subprocess.run", ready)
    run.Bench(1, 1, 1).start()
    return ran


def test_the_bench_installs_only_what_the_lock_names_with_hashes(monkeypatch: pytest.MonkeyPatch) -> None:
    uv, export, libraries, bast = _started(monkeypatch)
    # --locked: a lock behind pyproject.toml stops the run. The libraries come without Bast, which has no hash.
    assert export.split() == ["uv", "export", "-q", "--locked", "--extra", "dev", "--no-emit-project", "-o", run.LOCKED]
    assert libraries.startswith("pip install ") and "--require-hashes" in libraries and libraries.endswith(f"-r {run.LOCKED}")
    # Nothing else may bring a library in: uv alone, by exact version, and Bast itself without its dependencies.
    assert uv.startswith("pip install ") and uv.endswith(f" uv=={run.UV_VERSION}")
    assert bast.startswith("pip install ") and bast.endswith(" --no-deps -e .")


def test_the_lock_export_is_not_written_into_the_checkout() -> None:
    assert Path(run.LOCKED).is_absolute() and not run.LOCKED.startswith("/work")  # else meta.commit reads "(dirty)"


def test_the_bench_reads_the_lock_with_the_uv_that_ci_uses() -> None:
    workflow = yaml.safe_load((run.ROOT / ".github" / "workflows" / "ci.yml").read_text())
    steps = [step for job in workflow["jobs"].values() for step in job.get("steps", [])]
    versions = {step["with"]["version"] for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@")}
    assert versions == {run.UV_VERSION}
