"""bench/ladder/subscriptions.py: each mode of the rung runs end to end against a local server with tiny numbers
(no realtime phase) and gives the counts it should; and its pure parts."""

import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
import time
import warnings
from collections import Counter
from pathlib import Path
from typing import Any, cast

import pytest

from bench.ladder import subscriptions

pytest.importorskip("granian")
pytest.importorskip("websockets")


@pytest.fixture(autouse=True)
def _as_deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The harness's server runs as a deployed app would: no `APP_ENV` (production), so the opt-out of the sign-in
    protections it leaves off must be its own (17tnw2bv6un), not the suite's `APP_ENV=test`."""
    monkeypatch.delenv("APP_ENV", raising=False)


@pytest.mark.parametrize(("selection", "callers"), [("flat", 1), ("relation", 2)])
async def test_the_rung_runs_and_loses_no_socket(selection: str, callers: int) -> None:
    async with subscriptions._server(callers) as server:  # pyright: ignore[reportPrivateUsage]
        assert len(server.tokens) == (callers if callers > 1 else 0)
        run = await subscriptions.measure(server.url, 5, 5, 5, realtime=False, pid=server.pid, selection=selection,
                                          tokens=server.tokens, open_loop=True, max_in_flight=2)
    assert run["unexpected_closes"]["graphql"] == 0
    assert run["graphql"]["delivered"] == 25
    assert run["graphql"]["server_close_decisions"] == {}  # the server closed no subscriber
    assert run["realtime"] is None
    assert [step["in_flight"] for step in run["open_loop"]["steps"]] == [1, 2]
    assert all(step["delivered"] == 25 and "incomplete" not in step for step in run["open_loop"]["steps"])


async def test_the_fan_out_over_client_processes_reaches_every_subscriber() -> None:
    # 7 sockets over 3 processes (3, 2, 2) and 2 callers: socket i keeps the token it has in one process.
    async with subscriptions._server(2) as server:  # pyright: ignore[reportPrivateUsage]
        run = await subscriptions.measure(server.url, 7, 5, 7, realtime=False, pid=server.pid, selection="relation",
                                          tokens=server.tokens, open_loop=True, max_in_flight=2, client_processes=3,
                                          burst=4)
    assert run["unexpected_closes"]["graphql"] == 0
    assert run["graphql"]["client_processes"] == 3
    assert run["graphql"]["delivered"] == 35
    assert run["graphql"]["server_close_decisions"] == {}
    assert all(step["delivered"] == 35 and "incomplete" not in step for step in run["open_loop"]["steps"])
    assert run["graphql"]["e2e_p50_ms"] > 0  # one clock: a worker's arrival is after the parent's send
    burst = run["burst"]
    assert burst["in_flight"] == 4 and burst["publishes"] == 5 and burst["delivered"] == 35
    assert burst["closed_subscribers"] == 0 and "incomplete" not in burst
    assert len(burst["client_cpu_s"]) == 3 and len(burst["client_cpu_share"]) == 3
    assert all(cpu >= 0 for cpu in burst["client_cpu_s"])
    assert len(burst["client_loop_lag_max_ms"]) == 3 and all(lag >= 0 for lag in burst["client_loop_lag_max_ms"])
    assert len(burst["client_unread_max_bytes"]) == 3 and all(n >= 0 for n in burst["client_unread_max_bytes"])
    assert all(n > 0 for n in burst["client_receive_buffer_bytes"])
    assert burst["server_cpu_s"] is not None and burst["server_cpu_s"] >= 0


@pytest.mark.parametrize("event", ["updated", "json"])
async def test_each_event_reaches_every_subscriber_over_client_processes(event: str) -> None:
    async with subscriptions._server(1, refused=2 if event == "updated" else 0) as server:  # pyright: ignore[reportPrivateUsage]
        run = await subscriptions.measure(server.url, 4, 5, 4, realtime=False, pid=server.pid, event=event,
                                          refused_tokens=server.refused_tokens or None, client_processes=2)
    assert run["unexpected_closes"]["graphql"] == 0
    assert run["graphql"]["delivered"] == 20
    assert run["burst"] is None
    if event == "updated":
        assert run["refused"] == {"groups": 2, "sockets": 2, "received": 0}


