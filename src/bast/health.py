"""Liveness signals for containers: a heartbeat file the worker and scheduler touch on a timer, and the
checks against it or against the web app's `/health`.

The checks run every few seconds inside a container, so this module is cheap to import: standard library
only, and only what a check needs (no asyncio, no urllib, no app, no settings). `python -m bast.health`
runs one with the options of `panther health` (which delegates here); the image's health checks use it,
since `panther` loads the whole CLI first.

    python -m bast.health [--url URL] [--timeout SECONDS]
    python -m bast.health --heartbeat PATH [--max-age SECONDS]

Exit 0 when healthy, 1 when not (with one line on stderr), 2 for a bad option.
"""

import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable

DEFAULT_TIMEOUT = 3.0
"""Seconds the web check waits for the app (`--timeout`)."""
DEFAULT_MAX_AGE = 60.0
"""Seconds a heartbeat may be old (`--max-age`)."""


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


async def beat(path: Path, stop: "asyncio.Event", interval: float = 10.0) -> None:
    """Touch `path` now, then every `interval` seconds until `stop` is set. The first touch happens before
    this first waits, so a start-up failure shows as a missing file. A touch that fails is retried on the
    next beat (a stale file is what the heartbeat check reports)."""
    import asyncio
    import contextlib

    while True:
        with contextlib.suppress(OSError):
            path.touch()
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            continue
        return


def _seconds(value: float) -> str:
    return f"{value:g} second{'' if value == 1 else 's'}"


def heartbeat_fresh(path: Path, max_age: float) -> bool:
    """True when `path` is a regular file touched within `max_age` seconds of now. A touch dated ahead of
    the clock (the clock was stepped back) counts only while it is no more than `max_age` ahead."""
    import stat

    try:
        status = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(status.st_mode) and abs(time.time() - status.st_mtime) <= max_age


def check_heartbeat(path: Path, max_age: float) -> str | None:
    """Why the heartbeat at `path` is unhealthy (one line), or None when it is fresh."""
    if heartbeat_fresh(path, max_age):
        return None
    state = "is missing" if not path.is_file() else f"is stale (older than {_seconds(max_age)})"
    return f"Unhealthy: the heartbeat {path} {state}."


def default_url() -> str:
    """The app's health URL in its own container: `http://127.0.0.1:$PORT/health`, PORT 8000 when unset.
    Raises ValueError (its message the one line to print) when PORT is not a port number."""
    port = os.environ.get("PORT") or "8000"
    if not (port.isascii() and port.isdigit() and 1 <= int(port) <= 65535):
        raise ValueError(f"Unhealthy: PORT must be a port number from 1 to 65535, not {port!r}.")
    return f"http://127.0.0.1:{int(port)}/health"


def check_app(url: str | None, timeout: float) -> str | None:
    """`check_web` of `url`, or of `default_url()` when it is None (a bad PORT is the problem then)."""
    if url is None:
        try:
            url = default_url()
        except ValueError as exc:
            return str(exc)
    return check_web(url, timeout)


def check_web(url: str, timeout: float) -> str | None:
    """Why a GET of `url` is unhealthy (one line), or None when it answers 200 within `timeout` seconds.
    Only http and https are fetched, and never through a proxy: the check is of the app itself."""
    import http.client
    from urllib.parse import urlsplit

    invalid = f"Unhealthy: {url} is not an http or https URL with a host and a valid port."
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:  # a port that is not a number, or out of range
        return invalid
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return invalid
    https = parts.scheme == "https"
    kind = http.client.HTTPSConnection if https else http.client.HTTPConnection
    try:
        # The parsed host (no IPv6 brackets) and an explicit port: given `::1` alone, http.client would
        # read the last `:1` as a port.
        connection = kind(parts.hostname, port or (443 if https else 80), timeout=timeout)
    except (http.client.HTTPException, ValueError):  # a host http.client refuses, such as one with a space
        return invalid
    try:
        try:
            connection.connect()
        except TimeoutError:
            return f"Unhealthy: {url} did not accept a connection within {_seconds(timeout)}."
        except OSError:  # refused, no route, a name that does not resolve
            return f"Unhealthy: could not connect to {url}."
        connection.request("GET", (parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
        status = connection.getresponse().status
    except TimeoutError:
        return f"Unhealthy: {url} did not answer within {_seconds(timeout)}."
    except (OSError, http.client.HTTPException, ValueError):  # reset, or an answer that is not HTTP
        return f"Unhealthy: {url} did not give an HTTP answer."
    finally:
        connection.close()
    if status != 200:
        return f"Unhealthy: {url} answered {status}, not 200."
    return None


def _seconds_option(*, zero_allowed: bool) -> "Callable[[str], float]":
    """An argparse type for a number of seconds above 0 (or, `zero_allowed`, of 0 or more)."""
    import argparse

    def read(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            value = float("nan")
        if not (value >= 0 if zero_allowed else value > 0):  # NaN fails both
            bound = "of 0 or more" if zero_allowed else "above 0"
            raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds {bound}")
        return value

    return read


def main(argv: list[str] | None = None) -> int:
    """`python -m bast.health`: the options, exit codes and messages of `panther health`."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m bast.health",
        description="Exit 0 when the app (or a heartbeat file) is healthy, 1 when not: a container HEALTHCHECK.",
    )
    parser.add_argument(
        "--url", metavar="URL", help="The app's health URL (default: http://127.0.0.1:$PORT/health, PORT 8000)."
    )
    parser.add_argument(
        "--timeout", type=_seconds_option(zero_allowed=False), default=DEFAULT_TIMEOUT, metavar="SECONDS",
        help="Seconds to wait for the app (default: 3).",
    )  # fmt: skip
    parser.add_argument(
        "--heartbeat", type=Path, metavar="PATH", help="Check a worker or scheduler heartbeat file instead of the web app."
    )
    parser.add_argument(
        "--max-age", type=_seconds_option(zero_allowed=True), default=DEFAULT_MAX_AGE, metavar="SECONDS",
        help="Seconds a heartbeat may be old (default: 60).",
    )  # fmt: skip
    options = parser.parse_args(argv)
    if options.heartbeat is not None:
        problem = check_heartbeat(options.heartbeat, options.max_age)
    else:
        problem = check_app(options.url, options.timeout)
    if problem is None:
        return 0
    print(problem, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
