"""What one request costs in Python calls: the budgets of rung 1, the REST hot path (17tnw2bq7ck), and of an
approve at rung 5, a write with every feature an app is likely to use (17tnw2bx7vp).

Rung 1 (`POST /api/quote`, no feature) is the request the Bench gate compares with FastAPI. Its CPU
crept up 26% over a few merges, each adding a little per-request work that most apps never use (a
cache check with no cache, a job's context outside a job, an async generator per body). Calls per
request track that CPU closely and, unlike timings, are the same on every run, so the budget is
pinned here: a change that adds work to every request fails this test rather than the Bench gate a
few merges later. Raise it only with a reason (and a Bench run showing rung 1 still passes).

Rung 1 has no database, so it cannot see what a session, the audit log or an event costs. Rung 5's approve signs a
caller in, finds the organization, loads and saves a record, writes an audit entry and runs an event handler. It
crept up 18% in two weeks of December 2026, no merge adding more than 5%, and nothing failed but the Bench gate.
"""

import asyncio
import gc
import json
import os
import subprocess
import sys
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import Any, Final

import pytest
from starlette.types import Message

from bast import Bast, _json
from bench.ladder import common
from tests.bench.test_ladder_parity import Ladder, ladder  # noqa: F401  # pyright: ignore[reportUnusedImport]  # the fixture
from tests.support.child_pytest import child_environment

ROOT: Final = Path(__file__).parents[2]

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


RUNG_5_BUDGET: Final = 5660
"""Python and C calls per rung 5 approve on SQLite: 5635 on Python 3.12 and 3.13, and 5633 on 3.14 (about 5885 before
17tnw2bx7vp). Room for 25 more (17tnw2bx7wk): since mid-December 2026 a merge added at most 13 calls here, or at least 27,
so a small one passes and one of the creep's fails. Raise it only with a reason, as `BUDGET`, and when the count falls,
lower it to the new count plus 25."""


async def _one(app: Bast, scope: Mapping[str, Any] = SCOPE, body: bytes = BODY) -> int:
    statuses: list[int] = []
    done = False

    async def receive() -> Message:
        nonlocal done
        if not done:
            done = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)  # pragma: no cover - never reached: the body is read once
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    await app(dict(scope, headers=list(scope["headers"])), receive, send)
    return statuses[0]


@contextmanager
def _counting() -> Generator[list[int]]:
    """The Python and C calls made inside, in this thread, as the one item of the list. Without those of `selectors`, how
    the event loop waits: Linux's makes 18 to 66 more in a rung 5 approve than macOS's, by Python version. And without those
    that `asyncio.events._ThreadSafeHandle._run` is and makes itself: Python 3.14 takes a lock there around each callback
    from another thread, 54 calls in a rung 5 approve on SQLite. The callback, and all it calls, is counted."""
    counted = [0]

    def count(frame: FrameType, event: str, arg: object) -> None:
        if event not in ("call", "c_call"):
            return
        module = frame.f_globals.get("__name__")
        if module == "selectors" or (module == "asyncio.events" and frame.f_code.co_qualname == "_ThreadSafeHandle._run"):
            return
        counted[0] += 1

    profile: Callable[[FrameType, str, object], None] = count
    sys.setprofile(profile)
    try:
        yield counted
    finally:
        sys.setprofile(None)


async def test_a_rung_one_request_stays_within_its_call_budget(fresh_process: None, monkeypatch: Any) -> None:
    monkeypatch.setenv("APP_KEY", os.environ.get("APP_KEY") or "x" * 48)
    from bench.ladder.bast_app import create_app

    app = create_app(1)
    for _ in range(50):  # warm: first use builds what later requests reuse
        assert await _one(app) == 200
    rounds = 20
    with _counting() as counted:
        for _ in range(rounds):
            await _one(app)
    per_request = counted[0] / rounds
    assert per_request <= BUDGET, f"{per_request:.1f} calls per rung 1 request, over the budget of {BUDGET}"


COUNTS_FILE: Final = "BAST_APPROVE_COUNTS_FILE"
"""Set for the child process of the rung 5 budget: where it writes what it counted."""


@pytest.mark.skipif(COUNTS_FILE not in os.environ, reason="run by the rung 5 budget test, in a process of its own")
@pytest.mark.parametrize("rung", [5])
async def test_count_a_rung_five_approve(rung: int, ladder: Ladder) -> None:
    await ladder.reset()
    path = "/api/orders/1/approve"
    headers = {"authorization": f"Bearer {ladder.tokens['manager']}", "x-organization": str(common.LIST_ORG), "host": "x"}
    scope = SCOPE | {
        "path": path, "raw_path": path.encode(), "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
    }  # fmt: skip

    async def approve() -> int:
        await ladder.execute("UPDATE orders SET status = 'pending' WHERE id = 1")
        gc.collect()
        gc.disable()  # a collection inside the request runs clean-up of earlier work, counted as the request's
        try:
            with _counting() as counted:
                assert await _one(ladder.bast, scope, b"") == 200
        finally:
            gc.enable()
        return counted[0]

    for _ in range(20):  # warm: first use builds what later requests reuse
        await approve()
    Path(os.environ[COUNTS_FILE]).write_text(json.dumps([await approve() for _ in range(9)]))


def test_a_rung_five_approve_stays_within_its_call_budget(tmp_path: Path) -> None:
    """Counted in a process of its own, on SQLite: another test's features leave listeners on Bast's session class (the
    cache and the search index add theirs once a process), and another database's driver makes other calls."""
    counted = tmp_path / "counts.json"
    child = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"{__file__}::{test_count_a_rung_five_approve.__name__}"],
        capture_output=True, text=True, cwd=ROOT, env=child_environment() | {COUNTS_FILE: str(counted)}, timeout=120, check=False,
    )  # fmt: skip
    assert child.returncode == 0, child.stdout + child.stderr
    counts = sorted(json.loads(counted.read_text()))
    calls = counts[len(counts) // 2]  # the driver answers from a thread: one late answer is a turn of the loop more
    assert calls <= RUNG_5_BUDGET, f"{calls} calls per rung 5 approve ({counts}), over the budget of {RUNG_5_BUDGET}"