async def test_a_burst_in_one_process_reports_its_cpu() -> None:
    async with subscriptions._server(1) as server:  # pyright: ignore[reportPrivateUsage]
        run = await subscriptions.measure(server.url, 3, 4, 3, realtime=False, pid=server.pid, burst=2)
    assert run["graphql"]["client_processes"] == 1
    burst = run["burst"]
    assert burst["in_flight"] == 2 and burst["delivered"] == 12 and burst["closed_subscribers"] == 0
    assert burst["server_close_decisions"] == {}
    assert len(burst["client_cpu_s"]) == 1 and burst["client_cpu_share"][0] >= 0
    assert len(burst["client_loop_lag_max_ms"]) == 1 and burst["client_loop_lag_max_ms"][0] >= 0
    assert len(burst["client_unread_max_bytes"]) == 1 and burst["client_unread_max_bytes"][0] >= 0
    assert burst["server_cpu_share"] is not None


async def test_a_client_process_that_cannot_connect_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[Any] = []
    spawn = subscriptions._Worker.spawn  # pyright: ignore[reportPrivateUsage]

    async def recording(index: int, count: int) -> Any:
        worker = await spawn(index, count)
        spawned.append(worker)
        return worker

    monkeypatch.setattr(subscriptions._Worker, "spawn", recording)  # pyright: ignore[reportPrivateUsage]
    with socket.socket() as probe:  # a port nothing listens on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with pytest.raises(RuntimeError, match="client process"):
        await asyncio.wait_for(subscriptions.measure(f"ws://127.0.0.1:{port}/graphql", 2, 1, 2, realtime=False,
                                                     client_processes=2), 60)
    assert len(spawned) == 2
    assert all(worker.process.returncode is not None for worker in spawned)  # none left running


class _FakeWorker:
    """A client process's answers, canned: `replies[command]`; `closed` is what its `stop` reports."""

    def __init__(self, count: int, replies: dict[str, Any], closed: int | None = 0) -> None:
        self.index = 0
        self.count = count
        self.replies = replies
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.closed: int | None = 0
        self._stop_closed = closed
        self.ended = False

    async def ask(self, command: str, timeout: float = 0, **fields: Any) -> dict[str, Any]:
        self.asked.append((command, fields))
        reply = self.replies[command]
        return reply() if callable(reply) else reply

    async def end(self, **timeouts: float) -> None:
        self.ended = True
        self.closed = self._stop_closed


async def test_the_parent_merges_what_each_client_process_received() -> None:
    first = _FakeWorker(3, {"round": {"cpu": 1.0}, "collect": {
        "complete": True, "received": 6, "alive": 3, "last": {"0": 5.0, "1": 7.0}, "cpu": 1.5, "lag_ms": 2.0,
        "unread_bytes": 120, "receive_buffer": 400_000, "failure": None}}, closed=0)
    second = _FakeWorker(2, {"round": {"cpu": 4.0}, "collect": {
        "complete": False, "received": 1, "alive": 1, "last": {"0": 6.0}, "cpu": 4.25, "lag_ms": 900.0,
        "unread_bytes": 390_000, "receive_buffer": 400_000, "failure": "event failed: boom"}}, closed=1)
    fanout = subscriptions._ProcessFanout(cast("Any", [first, second]), "http://127.0.0.1:1")  # pyright: ignore[reportPrivateUsage]
    try:
        assert fanout.alive == 5
        await fanout.arm([0, 1])
        assert first.asked[-1] == ("round", {"numbers": [0, 1]})
        complete = await fanout.collect([0, 1])
        assert complete is False  # one process's round was incomplete
        assert fanout.received == 7 and fanout.alive == 4  # summed: a socket of the second one closed
        assert fanout.last == {0: 6.0, 1: 7.0}  # the last arrival of each event, over every process
        assert fanout.cpu == [(1.0, 1.5), (4.0, 4.25)] and fanout.lag == [2.0, 900.0]
        assert fanout.unread == [120, 390_000] and fanout.receive_buffer == [400_000, 400_000]
        with pytest.raises(RuntimeError, match="a subscriber failed: event failed: boom"):
            fanout.raise_failure()
        subscriptions._closed[0] = 0  # pyright: ignore[reportPrivateUsage]
        await fanout.stop()
        assert first.ended and second.ended
        assert subscriptions._closed[0] == 1  # pyright: ignore[reportPrivateUsage]  # the processes' closes
        assert fanout.lost == []
    finally:
        await fanout.close()


