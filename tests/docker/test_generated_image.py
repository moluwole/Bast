"""The Dockerfile and compose.yaml `panther docker` writes, built and run for real (`pytest -m docker`).

Skipped unless BAST_DOCKER_TESTS=1 and Docker is running (see conftest.py, which also explains where
the image gets Bast from). The CI job `docker` runs them.
"""

import json
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from .conftest import (
    ADD_HOST, PULL_LIMIT_SKIP, Project, Wheel, build_or_skip, free_port, make_project, pull_rate_limited, run,
    unique_name,
)  # fmt: skip

pytestmark = pytest.mark.docker

HEALTHY_WITHIN = 60  # seconds from `docker run` to the HEALTHCHECK passing
COMPOSE_WAIT = 180  # seconds `docker compose up --wait` gives the services to become healthy
BUILD_TIMEOUT = 1200  # a cold build on a loaded machine


def _health(container: str) -> str:
    return run("docker", "inspect", "-f", "{{.State.Health.Status}}", container).stdout.strip()


@contextmanager
def _container(image: str, *args: str) -> Generator[str]:
    """A detached container of `image`, removed afterwards; `args` go before the image."""
    name = unique_name()
    run("docker", "run", "-d", "--name", name, *args, image)
    try:
        yield name
    finally:
        run("docker", "rm", "-f", name, check=False)


def _wait_healthy(container: str) -> None:
    deadline = time.monotonic() + HEALTHY_WITHIN
    while (status := _health(container)) != "healthy" and time.monotonic() < deadline:
        time.sleep(1)
    logs = run("docker", "logs", container, check=False)
    assert status == "healthy", f"health is {status!r} after {HEALTHY_WITHIN} s:\n{logs.stdout}{logs.stderr}"


FAKE_SECRET = "fake-secret-3f9c2a7d"
# Files a developer has in a project that the generated .dockerignore must keep out of the image.
KEPT_OUT = {
    "compose.override.yaml": f"services:\n  app:\n    environment:\n      MAIL_PASSWORD: {FAKE_SECRET}\n",
    "docker-compose.yml": f"# {FAKE_SECRET}\n",
    "id_ed25519": f"{FAKE_SECRET}\n",
    "config/.netrc": f"machine example.com password {FAKE_SECRET}\n",
    "config/credentials.json": f'{{"key": "{FAKE_SECRET}"}}\n',
    "debug.log": f"{FAKE_SECRET}\n",
    ".claude/settings.local.json": f'{{"token": "{FAKE_SECRET}"}}\n',
}


@pytest.fixture(scope="module")
def plain_project(tmp_path_factory: pytest.TempPathFactory, bast_wheel: Wheel) -> Project:
    """A project with no features, as `panther new` makes it (with its .env, which must stay out of the image),
    plus a compose.override.yaml and credential files that must stay out too."""
    project = make_project(tmp_path_factory.mktemp("plain"), bast_wheel)
    assert (project.root / ".env").is_file()
    for name, text in KEPT_OUT.items():
        (project.root / name).parent.mkdir(parents=True, exist_ok=True)
        (project.root / name).write_text(text)
    return project


@pytest.fixture(scope="module")
def image(plain_project: Project) -> Generator[str]:
    """The generated Dockerfile, built as it is."""
    tag = f"{plain_project.name}:test"
    build = ("docker", "build", "--add-host", ADD_HOST, "-t", tag, ".")
    build_or_skip(*build, cwd=plain_project.root, timeout=BUILD_TIMEOUT)
    try:
        yield tag
    finally:
        run("docker", "rmi", "-f", tag, check=False)


def test_image_runs_as_non_root_without_env(image: str) -> None:
    assert run("docker", "run", "--rm", image, "id", "-u").stdout.strip() == "10001"
    # The project directory has a .env (with APP_KEY); .dockerignore keeps it out of the image.
    assert run("docker", "run", "--rm", image, "test", "-e", "/app/.env", check=False).returncode == 1


def test_image_leaves_out_compose_files_and_credentials(image: str) -> None:
    paths = " ".join(f"/app/{name}" for name in KEPT_OUT)
    found = run("docker", "run", "--rm", image, "sh", "-c", f"for f in {paths}; do [ -e $f ] && echo $f; done; true")
    assert found.stdout.strip() == ""
    secret = run("docker", "run", "--rm", image, "grep", "-rl", FAKE_SECRET, "/app", check=False)
    assert secret.returncode == 1 and secret.stdout == "", secret.stdout  # 1: not found anywhere


def test_image_listens_on_and_checks_the_platform_port(image: str, plain_project: Project) -> None:
    """A platform's PORT moves both the server and the HEALTHCHECK."""
    port = "9000"
    options = ("-e", f"APP_KEY={plain_project.app_key}", "-e", f"PORT={port}", "-p", f"127.0.0.1::{port}")
    with _container(image, *options) as container:
        _wait_healthy(container)
        address = run("docker", "port", container, f"{port}/tcp").stdout.splitlines()[0]
        assert httpx.get(f"http://{address}/health", timeout=10).status_code == 200


def test_image_becomes_healthy(image: str, plain_project: Project) -> None:
    with _container(image, "-e", f"APP_KEY={plain_project.app_key}", "-p", "127.0.0.1::8000") as container:
        _wait_healthy(container)
        address = run("docker", "port", container, "8000/tcp").stdout.splitlines()[0]
        response = httpx.get(f"http://{address}/health", timeout=10)
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}


