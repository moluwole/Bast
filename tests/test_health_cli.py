"""Heartbeats for `panther worker` and `panther scheduler`, and `panther health` (the container HEALTHCHECK)."""

import asyncio
import os
import socket
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from click.testing import CliRunner

from bast import cli, health
from bast.health import beat, heartbeat_fresh
from tests.test_cli_jobs import (  # noqa: F401  (fixtures)
    Build, StartWorker, Worker, env_for, project, redis_only, spawn, start_worker, write_schedule,
)  # fmt: skip
from tests.jobs.conftest import build, clock, queue_driver  # noqa: F401  (fixtures)


async def test_beat_touches_the_file_until_stopped(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    stop = asyncio.Event()
    task = asyncio.ensure_future(beat(path, stop, interval=0.05))
    await asyncio.sleep(0.3)
    first = path.stat().st_mtime
    await asyncio.sleep(0.5)
    assert path.stat().st_mtime > first
    stop.set()
    await asyncio.wait_for(task, timeout=3)


def test_heartbeat_fresh(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    path.touch()
    assert heartbeat_fresh(path, 60)


def test_heartbeat_stale(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    path.touch()
    old = time.time() - 120
    os.utime(path, (old, old))
    assert not heartbeat_fresh(path, 60)


def test_heartbeat_missing(tmp_path: Path) -> None:
    assert not heartbeat_fresh(tmp_path / "absent", 60)


@pytest.mark.parametrize("command", ["worker", "scheduler"])
def test_a_command_refuses_an_unwritable_heartbeat_path(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_redis() -> None:
        raise AssertionError("Redis was contacted")

    monkeypatch.setattr(cli, "_check_queue", no_redis)
    result = CliRunner().invoke(cli.main, [command, "--heartbeat", "/nonexistent/dir/hb"])
    assert result.exit_code != 0
    assert "/nonexistent/dir" in result.output
    assert "Traceback" not in result.output


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/slow":
            time.sleep(2)
        self.send_response(200 if self.path in ("/health", "/slow") else 404)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def app_server() -> Iterator[int]:
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port
    server.shutdown()
    server.server_close()


def _free_port() -> int:
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_port
    server.server_close()
    return port


def test_health_ok_against_a_running_app(app_server: int) -> None:
    result = CliRunner().invoke(cli.main, ["health", "--url", f"http://127.0.0.1:{app_server}/health"])
    assert result.exit_code == 0


def test_health_reads_the_port_from_the_environment(app_server: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORT", str(app_server))
    assert CliRunner().invoke(cli.main, ["health"]).exit_code == 0


def test_health_fails_fast_when_nothing_listens() -> None:
    started = time.monotonic()
    result = CliRunner().invoke(cli.main, ["health", "--url", f"http://127.0.0.1:{_free_port()}/health", "--timeout", "1"])
    assert result.exit_code == 1
    assert time.monotonic() - started < 5
    assert "Traceback" not in result.output
    assert result.output.strip()


def test_health_fails_when_the_app_is_slower_than_the_timeout(app_server: int) -> None:
    result = CliRunner().invoke(cli.main, ["health", "--url", f"http://127.0.0.1:{app_server}/slow", "--timeout", "0.5"])
    assert result.exit_code == 1


def test_health_fails_on_a_non_200(app_server: int) -> None:
    result = CliRunner().invoke(cli.main, ["health", "--url", f"http://127.0.0.1:{app_server}/nope"])
    assert result.exit_code == 1


def test_health_heartbeat_cli(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    path.touch()
    assert CliRunner().invoke(cli.main, ["health", "--heartbeat", str(path)]).exit_code == 0
    old = time.time() - 120
    os.utime(path, (old, old))
    result = CliRunner().invoke(cli.main, ["health", "--heartbeat", str(path), "--max-age", "60"])
    assert result.exit_code == 1
    assert "stale" in result.output
    missing = CliRunner().invoke(cli.main, ["health", "--heartbeat", str(tmp_path / "none")])
    assert missing.exit_code == 1


@redis_only
async def test_worker_writes_its_heartbeat(
    build: Build, redis_url: str, project: Path, start_worker: StartWorker, tmp_path: Path
) -> None:
    app = await build()
    path = tmp_path / "hb"
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    worker = await start_worker(env, "--heartbeat", str(path))
    await worker.wait_for(r"^Worker serving")
    deadline = time.monotonic() + 10
    while not path.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    assert path.exists()
    assert await worker.stop() == 0


async def test_the_heartbeat_is_written_before_the_body_runs_and_ends_with_it(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    before = set(asyncio.all_tasks())
    async with cli._heartbeat(path):  # pyright: ignore[reportPrivateUsage]
        assert path.exists()
    assert set(asyncio.all_tasks()) == before  # the timer was cancelled and awaited


async def test_the_heartbeat_keeps_beating_until_the_body_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "hb"
    real_beat = health.beat

    async def fast(path: Path, stop: asyncio.Event, interval: float = 10.0) -> None:
        await real_beat(path, stop, interval=0.05)

    monkeypatch.setattr(health, "beat", fast)
    async with cli._heartbeat(path):  # pyright: ignore[reportPrivateUsage]
        first = path.stat().st_mtime
        await asyncio.sleep(0.6)  # the body is still draining: the file keeps moving
        assert path.stat().st_mtime > first


def test_a_heartbeat_dated_far_ahead_is_not_fresh(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    path.touch()
    ahead = time.time() + 3600
    os.utime(path, (ahead, ahead))
    assert not heartbeat_fresh(path, 60)
    near = time.time() + 5
    os.utime(path, (near, near))
    assert heartbeat_fresh(path, 60)


def test_health_fails_cleanly_on_a_port_that_does_not_speak_http() -> None:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()

    def garbage() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            conn.sendall(b"\x00not http at all\r\n\r\n")
            conn.close()

    threading.Thread(target=garbage, daemon=True).start()
    try:
        result = CliRunner().invoke(cli.main, ["health", "--url", f"http://127.0.0.1:{server.getsockname()[1]}/health"])
    finally:
        server.close()
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert len(result.output.strip().splitlines()) == 1


def test_health_fails_cleanly_on_a_port_that_is_not_a_number(monkeypatch: pytest.MonkeyPatch) -> None:
    result = CliRunner().invoke(cli.main, ["health", "--url", "http://127.0.0.1:abc/health"])
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert len(result.output.strip().splitlines()) == 1
    monkeypatch.setenv("PORT", "abc")
    result = CliRunner().invoke(cli.main, ["health"])
    assert result.exit_code == 1
    assert "Traceback" not in result.output


def test_health_ignores_proxy_settings(app_server: int, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{_free_port()}")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    result = CliRunner().invoke(cli.main, ["health", "--url", f"http://127.0.0.1:{app_server}/health"])
    assert result.exit_code == 0, result.output


@redis_only
async def test_scheduler_writes_its_heartbeat(
    build: Build, redis_url: str, project: Path, tmp_path: Path
) -> None:
    app = await build()
    write_schedule(project)
    path = tmp_path / "hb"
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    process = Worker(await spawn(project, env, "scheduler", "--heartbeat", str(path)))
    try:
        await process.wait_for(r"^Scheduler serving")
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        assert path.exists()
        assert await process.stop() == 0
    finally:
        if process.process.returncode is None:
            process.process.kill()
            await process.process.wait()
