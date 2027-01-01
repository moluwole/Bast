"""`panther docker` writes a Dockerfile, a .dockerignore and a compose.yaml that match the app's features."""

import os
import re
import shlex
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from click.testing import CliRunner

from bast.cli import main
from bast.docker import (  # pyright: ignore[reportPrivateUsage]
    _INCLUDED_EXTRAS,
    bast_specifier,
    missing_extras,
    needs_git,
    render,
    required_extras,
    schedule_is_empty,
    storage_disk_snippet,
)
from bast.errors import ConfigurationError
from bast.settings import Settings
from bast.storage.disks import build_disks

ROOT = Path(__file__).resolve().parents[1]
PINNED = re.compile(r"^[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}$")
SEAWEEDFS = re.search(r"chrislusf/seaweedfs@(sha256:[0-9a-f]{64})", (ROOT / "scripts" / "test-s3").read_text())
FILES = ("Dockerfile", ".dockerignore", "compose.yaml")

runner = CliRunner()


def _files(
    *features: str,
    database: str = "postgres",
    has_schedule: bool = False,
    has_storage_config: bool = False,
    has_cache_config: bool = False,
    project: str = "app",
    git: bool = True,
) -> dict[str, str]:
    return render(
        features,
        database=database,  # pyright: ignore[reportArgumentType]
        has_schedule=has_schedule,
        has_storage_config=has_storage_config,
        has_cache_config=has_cache_config,
        project=project,
        git=git,
    )


def _compose(*features: str, **options: Any) -> dict[str, Any]:
    return cast("dict[str, Any]", yaml.safe_load(_files(*features, **options)["compose.yaml"]))


def _services(*features: str, **options: Any) -> dict[str, Any]:
    return cast("dict[str, Any]", _compose(*features, **options)["services"])


def _stages(dockerfile: str) -> list[list[str]]:
    """The Dockerfile's instructions (continuation lines joined), split into stages at each FROM."""
    joined = re.sub(r"\\\n", " ", dockerfile)
    lines = [line.strip() for line in joined.splitlines() if line.strip() and not line.strip().startswith("#")]
    stages: list[list[str]] = []
    for line in lines:
        if line.upper().startswith("FROM "):
            stages.append([])
        assert stages, f"an instruction before the first FROM: {line}"
        stages[-1].append(line)
    return stages


# The Dockerfile


def test_dockerfile_is_multistage_non_root_and_pinned() -> None:
    dockerfile = _files()["Dockerfile"]
    stages = _stages(dockerfile)
    assert len(stages) >= 2
    names: set[str] = set()
    for stage in stages:
        words = stage[0].split()
        assert PINNED.match(words[1]), words[1]
        if len(words) == 4 and words[2].upper() == "AS":
            names.add(words[3])
        for line in stage:
            for source in re.findall(r"--from=(\S+)", line):
                assert source in names or PINNED.match(source), source
    final = stages[-1]
    assert any(re.fullmatch(r"USER 10001(:10001)?", line) for line in final)
    healthcheck = next(line for line in final if line.startswith("HEALTHCHECK"))
    # The light entry point, not `panther health`, which loads the whole CLI first.
    assert healthcheck.endswith('CMD ["python", "-m", "bast.health"]')
    assert "--timeout=5s" in healthcheck
    assert "--start-period=" in healthcheck
    assert "--start-interval=1s" in healthcheck
    # No --port: `panther run` listens on PORT when a platform sets it, where the health check looks.
    assert 'CMD ["panther", "run", "--host", "0.0.0.0"]' in final
    assert "EXPOSE 8000" in final
    assert "uv sync --locked --no-dev" in dockerfile
    assert not any("uv" in source for line in final for source in re.findall(r"--from=(\S+)", line))
    assert not any(re.search(r"\buv\b", line) for line in final if not line.startswith(("ENV", "COPY --from=build")))


def test_dockerfile_installs_dependencies_before_copying_the_project() -> None:
    build = _stages(_files()["Dockerfile"])[-2]
    text = "\n".join(build)
    assert "UV_COMPILE_BYTECODE=1" in text
    assert "UV_LINK_MODE=copy" in text
    assert "UV_PYTHON_DOWNLOADS=0" in text
    dependencies = next(i for i, line in enumerate(build) if "--no-install-project" in line)
    project = build.index("COPY . .")
    assert dependencies < project
    assert "--mount=type=cache" in build[dependencies]


def test_dockerfile_runs_with_the_virtualenv_on_path() -> None:
    final = "\n".join(_stages(_files()["Dockerfile"])[-1])
    assert 'PATH="/opt/venv/bin:$PATH"' in final
    assert "PYTHONDONTWRITEBYTECODE=1" in final
    assert "PYTHONUNBUFFERED=1" in final


def test_dockerfile_copies_the_virtualenv_and_the_code_in_separate_layers() -> None:
    """A code-only change re-ships only the small code layer: the virtualenv's layer comes first and stays."""
    build, final = _stages(_files()["Dockerfile"])[-2:]
    assert "UV_PROJECT_ENVIRONMENT=/opt/venv" in "\n".join(build)
    copies = [line for line in final if line.startswith("COPY --from=build")]
    assert copies == ["COPY --from=build /opt/venv /opt/venv", "COPY --from=build /app /app"]
    # Nothing runs after the code is copied, so a code change makes exactly one new layer.
    after = final[final.index(copies[-1]) + 1 :]
    assert not [line for line in after if line.startswith(("RUN", "COPY", "ADD"))]
    storage = next(line for line in final if "/app/storage" in line)
    assert final.index(storage) < final.index(copies[0])


