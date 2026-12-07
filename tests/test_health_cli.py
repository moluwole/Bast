"""Heartbeats for `panther worker` and `panther scheduler`, and `panther health` (the container HEALTHCHECK)."""

import asyncio
import os
import socket
import subprocess
import sys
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


# --- `python -m bast.health`, the light entry point the image's health checks use, and its messages ------


def _check(entry: str, *args: str, env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run a health check as `panther health` (in process) or `python -m bast.health`; (exit code, output)."""
    if entry == "panther":
        result = CliRunner().invoke(cli.main, ["health", *args], env=env)
        return result.exit_code, result.output
    process = subprocess.run(
        [sys.executable, "-m", "bast.health", *args],
        capture_output=True, text=True, timeout=30, env={**os.environ, **(env or {})},
    )  # fmt: skip
    return process.returncode, process.stdout + process.stderr


ENTRIES = pytest.mark.parametrize("entry", ["panther", "module"])


@ENTRIES
def test_a_healthy_app_passes_quietly(entry: str, app_server: int) -> None:
    assert _check(entry, "--url", f"http://127.0.0.1:{app_server}/health") == (0, "")
    assert _check(entry, env={"PORT": str(app_server)}) == (0, "")


@ENTRIES
def test_nothing_listening_says_it_could_not_connect(entry: str) -> None:
    url = f"http://127.0.0.1:{_free_port()}/health"
    code, output = _check(entry, "--url", url, "--timeout", "1")
    assert code == 1
    assert output == f"Unhealthy: could not connect to {url}.\n"


@ENTRIES
def test_a_slow_app_did_not_answer_in_time(entry: str, app_server: int) -> None:
    url = f"http://127.0.0.1:{app_server}/slow"
    assert _check(entry, "--url", url, "--timeout", "1") == (1, f"Unhealthy: {url} did not answer within 1 second.\n")


@ENTRIES
def test_a_non_200_names_the_status(entry: str, app_server: int) -> None:
    url = f"http://127.0.0.1:{app_server}/nope"
    assert _check(entry, "--url", url) == (1, f"Unhealthy: {url} answered 404, not 200.\n")


@ENTRIES
def test_a_bad_url_is_one_line(entry: str) -> None:
    for url in ("http://127.0.0.1:abc/health", "ftp://127.0.0.1/health", "http:///health"):
        code, output = _check(entry, "--url", url)
        assert code == 1
        assert output == f"Unhealthy: {url} is not an http or https URL with a host and a valid port.\n"


@ENTRIES
def test_the_heartbeat_messages(entry: str, tmp_path: Path) -> None:
    path = tmp_path / "hb"
    assert _check(entry, "--heartbeat", str(path)) == (1, f"Unhealthy: the heartbeat {path} is missing.\n")
    path.touch()
    assert _check(entry, "--heartbeat", str(path)) == (0, "")
    old = time.time() - 120
    os.utime(path, (old, old))
    assert _check(entry, "--heartbeat", str(path), "--max-age", "1") == (
        1, f"Unhealthy: the heartbeat {path} is stale (older than 1 second).\n",
    )  # fmt: skip
    assert _check(entry, "--heartbeat", str(path), "--max-age", "60") == (
        1, f"Unhealthy: the heartbeat {path} is stale (older than 60 seconds).\n",
    )  # fmt: skip


@ENTRIES
@pytest.mark.parametrize("args", [["--max-age", "-1"], ["--timeout", "0"], ["--timeout", "x"], ["--nope"]])
def test_bad_options_are_a_usage_error(entry: str, args: list[str]) -> None:
    code, output = _check(entry, *args)
    assert code == 2
    assert "Traceback" not in output


def test_importing_bast_health_is_light() -> None:
    """The check runs every few seconds in a container: it loads neither the CLI nor asyncio nor urllib."""
    heavy = ("asyncio", "urllib.request", "bast.cli", "click", "pydantic", "bast.app")
    code = f"import sys, bast.health; print([m for m in {heavy!r} if m in sys.modules])"
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, check=True)
    assert loaded.stdout.strip() == "[]"


@ENTRIES
def test_a_host_with_a_space_is_one_line(entry: str) -> None:
    url = "http://a b/health"
    code, output = _check(entry, "--url", url)
    assert (code, output) == (1, f"Unhealthy: {url} is not an http or https URL with a host and a valid port.\n")


@pytest.mark.parametrize(("url", "target"), [
    ("http://[::1]/health", ("::1", 80)),
    ("https://[::1]/health", ("::1", 443)),
    ("http://[::1]:8123/health", ("::1", 8123)),
    ("http://127.0.0.1/health", ("127.0.0.1", 80)),
])  # fmt: skip
def test_the_url_host_and_port_are_the_ones_connected_to(
    url: str, target: tuple[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.client

    seen: list[tuple[str, int | None]] = []

    def refuse(self: http.client.HTTPConnection) -> None:
        seen.append((self.host, self.port))
        raise ConnectionRefusedError

    monkeypatch.setattr(http.client.HTTPConnection, "connect", refuse)
    assert health.check_web(url, 1) == f"Unhealthy: could not connect to {url}."
    assert seen == [target]


@ENTRIES
def test_a_heartbeat_that_is_not_a_regular_file_is_missing(entry: str, tmp_path: Path) -> None:
    directory = tmp_path / "beat"
    directory.mkdir()
    assert _check(entry, "--heartbeat", str(directory)) == (1, f"Unhealthy: the heartbeat {directory} is missing.\n")


@ENTRIES
@pytest.mark.parametrize("port", ["80@evil.example:81", "abc", "0", "65536", "-1", "8000/x"])
def test_a_port_that_is_not_a_port_number_is_refused(entry: str, port: str) -> None:
    code, output = _check(entry, env={"PORT": port})
    assert code == 1
    assert output == f"Unhealthy: PORT must be a port number from 1 to 65535, not {port!r}.\n"
