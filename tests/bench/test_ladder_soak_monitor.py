"""bench/ladder/soak_monitor.py: the long soak's verdict (flat series, p99 held, no errors), its pooled windows,
the server's soak stats in process, and a few seconds of the real soak against a local server, sampling every
metric the ticket names."""

import asyncio
import copy
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("granian")
pytest.importorskip("websockets")

from bench.ladder import soak_monitor  # noqa: E402
from bench.ladder.subscriptions import FD_SLACK, TASK_SLACK, trend  # noqa: E402


def _flat(n: int = 180, value: float = 100.0) -> list[tuple[float, float]]:
    return [(600.0 + 10 * i, value + (1 if i % 2 else -1)) for i in range(n)]


# --- rising: a trend only when significant and material ---------------------------------------------------------

def test_a_flat_noisy_series_has_no_upward_trend() -> None:
    assert soak_monitor.rising(_flat(), floor=1.0) is None


def test_a_steady_climb_is_an_upward_trend() -> None:
    climbing = [(600.0 + 10 * i, 100.0 + 0.05 * i) for i in range(180)]  # +9 over 30 minutes, 9% of the mean
    found = soak_monitor.rising(climbing, floor=1.0)
    assert found is not None
    assert found["rise_over_window"] == pytest.approx(8.95, abs=0.1)


def test_a_rising_slope_with_a_wide_interval_is_not_significant() -> None:
    # a positive fit (+25 over the window: past the floor and 5% of the mean) under noise of +-60: the 95%
    # interval reaches below 0, so the significance gate alone turns it away
    noise = [60, -60, -60, 60, 60, -60]
    noisy = [(10.0 * i, 100.0 + noise[i % 6] + i) for i in range(30)]
    fitted, error = trend(noisy)
    assert fitted * 290 > max(1.0, 0.05 * 115)
    assert fitted - soak_monitor.t_975(28) * error <= 0
    assert soak_monitor.rising(noisy, floor=1.0) is None
    clean = [(10.0 * i, 100.0 + i) for i in range(30)]  # the same drift without the noise
    assert soak_monitor.rising(clean, floor=1.0) is not None


def test_a_rise_under_five_percent_of_the_mean_is_not_material() -> None:
    def series(rise: float) -> list[tuple[float, float]]:
        return [(10.0 * i, 1000.0 + rise * i / 179 + (0.01 if i % 2 else -0.01)) for i in range(180)]

    assert soak_monitor.rising(series(20.0), floor=5.0) is None  # 2% of the mean, past the floor
    assert soak_monitor.rising(series(60.0), floor=5.0) is not None  # 6%


def test_a_rise_under_the_floor_is_not_material() -> None:
    rising_by_3 = [(10.0 * i, 10.0 + 3 * i / 179) for i in range(180)]  # 30% of the mean
    assert soak_monitor.rising(rising_by_3, floor=5.0) is None
    assert soak_monitor.rising(rising_by_3, floor=1.0) is not None


def test_a_falling_series_is_not_a_trend() -> None:
    falling = [(600.0 + 10 * i, 200.0 - 0.5 * i) for i in range(180)]
    assert soak_monitor.rising(falling, floor=1.0) is None


def test_an_all_zero_series_is_flat() -> None:
    assert soak_monitor.rising([(600.0 + 10 * i, 0.0) for i in range(180)], floor=0.5) is None


def test_two_points_are_too_few_for_a_trend() -> None:
    assert soak_monitor.rising([(0.0, 0.0), (10.0, 100.0)], floor=1.0) is None


# --- tail and the p99 windows -----------------------------------------------------------------------------------

def test_the_last_window_is_the_last_thirty_minutes() -> None:
    samples = [{"t": float(t), "x": t} for t in range(0, 3901, 10)] + [{"t": 2099.9, "x": -1}]
    tail = soak_monitor.tail(samples, "x", seconds=3900, window=1800)
    assert tail[0] == (2100.0, 2100)
    assert tail[-1] == (3900.0, 3900)
    assert (2099.9, -1) not in tail
    assert soak_monitor.tail(samples, "x", seconds=3900, window=60)[0] == (3840.0, 3840)