def test_dockerignore_keeps_env_out() -> None:
    lines = _files()[".dockerignore"].splitlines()
    for pattern in (".env", ".env.*", "!.env.example", ".venv", ".git", "*.db", "tests", "Dockerfile", "compose*.y*ml"):
        assert pattern in lines, pattern
    assert lines.index("!.env.example") > lines.index(".env.*")
    assert "uv.lock" not in lines
    assert "pyproject.toml" not in lines
    assert "migrations" not in lines  # `migrate` runs them from the image


def test_dockerignore_keeps_credentials_out() -> None:
    lines = _files()[".dockerignore"].splitlines()
    for pattern in (".envrc", ".netrc", ".aws", ".ssh", "*.pem", "*.key", "**/*.pem", "**/*.key"):
        assert pattern in lines, pattern


@pytest.mark.parametrize(
    "pattern",
    [
        # Compose files: compose.override.yaml is where the docs send a developer's own settings and keys.
        "compose*.y*ml", "docker-compose*.y*ml",
        # Credential files, at the top and nested.
        "**/.git-credentials", "**/.pypirc", "**/.npmrc", "**/.docker", "**/id_rsa*", "**/id_ed25519*", "**/id_ecdsa*",
        "**/*.p12", "**/*.pfx", "**/credentials.json", "**/.netrc", "**/.envrc", "**/.aws", "**/.ssh",
        # Local databases, at the top and nested.
        "**/*.db", "**/*.db-*", "**/*.sqlite3", "**/*.sqlite",
        # Tool state and logs.
        ".claude", "**/.claude", "**/*.log",
    ],
)  # fmt: skip
def test_dockerignore_keeps_compose_files_credentials_and_logs_out(pattern: str) -> None:
    assert pattern in _files()[".dockerignore"].splitlines()


# compose.yaml


def test_compose_for_no_features() -> None:
    services = _services()
    assert set(services) == {"app"}
    app = services["app"]
    assert app["ports"] == ["127.0.0.1:8000:8000"]
    assert app["environment"]["APP_KEY"].startswith("${APP_KEY:?")
    assert app["build"] == "."


