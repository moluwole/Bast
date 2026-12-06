"""Liveness signals for containers: a heartbeat file the worker and scheduler touch on a timer, and the
checks `panther health` runs against it or against the web app's `/health`. Standard library only, so the
check starts fast and needs no app or settings."""

import asyncio
import contextlib
import http.client
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit


def writable_directory(path: Path) -> str | None:
    """Why `path` cannot be a heartbeat file (one line that names the directory), or None when it can."""
    directory = path.parent
    if path.is_dir():
        return f"The heartbeat path {path} is a directory: give a file path."
    if not directory.is_dir():
        return f"The heartbeat directory {directory} does not exist: create it or give another path."
    if not os.access(directory, os.W_OK):
        return f"The heartbeat directory {directory} is not writable: give another path."
    return None


async def beat(path: Path, stop: asyncio.Event, interval: float = 10.0) -> None:
    """Touch `path` now, then every `interval` seconds until `stop` is set. The first touch happens before
    this first waits, so a start-up failure shows as a missing file. A touch that fails is retried on the
    next beat (a stale file is what `panther health` reports)."""
    while True:
        with contextlib.suppress(OSError):
            path.touch()
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            continue
        return


def heartbeat_fresh(path: Path, max_age: float) -> bool:
    """True when `path` exists and was touched within `max_age` seconds of now. A touch dated ahead of
    the clock (the clock was stepped back) counts only while it is no more than `max_age` ahead."""
    try:
        return abs(time.time() - path.stat().st_mtime) <= max_age
    except OSError:
        return False


def web_healthy(url: str, timeout: float) -> bool:
    """True when a GET of `url` answers 200 within `timeout` seconds. Only http and https are fetched, and
    never through a proxy: the check is of the app itself."""
    if urlsplit(url).scheme not in ("http", "https"):
        return False
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError):
        # refused, timed out, a non-2xx status, a bad URL or port, an answer that is not HTTP
        return False
