"""The files `panther docker` writes: a Dockerfile, a .dockerignore and a compose.yaml for the app's features.

`render` is pure: it takes the features (from `config/app.py`) and a few facts about the project and
returns each file's text. The templates are in `bast/templates/docker/`; every image there is pinned by
digest (`scripts/docker-digests` refreshes them).

The Compose stack is for local development: the `app` service, a one-shot `migrate` and a `db`
(Postgres or MySQL) with `database`, `redis` with `jobs` or `rate_limits`, a `worker` with `jobs` (and a
`scheduler` when there is a `config/schedule.py`), and an `s3` server (SeaweedFS) with a one-shot
`s3-bucket` with `storage`.

`required_extras` and `missing_extras` say which Bast extras the features need and which of them the
project's `pyproject.toml` does not ask for yet.
"""

import re
import tomllib
from importlib import resources
from typing import Any, Literal, cast

Database = Literal["postgres", "mysql"]

# Development values, shared by compose.yaml's services and the disk snippet `panther docker` prints.
S3_KEY = "bastadmin"
S3_SECRET = "${S3_SECRET:-change-me}"
S3_BUCKET = "bast-dev"
S3_REGION = "us-east-1"
S3_ENDPOINT = "http://s3:8333"
S3_PUBLIC_ENDPOINT = "http://localhost:8333"

_DATABASE_URLS: dict[Database, str] = {
    "postgres": "postgresql+asyncpg://bast:${DB_PASSWORD:-change-me}@db:5432/bast",
    "mysql": "mysql+asyncmy://bast:${DB_PASSWORD:-change-me}@db:3306/bast?charset=utf8mb4",
}
_REDIS_URL = "redis://:${REDIS_PASSWORD:-change-me}@redis:6379/0"
_APP_KEY = "${APP_KEY:?set APP_KEY in your shell or in .env (panther generate:key writes one)}"

# The extra each feature needs (the database's is chosen by `--database`). `storage` asks for `s3`, which
# includes `storage`, since the Compose stack serves files from an S3 server.
_FEATURE_EXTRAS = {
    "auth": "auth",
    "organizations": "auth",
    "jobs": "jobs",
    "storage": "s3",
    "observability": "otel",
    "mcp": "mcp",
    "rate_limits": "rate-limits",
}
# What `Bast[all]` and the extras that include others bring (pyproject.toml's optional-dependencies).
_INCLUDED_EXTRAS = {
    "all": {
        "postgres", "sqlite", "mysql", "auth", "jobs", "rate-limits", "mailgun", "resend", "ses", "storage", "s3",
        "otel", "mcp", "database",
    },
    "s3": {"storage"},
    "auth": {"database"},
    "postgres": {"database"},
    "mysql": {"database"},
    "sqlite": {"database"},
    "mssql": {"database"},
    "oracle": {"database"},
}  # fmt: skip

_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}\n")


def _template(name: str) -> str:
    return (resources.files("bast") / "templates" / "docker" / name).read_text(encoding="utf-8")


def _fill(text: str, **blocks: str) -> str:
    """Replace each `{{name}}` line with the block `name` (a block is whole lines, or empty)."""

    def block(match: re.Match[str]) -> str:
        return blocks[match.group(1)]

    return _PLACEHOLDER.sub(block, text)


def _depends_on(conditions: dict[str, str]) -> str:
    if not conditions:
        return ""
    lines = ["    depends_on:"]
    for service, condition in conditions.items():
        lines += [f"      {service}:", f"        condition: {condition}"]
    return "\n".join(lines) + "\n"


def _environment(
    features: tuple[str, ...], database: Database, *, redis: bool, has_storage_config: bool
) -> dict[str, str]:
    environment = {"APP_KEY": _APP_KEY, "DEBUG": "true"}
    if "database" in features:
        environment["DATABASE_URL"] = _DATABASE_URLS[database]
        environment["DATABASE_LOCK_TIMEOUT"] = "10"
    if "jobs" in features:
        environment["QUEUE_DRIVER"] = "redis"
    if "rate_limits" in features:
        environment["RATE_LIMIT_STORE"] = "redis"
    if redis:
        environment["REDIS_URL"] = _REDIS_URL
    if "storage" in features:
        environment["APP_URL"] = "http://localhost:8000"
        # Plain http inside the Compose network; honoured only because DEBUG is on.
        environment["STORAGE_ALLOW_HTTP_ENDPOINT"] = "true"
        if not has_storage_config:
            environment |= {
                "STORAGE_DISK": "spaces",
                "SPACES_KEY": S3_KEY,
                "SPACES_SECRET": S3_SECRET,
                "SPACES_REGION": S3_REGION,
                "SPACES_BUCKET": S3_BUCKET,
                "SPACES_ENDPOINT": S3_ENDPOINT,
                "SPACES_PUBLIC_ENDPOINT": S3_PUBLIC_ENDPOINT,
                "SPACES_PATH_STYLE": "true",
            }
    return environment


