"""The realtime door on a real server: Granian (what `panther run` serves with) with its own WebSocket
protocol, lifespan and process, a real client (`websockets`) over TCP. Calls, a push after a commit, the
origin check as a refused handshake, and stopping the server ending connections."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast.testing import TestClient
from tests.realtime.conftest import FEATURES
from tests.testing.conftest import built_app

pytest.importorskip("websockets")
from websockets.asyncio.client import connect  # noqa: E402
from websockets.exceptions import ConnectionClosed, InvalidStatus  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _wait_for_port(port: int, process: subprocess.Popen[bytes], timeout: float = 30) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Granian exited with code {process.returncode}")
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            return
        except OSError:
            await asyncio.sleep(0.1)
    raise TimeoutError(f"Granian did not listen on port {port} within {timeout} s")


@pytest.fixture
async def server(tmp_path: Path, settings: Any, fresh_process: None) -> AsyncIterator[tuple[str, TestClient, subprocess.Popen[bytes]]]:
    """The realtime shop under Granian on a free port, sharing its (file) database with a `TestClient` that
    seeds users. Yields (ws url, client, process)."""
    configured = settings.model_copy(update={"realtime_broker": "memory", "app_url": "http://shop.test"})
    async with built_app("tests.apps.realtimeshop", FEATURES, tmp_path, configured) as app, TestClient(app) as client:
        port = _free_port()
        env = {
            **os.environ,
            "PYTHONPATH": str(ROOT),
            "DATABASE_URL": app.settings.database_url or "",
            "APP_KEY": configured.app_key.get_secret_value(),
            "APP_URL": "http://shop.test",
            "REALTIME_BROKER": "memory",
            "REALTIME_AUTH_TIMEOUT": "5",
        }
        process = subprocess.Popen(
            [sys.executable, "-m", "granian", "--interface", "asgi", "--factory", "--host", "127.0.0.1",
             "--port", str(port), "--workers", "1", "tests.apps.realtime_server:create_app"],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        try:
            await _wait_for_port(port, process)
            yield f"ws://127.0.0.1:{port}/realtime", client, process
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


async def _receive(ws: Any) -> dict[str, Any]:
    return json.loads(await asyncio.wait_for(ws.recv(), 10))


async def test_calls_and_pushes_over_a_real_server(server: tuple[str, TestClient, subprocess.Popen[bytes]]) -> None:
    url, client, _ = server
    owner = await client.users.create(org="Acme")
    token = await client.as_user(owner).websocket_token()
    from bast._context import context, system
    from bast.organizations.models import Membership

    async with context(actor=system("t"), org=None, label="t"):
        organization = (await Membership.where(user_id=owner.id).get())[0].organization_id
    async with connect(url, open_timeout=30) as ws:
        await ws.send(json.dumps({"type": "auth", "token": token, "organization": organization}))
        ready = await _receive(ws)
        assert ready["type"] == "ready" and ready["actor"] == {"type": "user", "id": str(owner.id)}
        await ws.send(json.dumps({"type": "subscribe", "id": "s1", "channel": "alerts"}))
        assert await _receive(ws) == {"type": "subscribed", "id": "s1", "channel": "alerts"}
        await ws.send(json.dumps({"type": "call", "id": "c1", "action": "announce", "input": {"text": "live"}}))
        answers = [await _receive(ws), await _receive(ws)]  # the result, and the push (in either order)
        assert {"type": "result", "id": "c1", "data": {"ok": True}} in answers
        assert {"type": "message", "channel": "alerts", "event": "published", "data": {"text": "live"}} in answers


async def test_a_foreign_origin_is_refused_at_the_handshake(server: tuple[str, TestClient, subprocess.Popen[bytes]]) -> None:
    url, _, _ = server
    with pytest.raises(InvalidStatus) as refused:
        async with connect(url, origin="https://evil.example", open_timeout=30):
            pass
    assert refused.value.response.status_code == 403
    async with connect(url, origin="http://shop.test", open_timeout=30) as ws:  # the app's own origin
        await ws.send(json.dumps({"type": "auth"}))
        assert (await _receive(ws))["type"] == "ready"


async def test_stopping_the_server_ends_connections(server: tuple[str, TestClient, subprocess.Popen[bytes]]) -> None:
    """Granian drops open WebSockets when it stops (no close frame: the client sees 1006) before the app's
    lifespan could close them 1001; a client reconnects either way. The 1001 close itself is covered in
    process (tests/realtime/test_connect.py)."""
    url, _, process = server
    async with connect(url, open_timeout=30) as ws:
        await ws.send(json.dumps({"type": "auth"}))
        assert (await _receive(ws))["type"] == "ready"
        process.send_signal(signal.SIGTERM)
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(ws.recv(), 15)
        assert ws.close_code in (1001, 1006)