async def test_a_client_process_that_cannot_say_its_closes_is_lost() -> None:
    worker = _FakeWorker(2, {}, closed=None)
    fanout = subscriptions._ProcessFanout(cast("Any", [worker]), "http://127.0.0.1:1")  # pyright: ignore[reportPrivateUsage]
    try:
        await fanout.stop()
        assert fanout.lost == [0]
    finally:
        await fanout.close()


async def test_each_client_process_gets_its_share_and_the_tokens_it_would_have(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[_FakeWorker] = []

    async def spawn(index: int, count: int) -> Any:
        worker = _FakeWorker(count, {"clock": lambda: {"clock": time.perf_counter()}, "open": {"opened": count}})
        made.append(worker)
        return worker

    monkeypatch.setattr(subscriptions._Worker, "spawn", spawn)  # pyright: ignore[reportPrivateUsage]
    workers, _ = await subscriptions._open_workers("ws://h:1/graphql", 7, 3, 7, ["a", "b"], "created", "flat")  # pyright: ignore[reportPrivateUsage]
    assert [worker.count for worker in workers] == [3, 2, 2]
    opened = [dict(worker.asked)["open"] for worker in made]
    assert [fields["tokens"] for fields in opened] == [["a", "b", "a"], ["b", "a"], ["a", "b"]]  # socket i: i % 2
    assert [fields["count"] for fields in opened] == [3, 2, 2]
    assert all(fields["concurrency"] == 3 for fields in opened)  # 7 handshakes in flight over 3 processes


async def test_a_client_process_on_another_clock_fails_and_is_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[_FakeWorker] = []

    async def spawn(index: int, count: int) -> Any:
        worker = _FakeWorker(count, {"clock": {"clock": 0.0}})
        made.append(worker)
        return worker

    monkeypatch.setattr(subscriptions._Worker, "spawn", spawn)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RuntimeError, match="perf_counter"):
        await subscriptions._open_workers("ws://h:1/graphql", 4, 2, 4, [], "created", "flat")  # pyright: ignore[reportPrivateUsage]
    assert len(made) == 2 and all(worker.ended for worker in made)


async def test_a_client_process_that_dies_fails_the_next_question() -> None:
    worker = await subscriptions._Worker.spawn(0, 1)  # pyright: ignore[reportPrivateUsage]
    try:
        assert "clock" in await worker.ask("clock")
        worker.process.kill()
        await worker.process.wait()
        with pytest.raises(RuntimeError, match="exited"):
            await worker.ask("round", numbers=[1])
    finally:
        await worker.end(stop_timeout=1, exit_timeout=1)
    assert worker.closed is None  # it could not say how many of its sockets the server closed


async def test_a_client_process_that_does_not_answer_times_out_and_is_killed() -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(120)", stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE)
    worker = subscriptions._Worker(0, process, 1)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RuntimeError, match="did not answer"):
        await worker.ask("clock", timeout=0.2)
    await worker.end(stop_timeout=0.2, exit_timeout=0.5)
    assert process.returncode is not None


async def test_a_client_process_left_with_a_question_unanswered_is_asked_nothing_more() -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(120)", stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE)
    worker = subscriptions._Worker(0, process, 1)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RuntimeError, match="did not answer"):
        await worker.ask("clock", timeout=0.2)
    assert worker.broken  # its answer may still come: the next would be read as another's
    with pytest.raises(RuntimeError, match="left an earlier question unanswered"):
        await worker.ask("clock", timeout=0.2)
    await worker.end(stop_timeout=5, exit_timeout=0.5)  # not asked to stop: ended at once
    assert worker.closed is None and process.returncode is not None


async def test_the_first_failing_client_process_cancels_the_others_questions() -> None:
    hanging = asyncio.Event()

    async def fail() -> dict[str, Any]:
        await asyncio.sleep(0.05)
        raise RuntimeError("client process 0 failed on 'round'")

    async def hang() -> dict[str, Any]:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            hanging.set()
            raise
        return {}

    with pytest.raises(RuntimeError, match="client process 0"):
        await asyncio.wait_for(subscriptions._ask_all([fail(), hang()]), 10)  # pyright: ignore[reportPrivateUsage]
    assert hanging.is_set()