@pytest.mark.parametrize(
    ("database", "image", "scheme"),
    [("postgres", "postgres:", "postgresql+asyncpg://"), ("mysql", "mysql:", "mysql+asyncmy://")],
)
def test_compose_database(database: str, image: str, scheme: str) -> None:
    services = _services("database", database=database)
    assert set(services) == {"app", "db", "migrate"}
    db = services["db"]
    assert db["image"].startswith(image)
    assert PINNED.match(db["image"])
    assert "healthcheck" in db
    migrate = services["migrate"]
    assert migrate["command"] == ["panther", "migration:run"]
    assert migrate["depends_on"]["db"]["condition"] == "service_healthy"
    app = services["app"]
    assert app["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    for service in (app, migrate):
        environment = service["environment"]
        assert environment["DATABASE_URL"].startswith(scheme)
        assert "@db:" in environment["DATABASE_URL"]
        assert float(environment["DATABASE_LOCK_TIMEOUT"]) > 0
    assert "${DB_PASSWORD:-change-me}" in app["environment"]["DATABASE_URL"]
    assert "db" in _compose("database", database=database)["volumes"]


def test_compose_publishes_only_the_app_and_s3_on_localhost() -> None:
    services = _services("database", "auth", "jobs", "storage", "rate_limits", has_schedule=True)
    published = {name: service["ports"] for name, service in services.items() if "ports" in service}
    assert published == {"app": ["127.0.0.1:8000:8000"], "s3": ["127.0.0.1:8333:8333"]}


def test_compose_jobs() -> None:
    services = _services("jobs")
    assert set(services) == {"app", "redis", "worker"}
    redis = services["redis"]
    assert PINNED.match(redis["image"])
    assert "healthcheck" in redis
    worker = services["worker"]
    assert worker["command"][:2] == ["panther", "worker"]
    heartbeat = worker["command"][worker["command"].index("--heartbeat") + 1]
    test = worker["healthcheck"]["test"]
    assert test[:5] == ["CMD", "python", "-m", "bast.health", "--heartbeat"]
    assert test[5] == heartbeat
    assert worker["healthcheck"]["start_interval"] == "1s"
    assert worker["depends_on"]["redis"]["condition"] == "service_healthy"
    for service in (services["app"], worker):
        assert service["environment"]["QUEUE_DRIVER"] == "redis"
        assert service["environment"]["REDIS_URL"].startswith("redis://")
        assert "@redis:6379" in service["environment"]["REDIS_URL"]
    assert services["app"]["depends_on"]["redis"]["condition"] == "service_healthy"


def test_compose_scheduler_only_with_a_schedule() -> None:
    services = _services("jobs", has_schedule=True)
    assert set(services) == {"app", "redis", "worker", "scheduler"}
    scheduler = services["scheduler"]
    assert scheduler["command"][:2] == ["panther", "scheduler"]
    heartbeat = scheduler["command"][scheduler["command"].index("--heartbeat") + 1]
    assert scheduler["healthcheck"]["test"][:5] == ["CMD", "python", "-m", "bast.health", "--heartbeat"]
    assert scheduler["healthcheck"]["test"][5] == heartbeat
    assert scheduler["healthcheck"]["start_interval"] == "1s"
    worker = services["worker"]["command"]
    assert heartbeat != worker[worker.index("--heartbeat") + 1]  # each its own file
    assert "scheduler" not in _services("jobs", has_schedule=False)
    assert set(_services(has_schedule=True)) == {"app"}  # a schedule without jobs runs nothing


def test_compose_jobs_with_a_database_wait_for_the_migrations() -> None:
    services = _services("database", "jobs", has_schedule=True)
    for name in ("worker", "scheduler"):
        assert services[name]["depends_on"]["migrate"]["condition"] == "service_completed_successfully"


def test_compose_rate_limits_alone_adds_redis_without_worker() -> None:
    services = _services("rate_limits")
    assert set(services) == {"app", "redis"}
    environment = services["app"]["environment"]
    assert environment["RATE_LIMIT_STORE"] == "redis"
    assert "@redis:6379" in environment["REDIS_URL"]
    assert "QUEUE_DRIVER" not in environment


def test_compose_cache_alone_adds_redis_without_worker() -> None:
    # CACHE_STORE's default is redis: a stack with the cache feature gets the server and its address.
    services = _services("cache")
    assert set(services) == {"app", "redis"}
    environment = services["app"]["environment"]
    assert environment["CACHE_STORE"] == "redis"
    assert "@redis:6379" in environment["REDIS_URL"]
    assert "QUEUE_DRIVER" not in environment
    assert services["app"]["depends_on"]["redis"]["condition"] == "service_healthy"


def test_compose_realtime_alone_adds_redis_without_worker() -> None:
    # REALTIME_BROKER's default is redis: pushes fan out across the app's processes through it.
    services = _services("realtime")
    assert set(services) == {"app", "redis"}
    environment = services["app"]["environment"]
    assert environment["REALTIME_BROKER"] == "redis"
    assert "@redis:6379" in environment["REDIS_URL"]
    assert "QUEUE_DRIVER" not in environment
    assert services["app"]["depends_on"]["redis"]["condition"] == "service_healthy"


def test_compose_cache_with_config_leaves_the_store_to_it() -> None:
    # config/cache.py names its own stores: CACHE_STORE=redis would name none of them and stop the app.
    services = _services("cache", has_cache_config=True)
    assert set(services) == {"app", "redis"}
    environment = services["app"]["environment"]
    assert "CACHE_STORE" not in environment
    assert "@redis:6379" in environment["REDIS_URL"]  # a redis-driver store there falls back to REDIS_URL


def test_compose_storage_without_config() -> None:
    assert SEAWEEDFS is not None
    compose = _compose("storage")
    services = compose["services"]
    assert set(services) == {"app", "s3", "s3-bucket"}
    s3 = services["s3"]
    assert s3["image"].startswith("chrislusf/seaweedfs:")
    assert s3["image"].endswith("@" + SEAWEEDFS.group(1))
    assert "-s3" in s3["command"]
    assert "healthcheck" in s3
    bucket = services["s3-bucket"]
    assert bucket["image"] == s3["image"]
    assert bucket["depends_on"]["s3"]["condition"] == "service_healthy"
    assert bucket["restart"] == "no"
    environment = services["app"]["environment"]
    assert environment["STORAGE_DISK"] == "spaces"
    assert environment["SPACES_ENDPOINT"] == "http://s3:8333"
    assert environment["SPACES_PUBLIC_ENDPOINT"] == "http://localhost:8333"
    assert environment["SPACES_PATH_STYLE"] == "true"
    assert environment["SPACES_REGION"] == "us-east-1"
    assert environment["STORAGE_ALLOW_HTTP_ENDPOINT"] == "true"
    assert environment["DEBUG"] == "true"
    assert environment["SPACES_KEY"] == s3["environment"]["AWS_ACCESS_KEY_ID"]
    assert environment["SPACES_SECRET"] == s3["environment"]["AWS_SECRET_ACCESS_KEY"]
    assert environment["SPACES_BUCKET"] in " ".join(bucket["command"])
    assert services["app"]["depends_on"]["s3-bucket"]["condition"] == "service_completed_successfully"
    assert "s3" in compose["volumes"]


def test_compose_storage_with_config_sets_no_storage_env() -> None:
    services = _services("storage", has_storage_config=True)
    assert set(services) == {"app", "s3", "s3-bucket"}
    environment = services["app"]["environment"]
    assert not [name for name in environment if name == "STORAGE_DISK" or name.startswith("SPACES_")]
    assert environment["DEV_S3_ENDPOINT"] == "http://s3:8333"
    assert environment["DEV_S3_PUBLIC_ENDPOINT"] == "http://localhost:8333"
    assert environment["DEV_S3_KEY"] == services["s3"]["environment"]["AWS_ACCESS_KEY_ID"]
    assert environment["DEV_S3_SECRET"] == services["s3"]["environment"]["AWS_SECRET_ACCESS_KEY"]
    assert environment["DEV_S3_BUCKET"] in " ".join(services["s3-bucket"]["command"])
    assert not [name for name in _services("storage")["app"]["environment"] if name.startswith("DEV_S3_")]
    assert environment["STORAGE_ALLOW_HTTP_ENDPOINT"] == "true"  # a disk pointed at http://s3:8333 needs it
    assert environment["DEBUG"] == "true"


def test_compose_services_from_the_app_image_share_one_environment() -> None:
    services = _services("database", "jobs", "storage", "rate_limits", has_schedule=True)
    own = [name for name, service in services.items() if service.get("image") == "app:dev"]
    assert sorted(own) == ["app", "migrate", "scheduler", "worker"]
    # One build: `app` builds the image, the others run it and never try to pull it.
    assert [name for name, service in services.items() if "build" in service] == ["app"]
    assert all(services[name]["pull_policy"] == "never" for name in own if name != "app")
    environments = [services[name]["environment"] for name in own]
    assert all(environment == environments[0] for environment in environments)


def test_compose_app_keeps_the_image_healthcheck() -> None:
    """The app's check (and its 1 s start interval) is the image's HEALTHCHECK; compose.yaml does not repeat it."""
    assert "healthcheck" not in _services()["app"]


def test_compose_services_from_the_app_image_are_hardened() -> None:
    services = _services("database", "jobs", has_schedule=True)
    for name in ("app", "migrate", "worker", "scheduler"):
        assert services[name]["security_opt"] == ["no-new-privileges:true"], name
        assert services[name]["cap_drop"] == ["ALL"], name
    for name in ("db", "redis"):  # their images need their own capabilities (to change user at start)
        assert "cap_drop" not in services[name], name


def test_compose_one_shot_services_have_no_web_healthcheck() -> None:
    services = _services("database", "storage")
    assert services["migrate"]["healthcheck"] == {"disable": True}
    assert services["migrate"]["restart"] == "no"


@pytest.mark.parametrize(("project", "image"), [("shop", "shop:dev"), ("My Shop_2", "my-shop-2:dev"), ("--", "app:dev")])
def test_compose_image_is_named_for_the_project(project: str, image: str) -> None:
    services = _services("jobs", project=project)
    assert services["app"]["image"] == services["worker"]["image"] == image


def test_every_compose_image_is_pinned() -> None:
    services = _services("database", "jobs", "storage", "rate_limits", has_schedule=True)
    images = [service["image"] for service in services.values() if service["image"] != "app:dev"]
    assert images
    assert all(PINNED.match(image) for image in images), images


def test_compose_dev_passwords_are_change_me_defaults() -> None:
    text = _files("database", "jobs", "storage", database="mysql")["compose.yaml"]
    assert "${DB_PASSWORD:-change-me}" in text
    assert "${REDIS_PASSWORD:-change-me}" in text
    assert "${S3_SECRET:-change-me}" in text


# Extras


def test_required_extras() -> None:
    features = ("database", "auth", "jobs", "storage", "observability", "mcp", "rate_limits")
    assert required_extras(features, "postgres") == {"postgres", "auth", "jobs", "s3", "otel", "mcp", "rate-limits"}
    assert required_extras(features, "mysql") == {"mysql", "auth", "jobs", "s3", "otel", "mcp", "rate-limits"}
    assert required_extras(("cache",), "postgres") == {"cache"}  # the redis client its default store needs
    assert required_extras(("views",), "sqlite") == {"views"}  # Jinja2; templates/ and static/ ship with COPY . .
    assert required_extras(("database", "auth", "mcp", "oauth"), "sqlite") == {"sqlite", "auth", "mcp", "oauth"}
    assert required_extras((), "postgres") == set()
    assert required_extras(("mail", "audit"), "postgres") == set()  # audit only with database, which it needs


PYPROJECT = """\
[project]
name = "shop"
version = "0.1.0"
dependencies = [{dependency}]
"""
SOURCES = """
[tool.uv.sources]
bast = { git = "https://github.com/moluwole/Bast", branch = "main" }
"""


def _closures(optional: dict[str, list[str]]) -> dict[str, set[str]]:
    """Each extra's Bast extras, directly or through another (`Bast[postgres]` inside `all`)."""
    direct = {
        extra: {
            name.strip().lower()
            for requirement in requirements
            if (match := re.match(r"\s*bast\[([^\]]*)\]", requirement, re.IGNORECASE))
            for name in match.group(1).split(",")
        }
        for extra, requirements in optional.items()
    }
    closures: dict[str, set[str]] = {}
    for extra in direct:
        seen: set[str] = set()
        todo = list(direct[extra])
        while todo:
            name = todo.pop()
            if name not in seen:
                seen.add(name)
                todo += direct.get(name, set())
        closures[extra] = seen
    return closures


def test_included_extras_match_the_pyproject() -> None:
    import tomllib

    optional = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]
    expected = {extra: included for extra, included in _closures(optional).items() if included}
    assert _INCLUDED_EXTRAS == expected


