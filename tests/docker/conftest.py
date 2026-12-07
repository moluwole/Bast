"""Fixtures for the `docker` tests, which build the files `panther docker` writes and run them for real.

They are skipped unless BAST_DOCKER_TESTS=1 and a Docker daemon answers, so the normal suite never
builds an image.

The generated Dockerfile is built unmodified. It installs exactly what uv.lock pins, so Bast comes from
a wheel of this checkout, served over HTTP from this machine: the project's `[tool.uv.sources] bast` is
`{ url = "http://host.docker.internal:<port>/<wheel>" }`, and every build maps that host name to this
machine (`--add-host host.docker.internal:host-gateway`).

Other work shares the Docker daemon, so every container, image, volume and Compose project is named
`bastdockertest-<random>` and removed afterwards.
"""

import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

REPOSITORY = Path(__file__).resolve().parents[2]
PREFIX = "bastdockertest"
HOST_ALIAS = "host.docker.internal"
ADD_HOST = f"{HOST_ALIAS}:host-gateway"
PANTHER = str(Path(sys.executable).with_name("panther"))

# Settings from the developer's shell that would reach `panther`, `uv` or Compose's `${...}`.
_CLEARED = (
    "VIRTUAL_ENV", "APP_KEY", "DEBUG", "DATABASE_URL", "REDIS_URL", "QUEUE_DRIVER", "STORAGE_DISK",
    "DB_PASSWORD", "DB_ROOT_PASSWORD", "REDIS_PASSWORD", "S3_SECRET",
)  # fmt: skip


def _unavailable() -> str | None:
    """Why the docker tests cannot run here, or None when they can."""
    if os.environ.get("BAST_DOCKER_TESTS") != "1":
        return "BAST_DOCKER_TESTS is not 1"
    if shutil.which("docker") is None:
        return "there is no docker command"
    try:
        answer = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, timeout=60, check=False
        )
    except subprocess.TimeoutExpired:
        return "the Docker daemon did not answer within 60 s"
    return None if answer.returncode == 0 else "the Docker daemon is not running"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    docker_items = [item for item in items if item.get_closest_marker("docker")]
    if not docker_items:
        return
    if reason := _unavailable():
        skip = pytest.mark.skip(reason=f"{reason} (the docker tests build and run images)")
        for item in docker_items:
            item.add_marker(skip)


def environment(**extra: str) -> dict[str, str]:
    """This process's environment without the settings a developer's shell may hold, plus `extra`."""
    kept = {name: value for name, value in os.environ.items() if name not in _CLEARED}
    return {name: value for name, value in kept.items() if not name.startswith("COMPOSE_")} | extra