def _compose(features: tuple[str, ...], database: Database, *, has_schedule: bool, has_storage_config: bool) -> str:
    has_database = "database" in features
    jobs = "jobs" in features
    redis = jobs or "rate_limits" in features
    storage = "storage" in features

    # What a service running the app's image waits for.
    ready: dict[str, str] = {}
    if has_database:
        ready["migrate"] = "service_completed_successfully"
    if redis:
        ready["redis"] = "service_healthy"
    if storage:
        ready["s3-bucket"] = "service_completed_successfully"

    environment = _environment(features, database, redis=redis, has_storage_config=has_storage_config)
    if any('"' in value or "\\" in value for value in environment.values()):
        raise RuntimeError("a compose.yaml setting has a quote or a backslash")  # each is written in quotes as it is
    parts = [
        _fill(
            _template("compose/header.tmpl"),
            environment="".join(f'    {name}: "{value}"\n' for name, value in environment.items()),
        ),
        _fill(_template("compose/app.tmpl"), depends_on=_depends_on(ready)),
    ]
    if has_database:
        parts.append(_fill(_template("compose/migrate.tmpl"), depends_on=_depends_on({"db": "service_healthy"})))
    if jobs:
        parts.append(_fill(_template("compose/worker.tmpl"), depends_on=_depends_on(ready)))
        if has_schedule:
            parts.append(_fill(_template("compose/scheduler.tmpl"), depends_on=_depends_on(ready)))
    if has_database:
        parts.append(_template(f"compose/{database}.tmpl"))
    if redis:
        parts.append(_template("compose/redis.tmpl"))
    if storage:
        parts.append(_template("compose/s3.tmpl"))
    volumes = [name for name, used in (("db", has_database), ("s3", storage)) if used]
    if volumes:
        parts.append("\nvolumes:\n" + "".join(f"  {name}:\n" for name in volumes))
    return "".join(parts)


def render(
    features: tuple[str, ...], *, database: Database, has_schedule: bool, has_storage_config: bool
) -> dict[str, str]:
    """Each file's text by its path in the project: `Dockerfile`, `.dockerignore` and `compose.yaml`.

    `database` picks the Compose database server (used only with the `database` feature);
    `has_schedule` adds a `scheduler` (with `jobs`); `has_storage_config` (a `config/storage.py`) leaves
    the storage settings to that file's disks."""
    return {
        "Dockerfile": _template("Dockerfile.tmpl"),
        ".dockerignore": _template("dockerignore.tmpl"),
        "compose.yaml": _compose(features, database, has_schedule=has_schedule, has_storage_config=has_storage_config),
    }


def required_extras(features: tuple[str, ...], database: Database) -> set[str]:
    """The Bast extras the features need in the image: `database` needs `database`'s driver extra."""
    needed = {_FEATURE_EXTRAS[name] for name in features if name in _FEATURE_EXTRAS}
    if "database" in features:
        needed.add(database)
    return needed


def _normalised(extra: str) -> str:
    """An extra's name as PEP 685 compares it: `rate_limits` is `rate-limits`."""
    return re.sub(r"[-_.]+", "-", extra.strip()).lower()


_REQUIREMENT = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?")


def bast_extras(pyproject_text: str) -> set[str] | None:
    """The extras the `[project] dependencies` of a pyproject.toml ask Bast for (normalised); None when it
    does not depend on Bast. Raises `tomllib.TOMLDecodeError` for a file that is not TOML."""
    data = tomllib.loads(pyproject_text)
    project: object = data.get("project")
    dependencies: object = cast("dict[str, Any]", project).get("dependencies") if isinstance(project, dict) else None
    if not isinstance(dependencies, list):
        return None
    found: set[str] | None = None
    for dependency in cast("list[object]", dependencies):
        if not isinstance(dependency, str) or not (match := _REQUIREMENT.match(dependency)):
            continue
        if _normalised(match.group(1)) != "bast":
            continue
        extras = {_normalised(extra) for extra in (match.group(2) or "").split(",") if extra.strip()}
        found = (found or set[str]()) | extras
    return found


def missing_extras(pyproject_text: str, needed: set[str]) -> set[str]:
    """The extras in `needed` that the pyproject.toml's Bast requirement does not bring (all of them when
    it does not depend on Bast)."""
    asked = bast_extras(pyproject_text) or set()
    brought = set(asked)
    for extra in asked:
        brought |= _INCLUDED_EXTRAS.get(extra, set())
    return {extra for extra in needed if _normalised(extra) not in brought}


def storage_disk_snippet() -> str:
    """A disk for `config/storage.py` that uses the Compose `s3` service."""
    return "\n".join(
        [
            '    "compose-s3": {',
            '        "driver": "s3",',
            f'        "bucket": "{S3_BUCKET}",',
            f'        "region": "{S3_REGION}",',
            f'        "endpoint": "{S3_ENDPOINT}",',
            f'        "public_endpoint": "{S3_PUBLIC_ENDPOINT}",',
            '        "path_style": True,',
            f'        "key": "{S3_KEY}",',
            '        "secret": "change-me",  # S3_SECRET in compose.yaml: development only',
            "    },",
        ]
    )