# --- Compose -----------------------------------------------------------------------------------------

_OVERRIDE = """services:
  app:
    build:
      context: .
      extra_hosts:
        - "{add_host}"
    ports: !override
      - "127.0.0.1::8000"
{storage}"""

# Signs an upload link with the app's own default disk, inside the app container.
_SIGN = """
import asyncio, json
from app import app
from bast.storage import close, disk

async def main():
    link = await disk().upload_link("e2e/hello.txt", content_type="text/plain", max_bytes=1024, size=5)
    print(json.dumps({"url": link.url, "method": link.method, "headers": dict(link.headers), "fields": link.fields}))
    await close()

asyncio.run(main())
"""

_READ = """
import asyncio
from app import app
from bast.storage import close, disk

async def main():
    print((await disk().read("e2e/hello.txt")).decode())
    await close()

asyncio.run(main())
"""


@contextmanager
def _stack(project: Project) -> Generator[list[str]]:
    """The project's compose.yaml up (built, every service healthy or done), then torn down with its volumes
    and image. Yields the `docker compose -p <name>` command to run more against it.

    A compose.override.yaml, the developer's own file, publishes the app and s3 on free ports (the generated
    8000 and 8333 may be taken on a shared machine), points the links the app signs at that s3 port, and
    maps host.docker.internal for the build. compose.yaml itself is used as written."""
    storage = ""
    if "\n  s3:\n" in (project.root / "compose.yaml").read_text():
        port = free_port()
        storage = (
            f'    environment:\n      SPACES_PUBLIC_ENDPOINT: "http://localhost:{port}"\n'
            f'  s3:\n    ports: !override\n      - "127.0.0.1:{port}:8333"\n'
        )
    (project.root / "compose.override.yaml").write_text(_OVERRIDE.format(add_host=ADD_HOST, storage=storage))
    compose = ["docker", "compose", "-p", project.name]
    try:
        up = run(
            *compose, "up", "-d", "--build", "--wait", "--wait-timeout", str(COMPOSE_WAIT),
            cwd=project.root, timeout=BUILD_TIMEOUT + COMPOSE_WAIT, check=False,
        )  # fmt: skip
        if up.returncode != 0:
            output = up.stdout + up.stderr
            if pull_rate_limited(output):
                pytest.skip(PULL_LIMIT_SKIP)
            logs = run(*compose, "logs", "--no-color", "--tail", "50", cwd=project.root, check=False)
            tail = "\n".join(output.splitlines()[-40:])  # the build's own log is long
            pytest.fail(f"`docker compose up` exited {up.returncode}:\n{tail}\n{logs.stdout}")
        yield compose
    finally:
        run(*compose, "down", "-v", "--rmi", "local", "--timeout", "10", cwd=project.root, check=False, timeout=300)
        run("docker", "rmi", "-f", f"{project.name}:dev", check=False)


def _services(compose: list[str], root: Path) -> dict[str, dict[str, object]]:
    """Each service's container as `docker compose ps --all` reports it (one JSON object per line)."""
    lines = run(*compose, "ps", "--all", "--format", "json", cwd=root).stdout.splitlines()
    containers = [json.loads(line) for line in lines if line.strip()]
    return {container["Service"]: container for container in containers}


def _check_full_stack(tmp_path: Path, wheel: Wheel, database: str) -> None:
    project = make_project(
        tmp_path, wheel, features=("database", "auth", "jobs", "storage"), database=database, schedule=True
    )
    with _stack(project) as compose:
        services = _services(compose, project.root)
        for service in ("app", "worker", "scheduler", "db", "redis", "s3"):
            assert services[service]["Health"] == "healthy", (service, services[service])
        for service in ("migrate", "s3-bucket"):
            assert (services[service]["State"], services[service]["ExitCode"]) == ("exited", 0), services[service]

        app = run(*compose, "port", "app", "8000", cwd=project.root).stdout.strip()
        registered = httpx.post(
            f"http://{app}/api/auth/register",
            json={"email": "ada@example.com", "password": "correct horse battery staple", "name": "Ada"},
            timeout=30,
        )
        assert registered.is_success, registered.text

        # An upload link the app signs (an S3 presigned POST or PUT) works from this machine.
        signed = run(*compose, "exec", "-T", "app", "python", "-c", _SIGN, cwd=project.root)
        link = json.loads(signed.stdout)
        if link["method"] == "POST":
            uploaded = httpx.post(
                link["url"], data=link["fields"], files={"file": ("hello.txt", b"hello", "text/plain")}, timeout=30
            )
        else:
            uploaded = httpx.put(link["url"], content=b"hello", headers=link["headers"], timeout=30)
        assert uploaded.is_success, uploaded.text
        read = run(*compose, "exec", "-T", "app", "python", "-c", _READ, cwd=project.root)
        assert read.stdout.strip() == "hello"


def test_compose_stack_comes_up(tmp_path: Path, bast_wheel: Wheel) -> None:
    _check_full_stack(tmp_path, bast_wheel, "postgres")


def test_compose_mysql_comes_up(tmp_path: Path, bast_wheel: Wheel) -> None:
    _check_full_stack(tmp_path, bast_wheel, "mysql")
