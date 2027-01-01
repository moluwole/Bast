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


@pytest.fixture(autouse=True)
def _as_deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The soak server runs as a deployed app would: no `APP_ENV` (production), so the opt-out of the sign-in
    protections it leaves off must be its own (17tnw2bv6un), not the suite's `APP_ENV=test`."""
    monkeypatch.delenv("APP_ENV", raising=False)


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

async def test_soak_stats_answer_the_broker_and_the_queues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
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

def _starved(kind: str) -> bool:
    """A client error a starved machine causes: a timeout opening or writing a socket, or the server's
    `connection_init` timeout. A timeout closing one (`remove`) is not: a server that stops answering closes.
    The client's own timeout is the 60 s `open_timeout`; it is allowed because a starved runner can stall a
    handshake that long, though the 4408 is the likelier of the two."""
    step = kind.split(": ", 1)[0]
    return (step != "remove" and kind.endswith(": TimeoutError")) or " received 4408 " in kind


def test_the_summary_names_each_client_error_kind() -> None:
    run = _clean_run()
    run.update(client_errors=2, client_error_kinds={"add: TimeoutError": 2})
    run["verdict"] = soak_monitor.verdict(run)
    run["meta"] = {"date": "2026-12-13T00:00:00+00:00", "commit": "abc", "machine": "test",
                   "server": "local Granian", "args": {"callers": 10}}
    assert "2, add: TimeoutError ×2; no" in soak_monitor.summary_markdown(run)


def test_only_timeouts_count_as_starvation() -> None:
    assert _starved("add: TimeoutError")
    assert _starved("add: ConnectionClosedError received 4408 sent 4408")
    assert not _starved("add: RuntimeError")
    assert not _starved("resubscribe: ConnectionClosedError received 1011 sent none")
    assert not _starved("add: OSError")
    assert not _starved("remove: TimeoutError")


def test_a_real_4408_close_counts_as_starvation() -> None:
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    closed = ConnectionClosedError(Close(4408, "connection_init timeout"), Close(4408, ""), rcvd_then_sent=True)
    assert _starved(f"add: {soak_monitor._client_error_kind(closed)}")  # pyright: ignore[reportPrivateUsage]


def test_a_client_error_is_named_by_its_class_and_close_codes() -> None:
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    assert soak_monitor._client_error_kind(TimeoutError()) == "TimeoutError"  # pyright: ignore[reportPrivateUsage]
    assert soak_monitor._client_error_kind(OSError("reset")) == "OSError"  # pyright: ignore[reportPrivateUsage]
    closed = ConnectionClosedError(Close(1011, "boom"), None)
    assert soak_monitor._client_error_kind(closed) == "ConnectionClosedError received 1011 sent none"  # pyright: ignore[reportPrivateUsage]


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
    assert run["crash"] is None
    # A starved runner (CI at twice its usual time) can time a socket out: the client's own timeout, or the
    # server's 5 s `connection_init` timeout (4408). Those are the load, not a bug, and two at most are allowed;
    # any other kind of client error fails, and is named.
    kinds = run["client_error_kinds"]
    assert sum(kinds.values()) == run["client_errors"]
    assert run["client_errors"] <= 2 and all(_starved(kind) for kind in kinds), kinds
    assert set(run["server_closes"]) <= {"4408"} and sum(run["server_closes"].values()) <= run["client_errors"]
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


# --- round 2: the verdict's edges -------------------------------------------------------------------------------

def _short_run(warmup: float) -> dict[str, Any]:
    run = _clean_run()
    run["seconds"], run["warmup"] = 1200, warmup
    run["samples"] = [s for s in run["samples"] if s["t"] <= 1200]
    for sample in run["samples"]:
        sample["rss_mib"] = 50.0 + sample["t"] / 300 * 50 if sample["t"] < 300 else 100.0  # settles at warm-up
    return run


def test_the_verdict_ignores_the_warm_up() -> None:
    verdict = soak_monitor.verdict(_short_run(warmup=300))
    assert verdict["series"]["rss_mib"]["flat"] is True
    assert verdict["series"]["rss_mib"]["points"] == 91
    assert verdict["controls"]["rss_change_after_warmup_mib"] == 0.0
    control = soak_monitor.verdict(_short_run(warmup=0))  # the same data, the climb in the window: it rises
    assert any(failure.startswith("rss_mib rises") for failure in control["failures"])


@pytest.mark.parametrize("key", sorted(soak_monitor.LATENCY))
@pytest.mark.parametrize(("rise", "flat"), [(0.14, True), (0.30, False)])
def test_a_latency_series_is_held_to_twenty_percent(key: str, rise: float, flat: bool) -> None:
    run = _clean_run()
    for sample in run["samples"]:
        sample[key] = 20.0 * (1 + rise * max(0.0, sample["t"] - 2100) / 1800)
    verdict = soak_monitor.verdict(run)
    assert verdict["series"][key]["flat"] is flat
    assert any(failure.startswith(f"{key} rises") for failure in verdict["failures"]) is not flat