def test_a_sample_without_the_value_is_left_out_of_the_tail() -> None:
    samples = [{"t": 2000.0, "x": None}, {"t": 3000.0, "x": 1}, {"t": 3100.0, "x": 2}]
    assert soak_monitor.tail(samples, "x", seconds=3900, window=1800) == [(3000.0, 1), (3100.0, 2)]
    assert soak_monitor.tail([{"t": 3000.0, "x": None}], "x", seconds=3900) == []


def test_the_windows_pool_the_deliveries_of_their_span() -> None:
    windows = soak_monitor.Windows(seconds=3900, warmup=300, span=600)
    assert windows.first == [] and windows.last == []
    windows.add(299.99, 1.0)  # warm-up: neither window
    windows.add(300.0, 0.010)
    windows.add(899.9, 0.020)
    windows.add(900.0, 9.0)  # past the first window
    windows.add(3299.99, 9.0)  # before the last
    windows.add(3300.0, 0.030)
    windows.add(3900.0, 0.040)
    assert windows.first == [0.010, 0.020]
    assert windows.last == [0.030, 0.040]


def test_windows_of_a_short_run_may_overlap() -> None:
    windows = soak_monitor.Windows(seconds=1000, warmup=300, span=600)
    windows.add(500.0, 0.5)
    assert windows.first == [0.5] and windows.last == [0.5]


@pytest.mark.parametrize("first", [0.07, 3.3, 7.3, 13.7, 20.0, 41.9, 0.03, 0.13])
def test_p99_at_exactly_twenty_percent_more_passes(first: float) -> None:
    # both p99s are rounded to hundredths of a millisecond: a ratio of exactly 1.2 there must pass, whatever
    # binary floating point makes of first * 1.2
    assert soak_monitor.p99_held(first=first, last=round(first * 1.2, 2)) is True
    assert soak_monitor.p99_held(first=first, last=round(first * 1.2, 2) + 0.01) is False


def test_p99_within_twenty_percent_passes_and_above_fails() -> None:
    assert soak_monitor.p99_held(first=10.0, last=12.0) is True
    assert soak_monitor.p99_held(first=10.0, last=12.01) is False
    assert soak_monitor.p99_held(first=10.0, last=5.0) is True  # better is within


def test_p99_without_deliveries_in_a_window_fails() -> None:
    assert soak_monitor.p99_held(first=None, last=10.0) is False
    assert soak_monitor.p99_held(first=10.0, last=None) is False


def test_a_zero_first_p99_only_holds_a_zero_last() -> None:
    assert soak_monitor.p99_held(first=0.0, last=0.0) is True
    assert soak_monitor.p99_held(first=0.0, last=0.01) is False


# --- the verdict ------------------------------------------------------------------------------------------------

