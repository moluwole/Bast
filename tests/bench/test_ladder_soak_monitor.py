"""bench/ladder/soak_monitor.py: the long soak's verdict (flat series, p99 held, no errors), its pooled windows,
and a few seconds of the real soak against a local server, sampling every metric the ticket names."""

from typing import Any

import pytest

from bench.ladder import soak_monitor

pytest.importorskip("granian")
pytest.importorskip("websockets")


def _flat(n: int = 180, value: float = 100.0) -> list[tuple[float, float]]:
    return [(600.0 + 10 * i, value + (1 if i % 2 else -1)) for i in range(n)]


def test_a_flat_noisy_series_has_no_upward_trend() -> None:
    assert soak_monitor.rising(_flat(), floor=1.0) is None


def test_a_steady_climb_is_an_upward_trend() -> None:
    climbing = [(600.0 + 10 * i, 100.0 + 0.05 * i) for i in range(180)]  # +9 over 30 minutes, 9% of the mean
    found = soak_monitor.rising(climbing, floor=1.0)
    assert found is not None
    assert found["rise_over_window"] == pytest.approx(8.95, abs=0.1)


def test_a_significant_but_immaterial_slope_is_not_a_trend() -> None:
    # a tiny, perfectly steady rise: significant, but 0.18 over 30 minutes is under the floor and 5% of 100
    tiny = [(600.0 + 10 * i, 100.0 + 0.001 * i) for i in range(180)]
    assert soak_monitor.rising(tiny, floor=1.0) is None


def test_a_large_but_noisy_slope_is_not_significant() -> None:
    noisy = [(600.0 + 10 * i, 100.0 + (60 if i % 3 == 0 else -30) + 0.01 * i) for i in range(30)]
    assert soak_monitor.rising(noisy, floor=1.0) is None


def test_a_falling_series_is_not_a_trend() -> None:
    falling = [(600.0 + 10 * i, 200.0 - 0.5 * i) for i in range(180)]
    assert soak_monitor.rising(falling, floor=1.0) is None


def test_an_all_zero_series_is_flat() -> None:
    assert soak_monitor.rising([(600.0 + 10 * i, 0.0) for i in range(180)], floor=0.5) is None


def test_the_last_window_is_the_last_thirty_minutes() -> None:
    samples = [{"t": float(t), "x": t} for t in range(0, 3901, 10)]
    tail = soak_monitor.tail(samples, "x", seconds=3900, window=1800)
    assert tail[0] == (2100.0, 2100)
    assert tail[-1] == (3900.0, 3900)


def test_a_sample_without_the_value_is_left_out_of_the_tail() -> None:
    samples = [{"t": 2000.0, "x": None}, {"t": 3000.0, "x": 1}, {"t": 3100.0, "x": 2}]
    assert soak_monitor.tail(samples, "x", seconds=3900, window=1800) == [(3000.0, 1), (3100.0, 2)]


def test_p99_within_twenty_percent_passes_and_above_fails() -> None:
    assert soak_monitor.p99_held(first=10.0, last=12.0) is True
    assert soak_monitor.p99_held(first=10.0, last=12.01) is False
    assert soak_monitor.p99_held(first=10.0, last=5.0) is True  # better is within


def test_p99_without_deliveries_in_a_window_fails() -> None:
    assert soak_monitor.p99_held(first=None, last=10.0) is False
    assert soak_monitor.p99_held(first=10.0, last=None) is False


def test_the_windows_pool_the_deliveries_of_their_span() -> None:
    windows = soak_monitor.Windows(seconds=3900, warmup=300, span=600)
    windows.add(299.0, 1.0)  # warm-up: neither window
    windows.add(300.0, 0.010)
    windows.add(899.9, 0.020)
    windows.add(900.0, 9.0)  # past the first window
    windows.add(3300.0, 0.030)
    windows.add(3900.0, 0.040)
    assert windows.first == [0.010, 0.020]
    assert windows.last == [0.030, 0.040]