def run(
    *args: str, cwd: Path | None = None, timeout: float = 600, check: bool = True, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a command; with `check`, a non-zero exit fails the test with its output."""
    result = subprocess.run(
        args, cwd=cwd, env=env or environment(), capture_output=True, text=True, timeout=timeout, check=False
    )
    if check and result.returncode != 0:
        pytest.fail(f"`{' '.join(args)}` exited {result.returncode}:\n{result.stdout}\n{result.stderr}")
    return result


PULL_LIMIT_PATTERNS = ("429 Too Many Requests", "toomanyrequests")
"""How a registry's pull rate limit shows in `docker build` and `docker compose up` output."""
_PULL_MARKERS = ("docker.io", "ghcr.io", "pull rate limit", "pull access")
"""What marks the line as an image pull (uv's 429 from PyPI has none of these)."""
PULL_LIMIT_SKIP = (
    "a registry refused an image pull with 429 Too Many Requests (toomanyrequests: the anonymous pull "
    "limit); this test runs where the limit is higher, such as GitHub's runners"
)


def pull_rate_limited(output: str) -> bool:
    """Whether `output` has an image pull refused for the registry's rate limit (not any other 429)."""
    return any(
        any(pattern in line for pattern in PULL_LIMIT_PATTERNS) and any(marker in line for marker in _PULL_MARKERS)
        for line in output.splitlines()
    )


def build_or_skip(*args: str, cwd: Path, timeout: float) -> None:
    """Run `docker build` or `docker compose up --build`: a pull refused for the rate limit skips the test,
    any other failure fails it with the end of the output."""
    result = run(*args, cwd=cwd, timeout=timeout, check=False)
    if result.returncode == 0:
        return
    output = result.stdout + result.stderr
    if pull_rate_limited(output):
        pytest.skip(PULL_LIMIT_SKIP)
    tail = "\n".join(output.splitlines()[-60:])  # a build's own log is long
    pytest.fail(f"`{' '.join(args)}` exited {result.returncode}:\n{tail}")


def unique_name() -> str:
    return f"{PREFIX}-{secrets.token_hex(4)}"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@dataclass(frozen=True)
class Wheel:
    """A wheel of this checkout, served over HTTP on every interface of this machine at `port`."""

    name: str
    port: int

    def url(self, host: str) -> str:
        return f"http://{host}:{self.port}/{self.name}"


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture(scope="session")
def bast_wheel(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Wheel]:
    directory = tmp_path_factory.mktemp("wheel")
    run("uv", "build", "--wheel", "--out-dir", str(directory), cwd=REPOSITORY, timeout=300)
    (wheel,) = directory.glob("*.whl")
    # Every interface: a build container reaches this machine through the Docker bridge, not loopback.
    server = ThreadingHTTPServer(("0.0.0.0", 0), partial(_QuietHandler, directory=str(directory)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Wheel(name=wheel.name, port=server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


@dataclass(frozen=True)
class Project:
    """A project made by `panther new` and `panther docker`, its uv.lock pointing at the served wheel."""

    root: Path
    name: str
    docker_output: str

    @property
    def app_key(self) -> str:
        match = re.search(r"^APP_KEY=(.+)$", (self.root / ".env").read_text(encoding="utf-8"), re.M)
        assert match, "panther new wrote no APP_KEY to .env"
        return match.group(1).strip()


_PING_JOB = '''"""A job the schedule queues every minute."""

from bast import Context, Job


class Ping(Job):
    """Does nothing: the scheduler queues it and a worker runs it."""

    policy = "public"

    async def handle(self, ctx: Context) -> None:
        return None
'''

_SCHEDULE = """from bast import Schedule, every_minutes

from actions.ping import Ping

schedule = [Schedule("ping", Ping, every_minutes(1))]
"""


def make_project(
    parent: Path, wheel: Wheel, *, features: tuple[str, ...] = (), database: str | None = None, schedule: bool = False
) -> Project:
    """`panther new`, the features, a migration (with `database`) and a schedule, then `panther docker`.

    Bast comes from the served wheel. uv cannot reach `host.docker.internal` from this machine, so the
    project is locked against 127.0.0.1 and the host name is then swapped in pyproject.toml and uv.lock
    alike (the hash of the wheel is the same). The extras are the ones `panther docker` says to add, with
    the `uv add` line it prints."""
    name = unique_name()
    run(PANTHER, "new", name, cwd=parent)
    root = parent / name
    pyproject = root / "pyproject.toml"
    source = f'bast = {{ url = "{wheel.url("127.0.0.1")}" }}'
    text, count = re.subn(r"^bast = .*$", source, pyproject.read_text(), flags=re.M)
    assert count == 1, "panther new wrote no [tool.uv.sources] bast line"
    pyproject.write_text(text)
    app_config = root / "config" / "app.py"
    chosen = f"features: list[str] = {list(features)!r}"
    text, count = re.subn(r"^features: list\[str\] = \[\]$", chosen, app_config.read_text(), flags=re.M)
    assert count == 1, "panther new wrote no `features` line"
    app_config.write_text(text)
    if schedule:
        (root / "actions" / "ping.py").write_text(_PING_JOB)
        (root / "config" / "schedule.py").write_text(_SCHEDULE)
    if "database" in features:
        scratch = parent / f"{name}-migration.db"  # outside the project: only the migration goes in the image
        run(
            PANTHER, "migration:create", "-m", "initial", cwd=root,
            env=environment(DATABASE_URL=f"sqlite+aiosqlite:///{scratch}", QUEUE_DRIVER="memory"),
        )  # fmt: skip
    docker = run(PANTHER, "docker", *(["--database", database] if database else []), cwd=root)
    advice = re.search(r"^  (uv add '[^']+')$", docker.stdout, re.M)
    if advice:
        run(*advice.group(1).replace("'", "").split(), "--no-sync", cwd=root, timeout=300)
    else:
        run("uv", "lock", cwd=root, timeout=300)
    local, alias = f"127.0.0.1:{wheel.port}", f"{HOST_ALIAS}:{wheel.port}"
    for path in (pyproject, root / "uv.lock"):
        text = path.read_text()
        assert local in text, f"{path.name} does not name the served wheel"
        path.write_text(text.replace(local, alias))
    return Project(root=root, name=name, docker_output=docker.stdout)
