"""bench/ladder/run.py: the runner's pure parts (no Docker)."""

from datetime import UTC, datetime, timedelta

import pytest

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


def test_job_timeout_grows_with_the_jobs_expected() -> None:
    assert run.job_timeout(10_000) > run.job_timeout(2_000) >= 120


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


def test_parse_rungs_reaches_rung_6() -> None:
    assert run.parse_rungs("1-6") == [1, 2, 3, 4, 5, 6]
    assert run.parse_rungs("6") == [6]


def test_defaults_run_every_rung_with_ten_thousand_jobs() -> None:
    args = run.parser().parse_args([])
    assert args.rungs == list(common.RUNGS)
    assert args.jobs == 10_000


def test_constants() -> None:
    assert run.REDIS_IMAGE == "redis:7"
    assert run.REDIS_URL == "redis://redis:6379/0"
    assert run.JOB_CONCURRENCY == (1, 4)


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