@pytest.mark.parametrize(
    ("dependency", "needed", "missing"),
    [
        ('"Bast[sqlite]"', {"postgres", "jobs"}, {"postgres", "jobs"}),
        ('"Bast[sqlite,jobs]"', {"postgres", "jobs"}, {"postgres"}),
        ('"bast[Postgres, JOBS]"', {"postgres", "jobs"}, set()),
        ('"Bast[rate_limits]"', {"rate-limits"}, set()),  # extras are normalised (PEP 685)
        ('"Bast[all]"', {"postgres", "jobs", "s3", "otel", "mcp", "rate-limits", "auth", "cache"}, set()),
        ('"Bast"', {"jobs"}, {"jobs"}),
        ('"Bast >= 2.0; python_version >= \\"3.12\\""', {"jobs"}, {"jobs"}),
        ('"httpx", "Bast[jobs] @ git+https://github.com/moluwole/Bast"', {"jobs"}, set()),
        ('"httpx"', {"jobs"}, {"jobs"}),
        ("", set(), set()),
    ],
)
def test_missing_extras(dependency: str, needed: set[str], missing: set[str]) -> None:
    assert missing_extras(PYPROJECT.format(dependency=dependency), needed) == missing


GIT_INSTALL = "apt-get install -y --no-install-recommends git"