def _rising_load(run: dict[str, Any], top: float = 6.0) -> None:
    for sample in run["samples"]:
        sample["load_1m"] = 2.0 + max(0.0, sample["t"] - 2100) / 1800 * (top - 2.0)


def test_latency_series_and_the_p99_failing_together_under_load_are_inconclusive() -> None:
    run = _clean_run()
    _latency_failure(run)
    for sample in run["samples"]:
        sample["latency_p99_ms"] = 20.0 * (1 + 0.5 * max(0.0, sample["t"] - 2100) / 1800)
    _rising_load(run)
    verdict = soak_monitor.verdict(run)
    assert len(verdict["failures"]) == 2
    assert verdict["outcome"] == "inconclusive"


def test_a_missing_p99_window_under_load_fails() -> None:
    run = _clean_run()
    run["p99_first_ms"] = None
    _rising_load(run)
    assert soak_monitor.verdict(run)["outcome"] == "fail"


@pytest.mark.parametrize(("path", "value"), [
    ("stale", 1), ("errors", 1), ("busy_503", 1000), ("achieved.publishes_per_s", 10.0), ("crash", "boom"),
])
def test_a_latency_failure_with_any_other_under_load_fails(path: str, value: Any) -> None:
    run = _clean_run()
    _latency_failure(run)
    _rising_load(run)
    _set(run, path, value)
    assert soak_monitor.verdict(run)["outcome"] == "fail"


@pytest.mark.parametrize(("top", "rose"), [(2.3, False), (2.5, True)])
def test_the_load_must_rise_by_a_fifth(top: float, rose: bool) -> None:
    run = _clean_run()
    _latency_failure(run)
    _rising_load(run, top)
    verdict = soak_monitor.verdict(run)
    assert verdict["load_rose"] is rose
    assert verdict["outcome"] == ("inconclusive" if rose else "fail")


def test_a_load_step_inside_the_tail_counts_by_the_fit() -> None:
    run = _clean_run()
    _latency_failure(run)
    for sample in run["samples"]:  # a step from 2 to 2.39 halfway through the tail: the fit rises by about 0.58,
        sample["load_1m"] = 2.39 if sample["t"] >= 3000 else 2.0  # but the last window's mean is under 1.2 x 2
    verdict = soak_monitor.verdict(run)
    assert verdict["controls"]["last"]["load_1m_mean"] == 2.39
    assert verdict["load_rose"] is True


def test_a_load_higher_only_in_the_last_window_counts_by_the_means() -> None:
    run = _clean_run()
    _latency_failure(run)
    for sample in run["samples"]:  # flat but for the last p99 window: the means differ
        sample["load_1m"] = 3.0 if sample["t"] >= 3300 else 2.0
    assert soak_monitor.verdict(run)["load_rose"] is True


def test_a_load_that_fell_after_the_warm_up_does_not_count() -> None:
    run = _clean_run()
    _latency_failure(run)
    for sample in run["samples"]:
        sample["load_1m"] = 6.0 if sample["t"] < 300 else 2.0
    verdict = soak_monitor.verdict(run)
    assert verdict["load_rose"] is False and verdict["outcome"] == "fail"


@pytest.mark.parametrize(("achieved", "passed"), [(19.0, True), (18.99, False)])
def test_the_achieved_rate_boundary(achieved: float, passed: bool) -> None:
    run = _clean_run()
    run["achieved"]["publishes_per_s"] = achieved
    assert soak_monitor.verdict(run)["passed"] is passed


@pytest.mark.parametrize(("share", "passed"), [(0.95, True), (0.949, False)])
def test_the_delivery_ratio_boundary(share: float, passed: bool) -> None:
    run = _clean_run()
    for sample in run["samples"]:
        sample["received"] = round(sample["t"] * 20 * 100 * share)
    assert soak_monitor.verdict(run)["passed"] is passed


@pytest.mark.parametrize(("busy", "passed"), [(1000, True), (1001, False)])
def test_the_503_boundary(busy: int, passed: bool) -> None:
    run = _clean_run()
    run["published"], run["busy_503"] = 1_000_000 - busy, busy  # 1,000 of 1,000,000 attempts: exactly 0.1%
    assert soak_monitor.verdict(run)["passed"] is passed


def test_a_run_without_a_rate_or_an_achieved_rate_skips_the_check() -> None:
    run = _clean_run()
    run["publish_rate"] = 0
    del run["achieved"]
    assert not [failure for failure in soak_monitor.verdict(run)["failures"] if "achieved" in failure]