def test_the_bursts_of_the_runs_sum_their_closes_and_take_the_medians() -> None:
    def burst(closed: int, decided: dict[str, int], p50: float, server: float | None, clients: list[float],
              lags: list[float]) -> dict[str, Any]:
        return {"in_flight": 16, "closed_subscribers": closed, "server_close_decisions": decided, "delivered": 10,
                "delivered_per_s": 100.0, "e2e_p50_ms": p50, "e2e_p95_ms": p50, "e2e_p99_ms": p50,
                "server_cpu_share": server, "client_cpu_share": clients, "client_loop_lag_max_ms": lags}

    summary = subscriptions.burst_summary([
        burst(0, {}, 10.0, 1.0, [0.5], [3.0]),
        burst(160, {"1013": 160}, 30.0, None, [0.1, 0.4], [2500.0, 4.0]),
        burst(2, {"1013": 1, "4408": 1}, 20.0, 1.2, [0.2, 0.3], [1.0, 2.0]),
    ])
    assert summary["in_flight"] == 16
    assert summary["closed_subscribers_all"] == [0, 160, 2]
    assert summary["server_close_decisions_total"] == {"1013": 161, "4408": 1}
    assert summary["e2e_p50_ms"] == 20.0
    assert summary["server_cpu_share"] == 1.1  # the runs that measured it
    assert summary["busiest_client_cpu_share"] == 0.4  # the busiest process of each run: 0.5, 0.4, 0.3
    assert summary["client_loop_lag_max_ms_all"] == [3.0, 2500.0, 2.0]


async def test_the_loop_lag_is_the_longest_stall_of_this_process() -> None:
    lag = subscriptions.LoopLag()
    lag.start()
    await asyncio.sleep(0.05)
    time.sleep(0.6)  # the loop stalled 600 ms
    await asyncio.sleep(0.05)
    stalled = lag.stop()
    assert stalled >= 550
    lag.start()
    assert lag.worst == 0.0  # `start` begins again from nothing
    lag.stop()


async def test_unread_counts_the_bytes_waiting_in_the_kernel_for_a_socket() -> None:
    left, right = socket.socketpair()
    try:
        right.sendall(b"x" * 1000)
        await asyncio.sleep(0.05)
        assert subscriptions.unread(left) == 1000
        left.recv(400)
        assert subscriptions.unread(left) == 600
    finally:
        left.close()
        right.close()


async def test_the_unread_sampler_outlives_its_sockets_closing() -> None:
    left, right = socket.socketpair()
    connection = type("Connection", (), {"transport": type("Transport", (), {
        "get_extra_info": staticmethod(lambda name: left)})()})()
    sampler = subscriptions.UnreadSampler([connection])
    sampler.start()
    right.sendall(b"x" * 500)
    deadline = time.monotonic() + 10
    while sampler.worst < 500 and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    left.close()  # as the server closing it would leave it
    right.close()
    await asyncio.sleep(0.1)
    assert sampler.stop() == 500
    assert sampler.buffer() > 0  # read when sampling started


def test_split_deals_the_sockets_round_robin() -> None:
    assert subscriptions.split(7, 3) == [[0, 3, 6], [1, 4], [2, 5]]
    assert subscriptions.split(2, 2) == [[0], [1]]
    assert subscriptions.split(5, 1) == [[0, 1, 2, 3, 4]]


def test_a_clock_agrees_when_it_reads_between_the_parents_two_reads() -> None:
    assert subscriptions.clock_agrees(1.0, 1.5, 2.0)
    assert not subscriptions.clock_agrees(1.0, 0.5, 2.0)
    assert not subscriptions.clock_agrees(1.0, 2.5, 2.0)


@pytest.mark.parametrize(("options", "message"), [
    ({"client_processes": 0}, "at least 1"),
    ({"client_processes": 4, "subscribers": 3}, "more client processes"),
    ({"client_processes": 2, "event": "deleted"}, "deleted"),
    ({"client_processes": 2, "mode": "busy"}, "fan-out"),
    ({"client_processes": 2, "mode": "soak"}, "fan-out"),
    ({"client_processes": 2, "mode": "slow", "slow": 2}, "fan-out"),
    ({"burst": 0}, "--burst"),
    ({"burst": 4, "event": "deleted"}, "--burst"),
    ({"burst": 4, "mode": "soak"}, "fan-out"),
])
def test_client_processes_and_burst_go_with_the_fan_out_only(options: dict[str, Any], message: str) -> None:
    arguments: dict[str, Any] = {"event": "created", "refused_groups": 0, "url": None, "callers": 1,
                                 "open_loop": False, "subscribers": 200, **options}
    with pytest.raises(SystemExit, match=message):
        subscriptions.check_options(**arguments)
    subscriptions.check_options(event="created", refused_groups=0, url=None, callers=1, open_loop=False,
                                client_processes=8, subscribers=200, burst=16)


