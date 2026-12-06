"""`panther docker` writes a Dockerfile, a .dockerignore and a compose.yaml that match the app's features."""

import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from click.testing import CliRunner

from bast.cli import main
from bast.docker import missing_extras, render, required_extras

ROOT = Path(__file__).resolve().parents[1]
PINNED = re.compile(r"^[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}$")
SEAWEEDFS = re.search(r"chrislusf/seaweedfs@(sha256:[0-9a-f]{64})", (ROOT / "scripts" / "test-s3").read_text())
FILES = ("Dockerfile", ".dockerignore", "compose.yaml")

runner = CliRunner()


def _files(
    *features: str, database: str = "postgres", has_schedule: bool = False, has_storage_config: bool = False
) -> dict[str, str]:
    return render(
        features,
        database=database,  # pyright: ignore[reportArgumentType]
        has_schedule=has_schedule,
        has_storage_config=has_storage_config,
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
    assert '["panther", "health"]' in healthcheck
    assert "--timeout=5s" in healthcheck
    assert "--start-period=" in healthcheck
    assert 'CMD ["panther", "run", "--host", "0.0.0.0", "--port", "8000"]' in final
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
    assert 'PATH="/app/.venv/bin:$PATH"' in final
    assert "PYTHONDONTWRITEBYTECODE=1" in final
    assert "PYTHONUNBUFFERED=1" in final


def test_dockerignore_keeps_env_out() -> None:
    lines = _files()[".dockerignore"].splitlines()
    for pattern in (".env", ".env.*", "!.env.example", ".venv", ".git", "*.db", "tests", "Dockerfile", "compose.yaml"):
        assert pattern in lines, pattern
    assert lines.index("!.env.example") > lines.index(".env.*")
    assert "uv.lock" not in lines
    assert "pyproject.toml" not in lines
    assert "migrations" not in lines  # `migrate` runs them from the image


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
    assert test[:4] == ["CMD", "panther", "health", "--heartbeat"]
    assert test[4] == heartbeat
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
    assert scheduler["healthcheck"]["test"][4] == heartbeat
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
    assert environment["STORAGE_ALLOW_HTTP_ENDPOINT"] == "true"  # a disk pointed at http://s3:8333 needs it
    assert environment["DEBUG"] == "true"


def test_compose_services_from_the_app_image_share_one_environment() -> None:
    services = _services("database", "jobs", "storage", "rate_limits", has_schedule=True)
    own = [name for name, service in services.items() if service.get("build") == "."]
    assert sorted(own) == ["app", "migrate", "scheduler", "worker"]
    environments = [services[name]["environment"] for name in own]
    assert all(environment == environments[0] for environment in environments)


def test_compose_one_shot_services_have_no_web_healthcheck() -> None:
    services = _services("database", "storage")
    assert services["migrate"]["healthcheck"] == {"disable": True}
    assert services["migrate"]["restart"] == "no"


def test_every_compose_image_is_pinned() -> None:
    services = _services("database", "jobs", "storage", "rate_limits", has_schedule=True)
    images = [service["image"] for service in services.values() if "image" in service]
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
    assert required_extras((), "postgres") == set()
    assert required_extras(("mail", "audit"), "postgres") == set()  # audit only with database, which it needs


PYPROJECT = """\
[project]
name = "shop"
version = "0.1.0"
dependencies = [{dependency}]
"""


@pytest.mark.parametrize(
    ("dependency", "needed", "missing"),
    [
        ('"Bast[sqlite]"', {"postgres", "jobs"}, {"postgres", "jobs"}),
        ('"Bast[sqlite,jobs]"', {"postgres", "jobs"}, {"postgres"}),
        ('"bast[Postgres, JOBS]"', {"postgres", "jobs"}, set()),
        ('"Bast[rate_limits]"', {"rate-limits"}, set()),  # extras are normalised (PEP 685)
        ('"Bast[all]"', {"postgres", "jobs", "s3", "otel", "mcp", "rate-limits", "auth"}, set()),
        ('"Bast"', {"jobs"}, {"jobs"}),
        ('"Bast >= 2.0; python_version >= \\"3.12\\""', {"jobs"}, {"jobs"}),
        ('"httpx", "Bast[jobs] @ git+https://github.com/moluwole/Bast"', {"jobs"}, set()),
        ('"httpx"', {"jobs"}, {"jobs"}),
        ("", set(), set()),
    ],
)
def test_missing_extras(dependency: str, needed: set[str], missing: set[str]) -> None:
    assert missing_extras(PYPROJECT.format(dependency=dependency), needed) == missing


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
    lock: bool = True,
) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text(f"features = {features!r}\n")
    (tmp_path / "pyproject.toml").write_text(PYPROJECT.format(dependency=f'"{dependency}"'))
    if lock:
        (tmp_path / "uv.lock").write_text("version = 1\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_docker_writes_three_files_and_refuses_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path, monkeypatch, [])
    first = runner.invoke(main, ["docker"])
    assert first.exit_code == 0, first.output
    for name in FILES:
        assert (root / name).read_text() == render((), database="postgres", has_schedule=False, has_storage_config=False)[name]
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
    (root / "config" / "schedule.py").write_text("schedule = []\n")
    (root / "config" / "storage.py").write_text("disks = {}\n")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    services = yaml.safe_load((root / "compose.yaml").read_text())["services"]
    assert "scheduler" in services
    assert "STORAGE_DISK" not in services["app"]["environment"]
    for line in ('"driver": "s3"', '"endpoint": "http://s3:8333"', '"public_endpoint": "http://localhost:8333"', '"path_style": True'):
        assert line in result.output
    assert "STORAGE_DISK" in result.output


def test_docker_storage_without_config_prints_no_disk_snippet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(tmp_path, monkeypatch, ["storage"], dependency="Bast[s3]")
    result = runner.invoke(main, ["docker"])
    assert result.exit_code == 0, result.output
    assert '"driver": "s3"' not in result.output