def _clean_run() -> dict[str, Any]:
    samples = [{"t": float(t), "rss_mib": 100.0, "connections": 100, "streams": 100, "ready": 100,
                "hub_members": 100, "hub_keys": 11, "queue_depth": 0, "pending_max": 0, "outbox_max": 0,
                "tasks": 400, "fds": 130, "latency_p50_ms": 5.0, "latency_p99_ms": 20.0, "load_1m": 2.0,
                "cpu_s": t * 0.4, "published": t * 20, "received": t * 20 * 100}
               for t in range(0, 3901, 10)]
    return {"seconds": 3900, "warmup": 300, "span": 600, "base": 100, "churn_per_s": 5, "publish_rate": 20,
            "sample_every": 10, "samples": samples, "p99_first_ms": 20.0, "p99_last_ms": 21.0,
            "p50_first_ms": 5.0, "p50_last_ms": 5.0, "published": 78000, "busy_503": 0, "stale": 0,
            "client_errors": 0, "crash": None,
            "achieved": {"publishes_per_s": 20.0, "replaced_per_s": 5.0, "resubscribed_per_s": 5.0},
            "opened": 19600, "closed": 19500, "aborted": 11700, "died_subscribing": 3900, "received": 7_800_000,
            "latency_count": 7_800_000, "first_window_deliveries": 1_200_000, "last_window_deliveries": 1_200_000,
            "rss_mib_before": 90.0, "rss_mib_after": 100.0,
            "errors": 0, "unexpected_closes": 0, "publish_errors": 0, "server_closes": {}, "log_problems": [],
            "after": {"connections": 0, "streams": 0, "hub_keys": 0, "tasks_over_baseline": TASK_SLACK,
                      "fds_over_baseline": FD_SLACK}}


def test_a_clean_run_passes() -> None:
    verdict = soak_monitor.verdict(_clean_run())
    assert verdict["failures"] == []
    assert verdict["passed"] is True
    assert verdict["series"].keys() == soak_monitor.SERIES.keys()
    assert verdict["p99"] == {"first_ms": 20.0, "last_ms": 21.0, "ratio": 1.05}
    assert verdict["outcome"] == "pass"
    assert verdict["controls"]["delivery_ratio"] == 1.0
    assert verdict["controls"]["first"]["server_cores"] == pytest.approx(0.4)
    assert verdict["controls"]["rss_change_after_warmup_mib"] == 0.0


def _set(run: dict[str, Any], path: str, value: Any) -> None:
    *parents, key = path.split(".")
    target = run
    for parent in parents:
        target = target[parent]
    target[key] = value


@pytest.mark.parametrize(("path", "value", "named"), [
    ("errors", 1, "1 errors"),
    ("unexpected_closes", 1, "1 unexpected closes"),
    ("publish_errors", 1, "1 publish errors"),
    ("server_closes", {"1011": 1}, "1011"),
    ("log_problems", ["Traceback (most recent call last):"], "server log: Traceback"),
    ("after.connections", 1, "left behind"),
    ("after.streams", 1, "left behind"),
    ("after.hub_keys", 1, "left behind"),
    ("after.tasks_over_baseline", TASK_SLACK + 1, "left behind"),
    ("after.fds_over_baseline", FD_SLACK + 1, "left behind"),
    ("p99_first_ms", None, "p99"),
    ("p99_last_ms", None, "p99"),
    ("p99_last_ms", 24.01, "p99"),
    ("stale", 1, "later than 120 s"),
    ("busy_503", 79, "answered 503"),
    ("achieved.publishes_per_s", 18.9, "publishes achieved"),
    ("client_errors", 1, "client errors"),
    ("crash", "a soak worker stopped early: boom", "ended early"),
    ("after", {"unavailable": "ConnectError()"}, "could not be read"),
])
def test_each_failure_alone_fails_the_run_once(path: str, value: Any, named: str) -> None:
    run = _clean_run()
    _set(run, path, value)
    verdict = soak_monitor.verdict(run)
    assert verdict["passed"] is False
    assert len(verdict["failures"]) == 1, verdict["failures"]
    assert named in verdict["failures"][0]


def test_busy_503s_up_to_a_tenth_of_a_percent_pass() -> None:
    run = _clean_run()
    run["busy_503"] = 78  # 78 of 78,078 attempts: under 0.1%
    assert soak_monitor.verdict(run)["passed"] is True


def test_lost_deliveries_fail_the_run() -> None:
    run = _clean_run()
    for sample in run["samples"]:
        sample["received"] = int(sample["t"] * 20 * 90)  # 90 of the 100 subscriptions' deliveries
    verdict = soak_monitor.verdict(run)
    assert verdict["controls"]["delivery_ratio"] == pytest.approx(0.9)
    assert verdict["failures"] == ["deliveries after warm-up were 90.0% of those expected (at least 95%)"]