def test_the_dockerfile_installs_git_only_when_asked() -> None:
    with_git = _files(git=True)["Dockerfile"]
    without = _files(git=False)["Dockerfile"]
    assert GIT_INSTALL in with_git
    assert "apt-get" not in without and "git" not in without.split("# Run:")[0].replace(".gitignore", "")
    assert without.replace("\n\n\n", "\n\n") == without  # no blank hole where the block was
    for text in (with_git, without):  # the rest is the same
        assert "uv sync --locked --no-dev --no-install-project" in text
        assert 'CMD ["panther", "run", "--host", "0.0.0.0"]' in text


@pytest.mark.parametrize(
    ("dependency", "sources", "lock", "git"),
    [
        ('"Bast[sqlite]==2.0.0a1"', "", None, False),  # from PyPI
        ('"Bast[sqlite]==2.0.0a1"', "", 'version = 1\n[[package]]\nname = "bast"\nsource = { registry = "https://pypi.org/simple" }\n', False),
        ('"Bast[sqlite]"', SOURCES, None, True),  # a git source
        ('"Bast[sqlite]"', '\n[tool.uv.sources]\nbast = [{ git = "https://github.com/moluwole/Bast", marker = "sys_platform == \'linux\'" }]\n', None, True),
        ('"Bast[sqlite]"', '\n[tool.uv.sources]\nbast = { url = "https://example.com/bast.whl" }\n', None, False),
        ('"Bast[sqlite]"', '\n[tool.uv.sources]\nbast = { path = "../Bast" }\n', None, False),
        ('"Bast[jobs] @ git+https://github.com/moluwole/Bast"', "", None, True),  # a direct git reference
        ('"Bast[jobs] @ GIT+https://github.com/moluwole/Bast"', "", None, True),
        ('"Bast[sqlite]==2.0.0a1", "lib @ git+https://example.com/lib"', "", None, True),  # another git dependency
        ('"Bast[sqlite]==2.0.0a1"', '\n[project.optional-dependencies]\nx = ["lib @ git+https://example.com/lib"]\n', None, True),
        ('"Bast[sqlite]==2.0.0a1"', '\n[tool.uv.sources]\nlib = { git = "https://example.com/lib" }\n', None, True),
        ('"Bast[sqlite]==2.0.0a1"', "", 'version = 1\n[[package]]\nname = "lib"\nsource = { git = "https://example.com/lib?rev=x#abc" }\n', True),
        ('"Bast[sqlite]==2.0.0a1"', "", "not = [toml", True),  # an unreadable lock: keep git
    ],
)
def test_needs_git(dependency: str, sources: str, lock: str | None, git: bool) -> None:
    assert needs_git(PYPROJECT.format(dependency=dependency) + sources, lock) is git


@pytest.mark.parametrize(
    ("dependency", "specifier"),
    [
        ('"Bast[sqlite]==2.0.0a1"', "==2.0.0a1"),
        ('"bast [sqlite, jobs] == 2.0.0a1"', "==2.0.0a1"),
        ('"Bast>=2.0.0a1,<3; python_version >= \\"3.12\\""', ">=2.0.0a1,<3"),
        ('"Bast[jobs] @ git+https://github.com/moluwole/Bast"', "@ git+https://github.com/moluwole/Bast"),
        ('"Bast[sqlite]"', None),
        ('"Bast"', None),
        ('"Bast; python_version >= \\"3.12\\""', None),
        ('"httpx==1.0"', None),
        ("", None),
    ],
)
def test_bast_specifier(dependency: str, specifier: str | None) -> None:
    assert bast_specifier(PYPROJECT.format(dependency=dependency)) == specifier


SCHEDULE = """from bast import Schedule, every_minutes

from actions.ping import Ping

schedule = [Schedule("ping", Ping, every_minutes(1))]
"""


@pytest.mark.parametrize(
    "source",
    [
        "schedule = []\n",
        "schedule: list[object] = []\n",
        "schedule = ()\n",
        "from bast import Schedule\n\n# nothing yet\n",
        "",
    ],
)
def test_a_schedule_without_entries(source: str) -> None:
    assert schedule_is_empty(source)