def _clean_run() -> dict[str, Any]:
    samples = [{"t": float(t), "rss_mib": 100.0, "connections": 100, "streams": 100, "ready": 100,
                "hub_members": 100, "hub_keys": 11, "queue_depth": 0, "pending_max": 0, "outbox_max": 0,
                "tasks": 400, "fds": 130, "latency_p50_ms": 5.0, "latency_p99_ms": 20.0, "load_1m": 2.0}
               for t in range(0, 3901, 10)]
    return {"seconds": 3900, "warmup": 300, "span": 600, "base": 100, "churn_per_s": 5, "publish_rate": 20,
            "sample_every": 10, "samples": samples, "p99_first_ms": 20.0, "p99_last_ms": 21.0,
            "errors": 0, "unexpected_closes": 0, "publish_errors": 0, "server_closes": {}, "log_problems": [],
            "after": {"connections": 0, "streams": 0, "hub_keys": 0, "tasks_over_baseline": 0,
                      "fds_over_baseline": 0}}


def test_a_clean_run_passes() -> None:
    verdict = soak_monitor.verdict(_clean_run())
    assert verdict["failures"] == []
    assert verdict["passed"] is True
    assert set(verdict["series"]) >= {"rss_mib", "connections", "streams", "hub_members", "queue_depth"}


def test_a_series_with_too_few_samples_fails() -> None:
    run = _clean_run()
    for sample in run["samples"]:
        sample["rss_mib"] = None
    assert any("rss_mib" in failure and "too few" in failure for failure in soak_monitor.verdict(run)["failures"])


def test_each_kind_of_failure_is_named() -> None:
    run = _clean_run()
    for i, sample in enumerate(run["samples"]):
        sample["rss_mib"] = 100.0 + 0.1 * i  # +18 MiB over the last 30 minutes
    run["p99_last_ms"] = 30.0
    run["errors"] = 2
    run["server_closes"] = {"1013": 1}
    run["log_problems"] = ["ERROR something"]
    run["after"]["hub_keys"] = 3
    failures = soak_monitor.verdict(run)["failures"]
    assert any("rss_mib" in failure for failure in failures)
    assert any("p99" in failure for failure in failures)
    assert any("errors" in failure for failure in failures)
    assert any("1013" in failure for failure in failures)
    assert any("ERROR something" in failure for failure in failures)
    assert any("left behind" in failure for failure in failures)
    assert soak_monitor.verdict(run)["passed"] is False


def test_problems_are_read_from_the_server_log() -> None:
    log = "\n".join([
        "[INFO] Started worker-1",
        "Realtime delivery is 300 publications behind: 4 were dropped",
        "ERROR:bast:boom",
        "Traceback (most recent call last):",
        "[INFO] Stopping",
    ])
    problems = soak_monitor.log_problems(log)
    assert len(problems) == 3
    assert problems[0].startswith("Realtime delivery")


async def test_a_short_soak_samples_every_metric_and_passes_its_checks() -> None:
    async with soak_monitor.server(callers=2) as server:
        run = await soak_monitor.soak(server, seconds=6, warmup=2, span=2, base=6, churn=2, rate=10,
                                      sample_every=1)
    sample = run["samples"][-1]
    for key in ("rss_mib", "connections", "streams", "hub_keys", "hub_members", "inbox", "outbox_sum",
                "outbox_max", "pending_sum", "pending_max", "queue_depth", "latency_p50_ms", "latency_p99_ms",
                "deliveries", "load_1m"):
        assert key in sample, key
    assert sample["connections"] == 6 and sample["hub_members"] >= 1
    assert run["received"] > 0 and run["latency_count"] == run["received"]
    assert run["p99_first_ms"] is not None and run["p99_last_ms"] is not None
    assert run["opened"] > 6 and run["resubscribed"] > 0 and run["aborted"] > 0
    assert run["errors"] == 0 and run["unexpected_closes"] == 0 and run["publish_errors"] == 0
    assert run["server_closes"] == {}
    assert run["log_problems"] == []
    assert {key: run["after"][key] for key in ("connections", "streams", "hub_keys")} == {
        "connections": 0, "streams": 0, "hub_keys": 0
    }


def test_the_charts_page_has_one_chart_a_metric() -> None:
    run = _clean_run()
    run["verdict"] = soak_monitor.verdict(run)
    run["meta"] = {"date": "2026-12-13T00:00:00+00:00", "commit": "abc", "machine": "test", "args": {}}
    page = soak_monitor.render_html(run)
    assert page.startswith("<!DOCTYPE html>")
    for chart in soak_monitor.CHARTS:
        assert chart.title in page
    assert page.count("<svg") == len(soak_monitor.CHARTS)