def test_the_delivery_ratio_counts_each_interval_by_its_subscriptions() -> None:
    samples = [{"t": 0.0, "published": 0, "received": 0, "streams": 10},
               {"t": 10.0, "published": 100, "received": 1000, "streams": 10},
               {"t": 20.0, "published": 200, "received": 2500, "streams": 20}]
    assert soak_monitor.delivery_ratio(samples, warmup=0) == pytest.approx(2500 / 3000, abs=1e-4)
    assert soak_monitor.delivery_ratio(samples[:1], warmup=0) is None


def _latency_failure(run: dict[str, Any]) -> None:
    run["p99_last_ms"] = 30.0


def test_a_latency_failure_under_a_rising_load_is_inconclusive() -> None:
    run = _clean_run()
    _latency_failure(run)
    for sample in run["samples"]:
        sample["load_1m"] = 2.0 + max(0.0, sample["t"] - 2100) / 1800 * 4  # 2 to 6 over the last 30 minutes
    verdict = soak_monitor.verdict(run)
    assert verdict["load_rose"] is True
    assert verdict["outcome"] == "inconclusive" and verdict["passed"] is False


def test_a_load_the_server_itself_raised_excuses_nothing() -> None:
    run = _clean_run()
    _latency_failure(run)
    for sample in run["samples"]:
        sample["load_1m"] = 2.0 + max(0.0, sample["t"] - 2100) / 1800 * 4
        late = max(0.0, sample["t"] - 3300)  # the server burns twice the CPU in the last window
        sample["cpu_s"] = sample["t"] * 0.4 + late * 0.4
    verdict = soak_monitor.verdict(run)
    assert verdict["load_rose"] is False and verdict["outcome"] == "fail"


def test_a_latency_failure_under_a_steady_load_fails() -> None:
    run = _clean_run()
    _latency_failure(run)
    verdict = soak_monitor.verdict(run)
    assert verdict["load_rose"] is False and verdict["outcome"] == "fail"


def test_a_leak_under_a_rising_load_still_fails() -> None:
    run = _clean_run()
    _latency_failure(run)
    run["after"]["streams"] = 1
    for sample in run["samples"]:
        sample["load_1m"] = 2.0 + max(0.0, sample["t"] - 2100) / 1800 * 4
    assert soak_monitor.verdict(run)["outcome"] == "fail"


def test_a_latency_series_may_rise_up_to_twenty_percent() -> None:
    run = _clean_run()
    for sample in run["samples"]:
        sample["latency_p99_ms"] = 20.0 + max(0.0, sample["t"] - 2100) / 1800 * 3  # +3 ms on about 21.5: 14%
    assert soak_monitor.verdict(run)["series"]["latency_p99_ms"]["flat"] is True


def test_the_flat_window_never_reaches_into_the_warm_up() -> None:
    samples = [{"t": float(t), "x": t} for t in range(0, 1201, 10)]
    assert soak_monitor.tail(samples, "x", seconds=1200, warmup=300)[0] == (300.0, 300)


def test_a_last_p99_of_exactly_twenty_percent_more_passes() -> None:
    run = _clean_run()
    run["p99_last_ms"] = 24.0
    verdict = soak_monitor.verdict(run)
    assert verdict["passed"] is True
    assert verdict["p99"]["ratio"] == 1.2


@pytest.mark.parametrize("key", list(soak_monitor.SERIES))
def test_a_series_rising_in_the_last_thirty_minutes_fails(key: str) -> None:
    run = _clean_run()
    for sample in run["samples"]:
        if sample["t"] >= 2100:  # flat until the last 30 minutes, then a steady climb
            sample[key] = sample[key] + 20 + (sample["t"] - 2100) / 1800 * 100
    verdict = soak_monitor.verdict(run)
    assert [failure for failure in verdict["failures"] if failure.startswith(f"{key} rises")]
    assert verdict["series"][key]["flat"] is False