@pytest.mark.parametrize("event", ["updated", "deleted", "json"])
async def test_each_event_reaches_every_subscriber(event: str) -> None:
    async with subscriptions._server(2) as server:  # pyright: ignore[reportPrivateUsage]
        run = await subscriptions.measure(server.url, 4, 5, 4, realtime=False, pid=server.pid, tokens=server.tokens,
                                          event=event)
    assert run["event"] == event
    assert run["unexpected_closes"]["graphql"] == 0
    assert run["graphql"]["delivered"] == 20
    assert "incomplete" not in run["graphql"]


@pytest.mark.parametrize("event", ["created", "updated"])
async def test_refused_groups_receive_nothing_and_cost_a_read(event: str) -> None:
    async with subscriptions._server(1, refused=3) as server:  # pyright: ignore[reportPrivateUsage]
        assert len(server.refused_tokens) == 3
        run = await subscriptions.measure(server.url, 3, 4, 3, realtime=False, pid=server.pid, event=event,
                                          refused_tokens=server.refused_tokens)
    assert run["graphql"]["delivered"] == 12
    assert run["refused"] == {"groups": 3, "sockets": 3, "received": 0}


def test_refused_groups_need_a_record_event() -> None:
    with pytest.raises(SystemExit, match="refused"):
        subscriptions.check_options(event="json", refused_groups=2, url=None, callers=1, open_loop=False)
    with pytest.raises(SystemExit, match="open-loop"):
        subscriptions.check_options(event="deleted", refused_groups=0, url=None, callers=1, open_loop=True)
    subscriptions.check_options(event="updated", refused_groups=2, url=None, callers=1, open_loop=True)


@pytest.mark.parametrize(("slow", "url", "callers", "refused", "message"), [
    (0, None, 1, 0, "at least 1"), (2, "ws://x/graphql", 1, 0, "local server"), (2, None, 3, 0, "anonymous"),
    (2, None, 1, 2, "anonymous"),
])
def test_slow_consumers_need_their_own_anonymous_servers(
    slow: int, url: str | None, callers: int, refused: int, message: str,
) -> None:
    with pytest.raises(SystemExit, match=message):
        subscriptions.check_options(event="created", refused_groups=refused, url=url, callers=callers,
                                    open_loop=False, slow=slow)
    subscriptions.check_options(event="created", refused_groups=0, url=None, callers=1, open_loop=False, slow=2)


async def test_busy_ends_every_subscription_and_keeps_the_sockets() -> None:
    async with subscriptions._server(2) as server:  # pyright: ignore[reportPrivateUsage]
        run = await subscriptions.measure_busy(server.url, 4, 1, 4, tokens=server.tokens)
    assert run["cycles"] == 1
    assert run["busy_errors"] == 4
    assert run["expected"] == 4
    assert run["unexpected_closes"] == 0
    assert 4500 <= run["to_busy_p50_ms"] <= 9000
    assert max(run["probe_ms"]) < 4000  # the process still answers while the event is stalled
    assert len(run["healthy_during_stall_ms"]) == 1  # healthy subscribers still receive during the stall
    assert max(run["healthy_during_stall_ms"]) < 4000
    assert {key: run["after"][key] for key in ("connections", "streams", "hub_keys")} == {
        "connections": 0, "streams": 0, "hub_keys": 0
    }
    assert run["failures"] == []