@pytest.mark.parametrize(
    "source",
    [
        SCHEDULE,
        "schedule = []\nschedule.append(make())\n",
        "schedule = []\nschedule += more\n",
        "from elsewhere import schedule\n",
        "schedule = build()\n",
        "schedule = [\n",  # not Python: `panther docker` cannot tell, so it keeps the scheduler
    ],
)
def test_a_schedule_with_entries_or_that_cannot_be_told(source: str) -> None:
    assert not schedule_is_empty(source)


# The command


@pytest.fixture(autouse=True)
def _isolated_config() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    def purge() -> None:
        for name in [n for n in sys.modules if n.split(".")[0] == "config"]:
            del sys.modules[name]

    purge()
    yield
    purge()


def _project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    features: list[str],
    *,
    dependency: str = "Bast[sqlite]",
    lock: bool | str = True,
    sources: bool = True,
) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text(f"features = {features!r}\n")
    (tmp_path / "pyproject.toml").write_text(PYPROJECT.format(dependency=f'"{dependency}"') + (SOURCES if sources else ""))
    if lock:
        (tmp_path / "uv.lock").write_text(lock if isinstance(lock, str) else "version = 1\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_docker_writes_three_files_and_refuses_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, [])
    first = runner.invoke(main, ["docker"])
    assert first.exit_code == 0, first.output
    for name in FILES:
        assert (root / name).read_text() == render((), database="postgres", has_schedule=False, has_storage_config=False, project="shop")[name]
    (root / "Dockerfile").write_text("# edited\n")
    second = runner.invoke(main, ["docker"])
    assert second.exit_code != 0
    for name in FILES:
        assert name in second.output
    assert "--force" in second.output
    assert (root / "Dockerfile").read_text() == "# edited\n"
    forced = runner.invoke(main, ["docker", "--force"])
    assert forced.exit_code == 0, forced.output
    assert (root / "Dockerfile").read_text().startswith("# ")
    assert (root / "Dockerfile").read_text() != "# edited\n"


def test_docker_refuses_when_any_one_file_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, [])
    (root / "compose.yaml").write_text("services: {}\n")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code != 0
    assert "compose.yaml" in result.output
    assert not (root / "Dockerfile").exists()
    assert not (root / ".dockerignore").exists()


def test_docker_refuses_a_symbolic_link_even_with_force(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, [])
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n")
    (root / "Dockerfile").symlink_to(outside)
    result = runner.invoke(main, ["docker", "--force"])
    assert result.exit_code != 0
    assert "symbolic link" in result.output
    assert outside.read_text() == "keep\n"


def test_docker_outside_a_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 1
    assert "config/app.py" in result.output
    assert "project" in result.output
    assert not any(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("features = 'database'\n", "features must be a list"),
        ("features = [\n", "Reading config/app.py failed"),
        ("raise RuntimeError('boom')\n", "Reading config/app.py failed"),
    ],
)
def test_docker_bad_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, expected: str) -> None:
    root = _project(tmp_path, monkeypatch, [])
    (root / "config" / "app.py").write_text(source)
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 1
    assert expected in result.output
    assert "Traceback" not in result.output
    assert not (root / "Dockerfile").exists()


def test_docker_defaults_to_postgres_with_a_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, ["database"], dependency="Bast[postgres]")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "postgres" in result.output
    assert "--database mysql" in result.output
    compose = yaml.safe_load((root / "compose.yaml").read_text())
    assert compose["services"]["db"]["image"].startswith("postgres:")


def test_docker_database_mysql(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, ["database"], dependency="Bast[mysql]")
    result = runner.invoke(main, ["docker", "--database", "MySQL"])
    assert result.exit_code == 0, result.output
    assert "--database mysql" not in result.output
    compose = yaml.safe_load((root / "compose.yaml").read_text())
    assert compose["services"]["db"]["image"].startswith("mysql:")
    assert "uv add" not in result.output


def test_docker_database_flag_ignored_without_database_feature(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, [])
    result = runner.invoke(main, ["docker", "--database", "mysql"])
    assert result.exit_code == 0, result.output
    assert "WARNING" in result.output
    assert "'database' feature is off" in result.output
    assert "db" not in yaml.safe_load((root / "compose.yaml").read_text())["services"]


@pytest.mark.parametrize(("database", "reason"), [("sqlite", "SQLite"), ("mssql", "ODBC"), ("oracle", "Oracle"), ("db2", "postgres or mysql")])
def test_docker_rejects_other_databases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database: str, reason: str
) -> None:
    root = _project(tmp_path, monkeypatch, ["database"])
    result = runner.invoke(main, ["docker", "--database", database])
    assert result.exit_code == 2
    assert reason in result.output
    assert not (root / "Dockerfile").exists()


def test_docker_prints_the_uv_add_line_for_missing_extras(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, ["database", "jobs"])
    before = (root / "pyproject.toml").read_text()
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "uv add 'Bast[jobs,postgres,sqlite]'" in result.output
    assert (root / "pyproject.toml").read_text() == before  # never edited


def test_docker_without_a_pyproject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, ["jobs"], lock=False)
    (root / "pyproject.toml").unlink()
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "no pyproject.toml" in result.output
    assert (root / "Dockerfile").exists()
    assert not (root / "pyproject.toml").exists()


def test_docker_with_an_unreadable_pyproject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, ["jobs"])
    (root / "pyproject.toml").write_text("[project\n")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "pyproject.toml could not be read" in result.output


