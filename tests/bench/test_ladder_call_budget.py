"""What one rung 1 request costs in Python calls: the REST hot path's budget (17tnw2bq7ck).

Rung 1 (`POST /api/quote`, no feature) is the request the Bench gate compares with FastAPI. Its CPU
crept up 26% over a few merges, each adding a little per-request work that most apps never use (a
cache check with no cache, a job's context outside a job, an async generator per body). Calls per
request track that CPU closely and, unlike timings, are the same on every run, so the budget is
pinned here: a change that adds work to every request fails this test rather than the Bench gate a
few merges later. Raise it only with a reason (and a Bench run showing rung 1 still passes).
"""

import asyncio
import os
import sys
from collections.abc import Callable
from types import FrameType
from typing import Any, Final

from starlette.types import Message

from bast import Bast, _json

BUDGET: Final = 208
"""Python and C calls per rung 1 request: about 200 since 17tnw2bq7ck (276 before it; 220 before the creep), the
same on Python 3.12 and 3.13. Tight on purpose: the creep this guards against was a few calls per merge.
Raised from 205 by 17tnw2bu3tw: orjson was one C call each way; `bast._json` is a Python function around
pydantic_core's (two calls to write, three to read: the read also scans for numbers past 64 bits)."""

BODY: Final = _json.dumps({"symbol": "ABC", "quantity": 3})
SCOPE: Final[dict[str, Any]] = {
    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
    "path": "/api/quote", "raw_path": b"/api/quote", "query_string": b"",
    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(BODY)).encode()), (b"host", b"x")],
    "client": ("127.0.0.1", 1), "server": ("x", 80),
}


async def _one(app: Bast) -> int:
    statuses: list[int] = []
    done = False

    async def receive() -> Message:
        nonlocal done
        if not done:
            done = True
            return {"type": "http.request", "body": BODY, "more_body": False}
        await asyncio.sleep(3600)  # pragma: no cover - never reached: the body is read once
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    await app(dict(SCOPE, headers=list(SCOPE["headers"])), receive, send)
    return statuses[0]


async def test_a_rung_one_request_stays_within_its_call_budget(fresh_process: None, monkeypatch: Any) -> None:
    monkeypatch.setenv("APP_KEY", os.environ.get("APP_KEY") or "x" * 48)
    from bench.ladder.bast_app import create_app

    app = create_app(1)
    for _ in range(50):  # warm: first use builds what later requests reuse
        assert await _one(app) == 200
    calls = 0

    def count(frame: FrameType, event: str, arg: object) -> None:
        nonlocal calls
        if event in ("call", "c_call"):
            calls += 1

    rounds = 20
    profile: Callable[[FrameType, str, object], None] = count
    sys.setprofile(profile)
    try:
        for _ in range(rounds):
            await _one(app)
    finally:
        sys.setprofile(None)
    per_request = calls / rounds
    assert per_request <= BUDGET, f"{per_request:.1f} calls per rung 1 request, over the budget of {BUDGET}"