async def test_slow_consumers_are_closed_1013_at_the_default_send_queue() -> None:
    async with subscriptions._server(1, send_queue=None) as server:  # pyright: ignore[reportPrivateUsage]
        # Stop once both are closed: the creates that takes depend on the OS's socket buffers (about 6,000 on
        # macOS, more on Linux, whose loopback buffers grow larger).
        run = await subscriptions.measure_slow(server.url, 3, 2, publishes=200_000, in_flight=8, pid=server.pid,
                                               stop_when_closed=True)
    assert run["send_queue"] == 256  # as the server reports it: the default
    assert run["server_close_decisions"] == {"1013": 2}  # each connection once, and none for idling (4408)
    assert sum(run["slow_close_codes"].values()) == 2
    assert set(run["slow_close_codes"]) <= {"1013", "none"}
    assert run["publishes_until_all_closed"] is not None
    assert run["healthy"]["unexpected_closes"] == 0
    assert run["healthy"]["subscribers"] == 3
    # Every event reached all 3, or the server reported it gave up on that push (a starved runner): never part.
    assert run["healthy"]["partly_missed_events"] == 0
    assert run["healthy"]["missed_events"] <= run["healthy"]["server_missed_pushes"]
    assert run["published"] == run["publishes_until_all_closed"]
    assert run["server_cpu_us_per_event"] is not None and run["server_cpu_us_per_event"] > 0
    assert run["after"]["connections"] == 0
    assert run["per_round"][-1]["published"] == run["published"]
    assert run["failures"] == []
    if run["healthy"]["starved"]:  # passed, but say so: a runner starved often enough shows in the warnings summary
        warnings.warn(f"starved: the server missed {run['healthy']['server_missed_pushes']} pushes", stacklevel=1)


def test_a_shortfall_is_explained_only_by_whole_misses_the_server_reported() -> None:
    receipts = Counter({0: 3, 1: 3, 3: 3})  # event 2 reached nobody
    assert subscriptions.shortfall(receipts, range(4), 3, 1) == {
        "missed_events": 1, "partly_missed_events": 0, "server_missed_pushes": 1, "explained": True
    }
    assert not subscriptions.shortfall(receipts, range(4), 3, 0)["explained"]  # a miss the server did not report
    partly = subscriptions.shortfall(Counter({0: 3, 1: 2}), range(2), 3, 5)  # event 1 reached 2 of 3: a lost frame
    assert partly["partly_missed_events"] == 1 and not partly["explained"]
    assert subscriptions.shortfall(Counter({0: 3}), range(1), 3, 0)["explained"]


async def test_the_bench_app_counts_the_pushes_the_server_reports_missed(
    caplog: pytest.LogCaptureFixture, request: pytest.FixtureRequest, fresh_process: None
) -> None:
    """`fresh_process`: importing the bench app registers its boards and ticks, which must not outlive this test."""
    from types import SimpleNamespace

    from bast.realtime import runtime
    from bench.ladder import subscriptions_app

    logger = logging.getLogger("bast.realtime")
    filters, level = list(logger.filters), logger.level

    def restore() -> None:  # leave the logger as found
        for each in [f for f in logger.filters if f not in filters]:
            logger.removeFilter(each)
        logger.setLevel(level)

    request.addfinalizer(restore)
    subscriptions_app._count_missed_pushes()  # pyright: ignore[reportPrivateUsage]
    subscriptions_app._count_missed_pushes()  # pyright: ignore[reportPrivateUsage]  # once only: not counted twice
    assert len(logger.filters) == len(filters) + 1
    before = subscriptions_app._missed[0]  # pyright: ignore[reportPrivateUsage]
    sent: list[Any] = []

    async def read(actor: Any, organization: int | None) -> Any:
        if actor == "late":
            raise RuntimeError("the re-read failed")
        return {"id": 1}

    def send(members: list[Any], actor: Any, organization: int | None, value: Any) -> None:
        sent.append(members)

    receivers: list[Any] = [SimpleNamespace(caller=SimpleNamespace(actor=actor)) for actor in ("late", "late", "fine")]
    await runtime._per_group(receivers, None, read, send, "Tick", "here")  # pyright: ignore[reportPrivateUsage]
    assert subscriptions_app._missed[0] - before == 1  # pyright: ignore[reportPrivateUsage]  # one group of two missed it
    assert len(sent) == 1
    assert "delivered to 1 of 2 receiver groups" in caplog.text  # counted, and still logged