def test_a_step_before_the_last_thirty_minutes_and_a_fall_pass() -> None:
    run = _clean_run()
    for sample in run["samples"]:
        sample["rss_mib"] = 200.0 if sample["t"] < 1500 else 150.0  # settles after warm-up
        sample["tasks"] = 600 - sample["t"] / 3900 * 100  # falls throughout
    assert soak_monitor.verdict(run)["passed"] is True


@pytest.mark.parametrize("key", list(soak_monitor.SERIES))
def test_a_series_with_too_few_samples_fails(key: str) -> None:
    run = _clean_run()
    kept = [s for s in run["samples"] if s["t"] >= 2100][:2]
    for sample in run["samples"]:
        if sample not in kept:
            sample[key] = None
    failures = soak_monitor.verdict(run)["failures"]
    assert [failure for failure in failures if failure.startswith(f"{key}: 2 samples") and "too few" in failure]
    run3 = copy.deepcopy(run)
    third = next(s for s in run3["samples"] if s["t"] >= 2100 and s[key] is None)
    third[key] = run3["samples"][0].get(key) or 1
    assert not [failure for failure in soak_monitor.verdict(run3)["failures"] if "too few" in failure]


def test_a_run_with_no_samples_fails_every_series() -> None:
    run = _clean_run()
    run["samples"] = []
    failures = soak_monitor.verdict(run)["failures"]
    assert len([failure for failure in failures if "too few" in failure]) == len(soak_monitor.SERIES)


# --- the server's log -------------------------------------------------------------------------------------------

def test_problems_are_read_from_the_server_log() -> None:
    # Bast's warnings reach the log bare (Python's last-resort handler); Granian's own lines carry a level
    log = "\n".join([
        "[INFO] Started worker-1",
        "Realtime delivery is 300 publications behind: 4 were dropped",
        "[ERROR] Application callable raised an exception",
        "  Traceback (most recent call last):  ",
        "RuntimeError: Exception in ASGI application",
        "A GraphQL subscription event ran past 5.0s: the subscription was ended",
        "Realtime: a GraphQL batch of 300 messages was cut to 256",
        "[CRITICAL] worker died",
        "[INFO] Stopping",
    ])
    problems = soak_monitor.log_problems(log)
    assert problems == [
        "Realtime delivery is 300 publications behind: 4 were dropped",
        "[ERROR] Application callable raised an exception", "Traceback (most recent call last):",
        "RuntimeError: Exception in ASGI application",
        "A GraphQL subscription event ran past 5.0s: the subscription was ended",
        "Realtime: a GraphQL batch of 300 messages was cut to 256", "[CRITICAL] worker died",
    ]


def test_benign_log_lines_are_not_problems() -> None:
    log = "\n".join([
        "[INFO] request done errors=0",
        "[INFO] ERROR_RATE 0.0",
        '127.0.0.1 "GET /api/errors HTTP/1.1" 200',
        "[INFO] ERRORS: none",
        "",
    ])
    assert soak_monitor.log_problems(log) == []
    assert soak_monitor.log_problems("") == []


# --- the server's stats, in process -----------------------------------------------------------------------------