def test_a_delivery_ratio_that_cannot_be_computed_fails() -> None:
    run = _clean_run()
    for sample in run["samples"]:
        del sample["published"]
    failures = soak_monitor.verdict(run)["failures"]
    assert failures == ["the delivery ratio could not be computed (no published, received or streams after warm-up)"]


def test_the_delivery_ratio_skips_the_warm_up_and_gaps_and_tolerates_churn() -> None:
    samples = [{"t": 0.0, "published": 0, "received": 0, "streams": 100},
               {"t": 10.0, "published": 200, "received": 0, "streams": 100},  # nothing arrived in the warm-up
               {"t": 20.0, "published": 400, "received": 20000, "streams": None},  # a gap: skipped
               {"t": 30.0, "published": 600, "received": 39800, "streams": 99}]
    assert soak_monitor.delivery_ratio(samples, warmup=10) == pytest.approx(39800 / (400 * 99), abs=1e-4)
    still = [{"t": 0.0, "published": 5, "received": 0, "streams": 100},
             {"t": 10.0, "published": 5, "received": 0, "streams": 100}]
    assert soak_monitor.delivery_ratio(still, warmup=0) is None
    wobbling = [{"t": 10.0 * i, "published": 200 * i, "received": 199 * 100 * i, "streams": 100 + (2 if i % 2 else -2)}
                for i in range(30)]
    assert soak_monitor.delivery_ratio(wobbling, warmup=0) == pytest.approx(0.995, abs=0.003)


def test_the_smallest_detectable_rise_includes_the_interval() -> None:
    run = _clean_run()
    for i, sample in enumerate(run["samples"]):
        sample["rss_mib"] = 100.0 + (20 if i % 2 else -20)  # macOS-like noise
    fit = soak_monitor.verdict(run)["series"]["rss_mib"]
    assert fit["bar"] == 5.0
    assert fit["detectable"] >= fit["bar"]


def test_more_real_log_lines() -> None:
    log = "\n".join([
        "Checking a realtime subscription ran past 5.0s",
        "Re-checking a realtime connection's caller ran past 5.0s",
        '[INFO] 127.0.0.1 - "GET /graphql HTTP/1.1" 101',
        "[INFO] forwarded past proxy",
    ])
    assert soak_monitor.log_problems(log) == ["Checking a realtime subscription ran past 5.0s",
                                              "Re-checking a realtime connection's caller ran past 5.0s"]


def test_an_inconclusive_run_is_labelled_so() -> None:
    run = _clean_run()
    _latency_failure(run)
    _rising_load(run)
    page = _rendered(run)
    assert "INCONCLUSIVE" in page
    assert "**INCONCLUSIVE**" in soak_monitor.summary_markdown(run)
    assert "Reading the p99 comparison" in page


def test_a_rendered_verdict_names_both_commits() -> None:
    run = _clean_run()
    page = _rendered(run)
    run["meta"] |= {"measurement_commit": "aaa111", "rendered_commit": "bbb222"}
    page = soak_monitor.render_html(run)
    assert "aaa111" in page and "bbb222" in page and "`" not in page.split("<main", 1)[1].split("</p>", 2)[1]


# --- round 2: the soak's own failure paths, against stand-ins (no server) -----------------------------------------

class _FakeWS:
    def __init__(self, fail_send: bool = False) -> None:
        self.fail_send = fail_send
        self.aborted = False
        self.closed = False
        self.transport = self
        self.sent: list[str] = []

    async def recv(self) -> str:
        await asyncio.Event().wait()  # nothing ever arrives
        return ""

    async def send(self, text: str) -> None:
        if self.fail_send:
            raise OSError("broken pipe")
        self.sent.append(text)

    async def close(self) -> None:
        self.closed = True

    def abort(self) -> None:
        self.aborted = True


def _stats(base: int) -> dict[str, Any]:
    keys = ("connections", "streams", "ready", "hub_keys", "hub_members", "inbox", "outbox_sum", "outbox_max",
            "pending_sum", "pending_max", "queue_depth", "tasks", "fds")
    return dict.fromkeys(keys, 0) | {"ready": base, "closes": {}}