def test_the_healthy_verdict_fails_a_loss_the_server_did_not_report() -> None:
    explained = subscriptions.shortfall(Counter({0: 3}), range(2), 3, 1)  # event 1 missed by all, 1 reported
    assert subscriptions.healthy_verdict(0, True, explained) == ([], True)  # starved, not failed
    assert subscriptions.healthy_verdict(0, False, explained) == ([], False)
    unreported = subscriptions.shortfall(Counter({0: 3}), range(2), 3, 0)
    failures, starved = subscriptions.healthy_verdict(0, True, unreported)
    assert failures == ["healthy subscribers: 0 closed, incomplete: True, 1 events missed by all and 0 by some, "
                        "against 0 pushes the server reported missed"]
    assert not starved
    partly = subscriptions.shortfall(Counter({0: 3, 1: 2}), range(2), 3, 1)
    assert subscriptions.healthy_verdict(0, True, partly)[0]  # a lost frame fails whatever the server reported
    closed = subscriptions.healthy_verdict(1, False, explained)
    assert closed[0] and closed[0][0].startswith("healthy subscribers: 1 closed") and not closed[1]


async def test_the_slow_control_arm_has_no_slow_socket() -> None:
    async with subscriptions._server(1, send_queue=None) as server:  # pyright: ignore[reportPrivateUsage]
        run = await subscriptions.measure_slow(server.url, 3, 0, publishes=200, in_flight=8)
    assert run["server_close_decisions"] == {}
    assert run["publishes_until_all_closed"] is None
    assert run["healthy"]["delivered"] == 600
    assert run["failures"] == []


async def test_soak_churns_and_leaves_nothing_behind() -> None:
    async with subscriptions._server(2) as server:  # pyright: ignore[reportPrivateUsage]
        run = await subscriptions.measure_soak(server.url, seconds=4, base=6, churn=2, rate=10,
                                               tokens=server.tokens, pid=server.pid, sample_every=1)
    assert run["opened"] > 6 and run["resubscribed"] > 0
    assert run["aborted"] > 0 and run["died_subscribing"] > 0
    assert run["errors"] == 0
    assert {key: run["after"][key] for key in ("connections", "streams", "hub_keys")} == {
        "connections": 0, "streams": 0, "hub_keys": 0
    }
    assert run["after"]["tasks_over_baseline"] <= subscriptions.TASK_SLACK
    assert run["after"]["fds_over_baseline"] <= subscriptions.FD_SLACK
    assert run["failures"] == []
    assert len(run["samples"]) >= 3
    assert run["samples"][0]["rss_mib"] is not None and run["samples"][0]["tasks"] > 0
    assert run["samples"][0]["fds"] > 0
    assert set(run["rss_trend"]) >= {"mib_per_min", "standard_error", "upper_95_mib_per_min"}


def test_leftovers_fail_on_anything_held_past_the_slack() -> None:
    clean = {"connections": 0, "streams": 0, "hub_keys": 0, "tasks_over_baseline": subscriptions.TASK_SLACK,
             "fds_over_baseline": subscriptions.FD_SLACK}
    assert subscriptions.leftovers(clean) == []
    assert subscriptions.leftovers({**clean, "fds_over_baseline": subscriptions.FEW_FD_SLACK + 1}, subscriptions.FEW_FD_SLACK)
    for key, value in (("connections", 1), ("streams", 1), ("hub_keys", 1),
                       ("tasks_over_baseline", subscriptions.TASK_SLACK + 1),
                       ("fds_over_baseline", subscriptions.FD_SLACK + 1)):
        assert subscriptions.leftovers({**clean, key: value}), key


def test_a_summary_with_a_failure_fails_the_command() -> None:
    clean = {"unexpected_closes": {"graphql": 0, "realtime": 0}, "incomplete_rounds": 0}
    assert not subscriptions.failed("fanout", clean)
    assert subscriptions.failed("fanout", {**clean, "incomplete_rounds": 1})
    assert subscriptions.failed("fanout", {**clean, "refused_received": 3})
    assert subscriptions.failed("busy", {"failures": ["3 busy errors, expected 4"]})
    assert not subscriptions.failed("soak", {"failures": []})


def test_in_flight_steps_double_up_to_the_maximum() -> None:
    assert subscriptions.in_flight_steps(1) == [1]
    assert subscriptions.in_flight_steps(8) == [1, 2, 4, 8]
    assert subscriptions.in_flight_steps(12) == [1, 2, 4, 8, 12]