async def test_soak_stats_answer_the_broker_and_the_queues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.testing import TestClient
    from bast.testing.database import create_tables
    from bench.ladder import soak_app

    monkeypatch.setenv("APP_KEY", "bench-subscriptions-key-at-least-32-bytes-long")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/soak.db")
    monkeypatch.setenv("REALTIME_BROKER", "memory")
    app = soak_app.create_app()
    async with TestClient(app) as client:
        await create_tables(app.database.engine)
        empty = (await client.rest.post("/api/soak-stats", json={})).json()
        assert {key: empty[key] for key in ("connections", "streams", "hub_keys", "hub_members", "inbox",
                                            "outbox_sum", "outbox_max", "pending_sum", "pending_max",
                                            "queue_depth")} == dict.fromkeys(
            ("connections", "streams", "hub_keys", "hub_members", "inbox", "outbox_sum", "outbox_max",
             "pending_sum", "pending_max", "queue_depth"), 0)
        assert {"closes", "tasks", "fds", "ready", "send_queue"} <= empty.keys()
        async with client.subscribe("subscription { tickCreated { id n } }"):
            async with asyncio.timeout(10):
                while True:
                    held = (await client.rest.post("/api/soak-stats", json={})).json()
                    if held["ready"] == 1:
                        break
                    await asyncio.sleep(0.02)
            assert held["connections"] == 1 and held["streams"] == 1
            assert held["hub_keys"] >= 1 and held["hub_members"] >= 1
            assert held["queue_depth"] == held["inbox"] + held["outbox_sum"] + held["pending_sum"]


# --- the real soak, briefly -------------------------------------------------------------------------------------

async def test_a_short_soak_samples_every_metric_and_passes_its_checks() -> None:
    async with asyncio.timeout(120):
        async with soak_monitor.server(callers=2) as server:
            run = await soak_monitor.soak(server, seconds=6, warmup=2, span=2, base=6, churn=2, rate=20,
                                          sample_every=1)
    for sample in run["samples"]:
        for key in (*soak_monitor.SERIES, "inbox", "outbox_sum", "pending_sum", "cpu_s", "deliveries",
                    "server_closes", "load_1m"):
            assert sample.get(key) is not None or key.startswith("latency_"), (key, sample)
        assert 6 - 2 <= sample["connections"] <= 6 + 2 + 1  # mid-churn: up to `churn` out or in, one dying
    assert any(sample["hub_members"] >= 1 for sample in run["samples"])
    assert soak_monitor.verdict(run)["series"].keys() == soak_monitor.SERIES.keys()
    assert run["received"] > 0 and run["latency_count"] == run["received"]
    assert run["p99_first_ms"] is not None and run["p99_first_ms"] > 0
    assert run["p99_last_ms"] is not None and run["p99_last_ms"] > 0
    assert run["opened"] > 6 and run["resubscribed"] > 0 and run["aborted"] > 0
    assert run["errors"] == 0 and run["unexpected_closes"] == 0 and run["publish_errors"] == 0
    assert run["server_closes"] == {}
    assert run["log_problems"] == []
    assert {key: run["after"][key] for key in ("connections", "streams", "hub_keys")} == {
        "connections": 0, "streams": 0, "hub_keys": 0
    }


# --- the page ---------------------------------------------------------------------------------------------------

def _rendered(run: dict[str, Any]) -> str:
    run["verdict"] = soak_monitor.verdict(run)
    run["meta"] = {"date": "2026-12-13T00:00:00+00:00", "commit": "abc", "machine": "test",
                   "server": "local Granian", "args": {"callers": 10}}
    return soak_monitor.render_html(run)


def test_the_charts_page_has_one_chart_a_metric() -> None:
    page = _rendered(_clean_run())
    assert page.startswith("<!DOCTYPE html>")
    for chart in soak_monitor.CHARTS:
        assert chart.title in page
    assert page.count("<svg") == len(soak_monitor.CHARTS)
    assert "PASS" in page
    for caveat in ("memory broker", "event loop", "about 20 s"):
        assert caveat in page


def test_the_page_shows_a_failure_escaped_and_survives_gaps() -> None:
    run = _clean_run()
    run["log_problems"] = ["<script>x</script> ERROR"]
    for sample in run["samples"][::7]:
        sample["latency_p99_ms"] = None  # an interval without a delivery
    page = _rendered(run)
    assert "FAIL" in page
    assert "&lt;script&gt;x&lt;/script&gt; ERROR" in page
    assert "<script>x</script>" not in page