def test_docker_prints_uv_lock_without_a_lock_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(tmp_path, monkeypatch, [], lock=False)
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "uv lock" in result.output
    again = runner.invoke(main, ["docker", "--force"])
    assert "uv lock" in again.output
    (tmp_path / "uv.lock").write_text("version = 1\n")
    locked = runner.invoke(main, ["docker", "--force"])
    assert "uv lock" not in locked.output


def test_docker_reads_the_schedule_and_storage_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, ["jobs", "storage"], dependency="Bast[jobs,s3]")
    (root / "config" / "schedule.py").write_text(SCHEDULE)
    (root / "config" / "storage.py").write_text("disks = {}\n")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    services = yaml.safe_load((root / "compose.yaml").read_text())["services"]
    assert "scheduler" in services
    assert "STORAGE_DISK" not in services["app"]["environment"]
    assert storage_disk_snippet() in result.output
    assert "compose.override.yaml" in result.output
    assert "STORAGE_DISK: compose-s3" in result.output


def test_docker_reads_the_cache_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, ["cache"], dependency="Bast[cache]")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert yaml.safe_load((root / "compose.yaml").read_text())["services"]["app"]["environment"]["CACHE_STORE"] == "redis"
    assert "config/cache.py" not in result.output
    (root / "config" / "cache.py").write_text("stores = {}\n")
    result = runner.invoke(main, ["docker", "--force"])
    assert result.exit_code == 0, result.output
    assert "CACHE_STORE" not in yaml.safe_load((root / "compose.yaml").read_text())["services"]["app"]["environment"]
    assert "config/cache.py exists" in result.output
    assert "CACHE_STORE: <a store in config/cache.py>" in result.output


def _storage_settings(**values: Any) -> Settings:
    return Settings(_env_file=None, app_key="k" * 32, **values)  # pyright: ignore[reportCallIssue]


def _disks_with_the_snippet() -> dict[str, dict[str, Any]]:
    namespace: dict[str, Any] = {"disks": {"local": {"driver": "local", "root": "storage"}}}
    exec(storage_disk_snippet(), namespace)  # noqa: S102 - our own text, as a user would paste it
    return namespace["disks"]


def test_the_storage_snippet_adds_nothing_outside_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DEV_S3_ENDPOINT", "DEV_S3_PUBLIC_ENDPOINT", "DEV_S3_BUCKET", "DEV_S3_KEY", "DEV_S3_SECRET"):
        monkeypatch.delenv(name, raising=False)
    disks = _disks_with_the_snippet()
    assert set(disks) == {"local"}
    built = build_disks(_storage_settings(debug=False), disks, key=b"k" * 32)  # no ConfigurationError
    assert built is not None


def test_the_storage_snippet_builds_the_compose_disk(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.debug = True  # the process settings: compose.yaml runs the app with DEBUG on
    environment = yaml.safe_load(_files("storage", has_storage_config=True)["compose.yaml"])["services"]["app"]["environment"]
    for name, value in environment.items():
        if name.startswith("DEV_S3_"):
            monkeypatch.setenv(name, value.replace("${S3_SECRET:-change-me}", "change-me"))
    disks = _disks_with_the_snippet()
    assert disks["compose-s3"]["endpoint"] == "http://s3:8333"
    settings = _storage_settings(debug=True, storage_allow_http_endpoint=True, storage_disk="compose-s3")
    built = build_disks(settings, disks, key=b"k" * 32)
    assert built is not None
    with pytest.raises(ConfigurationError):  # the endpoint is plain http: only with the development setting
        build_disks(_storage_settings(debug=True, storage_disk="compose-s3"), disks, key=b"k" * 32)


def test_the_storage_snippet_has_no_credential() -> None:
    snippet = storage_disk_snippet()
    assert "bastadmin" not in snippet
    assert "change-me" not in snippet


def test_docker_gives_the_git_source_when_pyproject_has_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _installed_release(monkeypatch, None)  # a development build: Bast from git, as `panther new` writes it
    _project(tmp_path, monkeypatch, ["jobs"], dependency="Bast[jobs]", sources=False)
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "PyPI" in result.output
    (line,) = [line.strip() for line in result.output.splitlines() if line.strip().startswith("uv add")]
    assert shlex.split(line) == ["uv", "add", "Bast[jobs] @ git+https://github.com/moluwole/Bast", "--branch", "main"]


@pytest.mark.parametrize(
    "dependency",
    [
        "Bast[sqlite]==2.0.0a1'$(id)'",
        "Bast[sqlite] @ https://example.com/b'$(id)'.whl",
        "Bast[sqlite,x'$(id)']==2.0.0a1",
    ],
)
def test_docker_advice_is_one_shell_word_whatever_pyproject_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dependency: str
) -> None:
    _project(tmp_path, monkeypatch, ["jobs"], dependency=dependency, sources=False)
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    (line,) = [line.strip() for line in result.output.splitlines() if line.strip().startswith("uv add")]
    words = shlex.split(line)
    assert words[:2] == ["uv", "add"] and len(words) == 3
    assert "$(id)" in words[2]  # the project's text, kept inside the one argument


def _installed_release(monkeypatch: pytest.MonkeyPatch, version: str | None) -> None:
    """Pretend the running Bast is release `version` from PyPI (None: a development build)."""
    import bast.cli

    monkeypatch.setattr(bast.cli, "_bast_release", lambda: version)