def test_saturated_once_two_steps_in_a_row_do_not_rise() -> None:
    assert not subscriptions.saturated([100, 200])
    assert not subscriptions.saturated([100, 200, 400])
    assert not subscriptions.saturated([100, 200, 202, 400])
    assert subscriptions.saturated([100, 200, 202, 204])
    assert subscriptions.saturated([100, 200, 150, 120])


def test_trend_is_the_least_squares_slope() -> None:
    assert subscriptions.slope([(0, 1.0), (1, 2.0), (2, 3.0)]) == pytest.approx(1.0)
    assert subscriptions.slope([(0, 5.0)]) == 0.0


def test_trend_gives_the_slope_and_its_standard_error() -> None:
    assert subscriptions.trend([(0, 1.0), (1, 2.0), (2, 3.0)]) == (pytest.approx(1.0), pytest.approx(0.0))
    fitted, error = subscriptions.trend([(0, 0.0), (1, 2.0), (2, 1.0), (3, 3.0)])
    assert fitted == pytest.approx(0.8)
    assert error > 0
    assert subscriptions.trend([(0, 1.0), (1, 2.0)]) == (0.0, 0.0)


def test_the_interval_factor_is_students_t() -> None:
    assert subscriptions.t_975(1) == pytest.approx(12.706)
    assert subscriptions.t_975(20) == pytest.approx(2.086)
    assert subscriptions.t_975(53) == pytest.approx(2.006, abs=0.003)
    assert subscriptions.t_975(0) == float("inf")


def test_commit_publishes_with_a_subscriber_delivers_every_row(tmp_path: Path) -> None:
    # In a process of its own: the bench app's models and policies would stay registered in this one.
    out = tmp_path / "results.json"
    subprocess.run(
        [sys.executable, "-m", "bench.ladder.commit_publishes", "--rows", "1", "10", "--repeat", "1", "--single", "0",
         "--subscriber", "--out", str(out), "--label", "smoke"],
        cwd=subscriptions.ROOT, env={**os.environ, "PYTHONPATH": str(subscriptions.ROOT)}, check=True,
        capture_output=True, timeout=120,
    )
    report = json.loads(out.read_text())["smoke-subscriber/memory"]
    assert report["subscriber"] is True and report["peak_rss_mib"] > 0
    assert [row["rows"] for row in report["results"]] == [1, 10]
    assert all(row["subscriber_received"] == row["rows"] and row["delivered_ms"] > 0 for row in report["results"])
    for row in report["results"]:
        low, high = row["delivered_range_ms"]
        assert low <= row["delivered_ms"] <= high and row["delivered_cpu_ms"] > 0
    assert set(report["load_average"]) == {"before", "after"}


def test_the_slow_window_compares_only_the_creates_the_slow_sockets_were_open_for() -> None:
    per_round = [
        {"published": 100, "delivered": 1000, "seconds": 1.0, "e2e_p50_ms": 10.0, "cpu_s": 0.5},
        {"published": 200, "delivered": 1000, "seconds": 1.0, "e2e_p50_ms": 30.0, "cpu_s": 1.5},
        {"published": 300, "delivered": 1000, "seconds": 0.5, "e2e_p50_ms": 5.0, "cpu_s": 1.8},
    ]
    assert subscriptions.window(per_round, 200) == {
        "creates": 200, "rounds": 2, "delivered_per_s": 1000.0, "e2e_p50_ms_median": 20.0,
        "server_cpu_us_per_event": 750.0,
    }
    assert subscriptions.window(per_round, 50) is None


def test_the_slow_window_skips_a_missing_cpu_and_an_empty_round() -> None:
    per_round = [
        {"published": 100, "delivered": 0, "seconds": 1.0, "e2e_p50_ms": float("nan"), "cpu_s": None},
        {"published": 200, "delivered": 500, "seconds": 1.0, "e2e_p50_ms": 12.0, "cpu_s": None},
    ]
    result = subscriptions.window(per_round, 200)
    assert result is not None
    assert result["e2e_p50_ms_median"] == 12.0 and result["server_cpu_us_per_event"] is None


def test_a_short_soak_reports_no_interval_rather_than_nan() -> None:
    assert subscriptions.trend([(300.0, 140.0), (310.0, 141.0)]) == (0.0, 0.0)
    assert subscriptions.t_975(0) == float("inf")  # what the soak would multiply 0.0 by: it reports None instead