async def _fake_soak(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, stats_fail_after: int | None = None,
    settle_fails: bool = False, open_fails_at: int | None = None, send_fails_at: int | None = None,
) -> tuple[dict[str, Any], list[_FakeWS]]:
    import httpx

    calls = {"soak": 0, "open": 0}
    opened: list[_FakeWS] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ticks":
            return httpx.Response(201, json={})
        if request.url.path == "/api/soak-stats":
            calls["soak"] += 1
            if stats_fail_after is not None and calls["soak"] > stats_fail_after:
                return httpx.Response(500)
            return httpx.Response(200, json=_stats(2))
        if request.url.path == "/api/bench-stats":  # wait_ready's first, then settle's
            calls["bench"] = calls.get("bench", 0) + 1
            return httpx.Response(500) if settle_fails and calls["bench"] > 1 else httpx.Response(200, json=_stats(2))
        return httpx.Response(404)

    async def fake_open(url: str, token: str | None = None) -> _FakeWS:
        calls["open"] += 1
        if calls["open"] == open_fails_at:
            raise OSError("connection refused")
        ws = _FakeWS(fail_send=calls["open"] == send_fails_at)
        opened.append(ws)
        return ws

    monkeypatch.setattr(soak_monitor, "_open", fake_open)
    def usage(pid: int) -> tuple[int, float]:
        return 102400, 1.0

    monkeypatch.setattr(soak_monitor, "_usage", usage)
    log = tmp_path / "server.log"
    log.write_text("[INFO] Started worker-1\n")
    target = soak_monitor.SoakServer("ws://127.0.0.1:1/graphql", 1, [], log)
    async with asyncio.timeout(60):
        run = await soak_monitor.soak(target, seconds=2.5, warmup=0.5, span=0.5, base=2, churn=1, rate=10,
                                      sample_every=0.5, transport=httpx.MockTransport(handler))
    return run, opened


async def test_a_soak_whose_sampling_fails_still_reports(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run, _ = await _fake_soak(monkeypatch, tmp_path, stats_fail_after=3)  # the baseline, then two samples
    assert run["crash"] is not None and run["crash"].startswith("sampling failed")
    assert len(run["samples"]) == 2
    verdict = soak_monitor.verdict(run)
    assert verdict["outcome"] == "fail"
    assert any("ended early" in failure for failure in verdict["failures"])


async def test_a_soak_whose_settle_fails_reports_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run, _ = await _fake_soak(monkeypatch, tmp_path, settle_fails=True)
    assert set(run["after"]) == {"unavailable"}
    assert any("could not be read" in failure for failure in soak_monitor.verdict(run)["failures"])


async def test_a_socket_that_cannot_open_is_counted_and_the_soak_goes_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    run, _ = await _fake_soak(monkeypatch, tmp_path, open_fails_at=3)  # the first churn's new socket
    assert run["client_errors"] == 1
    assert run["crash"] is None
    assert run["elapsed_s"] >= 2.5


async def test_a_subscribe_that_cannot_be_sent_leaves_no_socket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    run, opened = await _fake_soak(monkeypatch, tmp_path, send_fails_at=3)
    assert run["client_errors"] == 1
    failed = opened[2]
    assert failed.aborted and not failed.sent
    assert run["crash"] is None


# --- round 3 ------------------------------------------------------------------------------------------------------

def test_without_the_server_cpu_a_latency_failure_is_never_excused() -> None:
    run = _clean_run()
    _latency_failure(run)
    _rising_load(run)
    for sample in run["samples"]:
        sample["cpu_s"] = None
    verdict = soak_monitor.verdict(run)
    assert verdict["load_rose"] is False and verdict["outcome"] == "fail"


@pytest.mark.parametrize(("more", "outcome"), [(0.15, "inconclusive"), (0.25, "fail")])
def test_the_server_cpu_may_rise_by_a_fifth(more: float, outcome: str) -> None:
    run = _clean_run()
    _latency_failure(run)
    _rising_load(run)
    for sample in run["samples"]:
        sample["cpu_s"] = sample["t"] * 0.4 + max(0.0, sample["t"] - 3300) * 0.4 * more
    assert soak_monitor.verdict(run)["outcome"] == outcome


@pytest.mark.parametrize(("flag", "named"), [(["--measured-at", "abc1234"], "abc1234"), ([], "def5678")])
def test_render_names_the_measurement_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: list[str], named: str,
) -> None:
    import json
    import sys

    run = _clean_run()
    run["meta"] = {"date": "2026-12-13T00:00:00+00:00", "commit": "def5678", "machine": "test",
                   "server": "local Granian", "args": {"callers": 10}}
    (tmp_path / "results.json").write_text(json.dumps(run))
    monkeypatch.setattr(sys, "argv", ["soak_monitor", "--render", str(tmp_path), *flag])
    soak_monitor.main()
    page = (tmp_path / "report.html").read_text()
    assert f"<code>{named}</code>" in page
    assert soak_monitor._commit()  # pyright: ignore[reportPrivateUsage]
    assert (tmp_path / "summary.md").exists() and len(list((tmp_path / "charts").glob("*.svg"))) == len(soak_monitor.CHARTS)


def test_server_cores_are_the_cpu_a_second_between_samples() -> None:
    samples: list[dict[str, Any]] = [{"t": 0.0, "cpu_s": 1.0}, {"t": 10.0, "cpu_s": 5.0}, {"t": 20.0, "cpu_s": None},
                                     {"t": 30.0, "cpu_s": 9.0}]
    soak_monitor.with_cores(samples)
    assert [s["server_cores"] for s in samples] == [None, 0.4, None, None]