def test_docker_for_a_pypi_pin_writes_no_git_and_no_advice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, ["jobs"], dependency="Bast[jobs]==2.0.0a1", sources=False)
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "uv add" not in result.output and "pyproject.toml" not in result.output
    assert "apt-get" not in (root / "Dockerfile").read_text()


def test_docker_for_a_git_source_installs_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, ["jobs"], dependency="Bast[jobs]")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert GIT_INSTALL in (root / "Dockerfile").read_text()


def test_docker_installs_git_for_a_git_package_in_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = 'version = 1\n[[package]]\nname = "lib"\nsource = { git = "https://example.com/lib?rev=x#abc" }\n'
    root = _project(tmp_path, monkeypatch, [], dependency="Bast[sqlite]==2.0.0a1", sources=False, lock=lock)
    assert runner.invoke(main, ["docker"]).exit_code == 0
    assert GIT_INSTALL in (root / "Dockerfile").read_text()


def test_docker_installs_git_when_there_is_no_pyproject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, [])
    (root / "pyproject.toml").unlink()
    assert runner.invoke(main, ["docker"]).exit_code == 0
    assert GIT_INSTALL in (root / "Dockerfile").read_text()


def test_docker_keeps_the_pypi_pin_in_its_advice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _installed_release(monkeypatch, "2.0.0a9")  # the project's own pin wins over the running version
    _project(tmp_path, monkeypatch, ["jobs"], dependency="Bast[sqlite]==2.0.0a1", sources=False)
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "Fix it with:\n  uv add 'Bast[jobs,sqlite]==2.0.0a1'\n" in result.output
    assert "--git" not in result.output and "PyPI" not in result.output


def test_docker_pins_the_running_release_for_a_bare_requirement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _installed_release(monkeypatch, "2.0.0a1")
    _project(tmp_path, monkeypatch, ["jobs"], dependency="Bast[jobs]", sources=False)
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "Fix it with:\n  uv add 'Bast[jobs]==2.0.0a1'\n" in result.output
    assert "the old 1.x" in result.output
    assert "--git" not in result.output


def test_docker_keeps_a_direct_reference_in_its_advice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(tmp_path, monkeypatch, ["jobs", "cache"], dependency="Bast[jobs] @ git+https://github.com/moluwole/Bast", sources=False)
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "uv add 'Bast[cache,jobs] @ git+https://github.com/moluwole/Bast'\n" in result.output
    assert "1.x" not in result.output


def test_docker_says_nothing_about_pyproject_when_it_is_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(tmp_path, monkeypatch, ["jobs"], dependency="Bast[jobs]")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "uv add" not in result.output
    assert "pyproject.toml" not in result.output


def test_docker_storage_without_config_prints_no_disk_snippet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(tmp_path, monkeypatch, ["storage"], dependency="Bast[s3]")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert '"driver": "s3"' not in result.output


def test_docker_leaves_out_the_scheduler_while_the_schedule_is_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, ["jobs"], dependency="Bast[jobs]")
    (root / "config" / "schedule.py").write_text("schedule = []\n")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert "scheduler" not in yaml.safe_load((root / "compose.yaml").read_text())["services"]
    assert "config/schedule.py has no entries" in result.output
    (root / "config" / "schedule.py").write_text(SCHEDULE)
    again = runner.invoke(main, ["docker", "--force"])
    assert "scheduler" in yaml.safe_load((root / "compose.yaml").read_text())["services"]
    assert "has no entries" not in again.output


POSIX_NOT_ROOT = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions, which root bypasses"
)


def test_docker_force_refuses_a_directory_in_place_of_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, [])
    (root / "compose.yaml").mkdir()
    result = runner.invoke(main, ["docker", "--force"])
    assert result.exit_code == 1
    assert result.output == "Error: compose.yaml is a directory; remove it first. Nothing was written.\n"
    assert not (root / "Dockerfile").exists() and not (root / ".dockerignore").exists()


@POSIX_NOT_ROOT
def test_docker_force_in_a_read_only_directory_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, [])
    (root / "Dockerfile").write_text("# mine\n")
    root.chmod(0o555)
    try:
        result = runner.invoke(main, ["docker", "--force"])
    finally:
        root.chmod(0o755)
    assert result.exit_code == 1
    assert result.output == f"Error: The directory {Path.cwd()} is not writable; nothing was written.\n"
    assert (root / "Dockerfile").read_text() == "# mine\n"
    assert not (root / "compose.yaml").exists()


@POSIX_NOT_ROOT
def test_docker_force_over_a_read_only_file_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, [])
    (root / "compose.yaml").write_text("services: {}\n")
    (root / "compose.yaml").chmod(0o444)
    result = runner.invoke(main, ["docker", "--force"])
    assert result.exit_code == 1
    assert result.output == "Error: compose.yaml is not writable; nothing was written.\n"
    assert not (root / "Dockerfile").exists()


def test_compose_runs_the_app_as_local() -> None:
    # The development stack (DEBUG on, a fixed key): an `auth` app would otherwise be held to the sign-in
    # protections check meant for deployments (17tnw2bv6un).
    assert _services("database", "auth")["app"]["environment"]["APP_ENV"] == "local"
