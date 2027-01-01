"""The files `panther docker` writes: a Dockerfile, a .dockerignore and a compose.yaml for the app's features.

`render` is pure: it takes the features (from `config/app.py`) and a few facts about the project and
returns each file's text. The templates are in `bast/templates/docker/`; every image there is pinned by
digest (`scripts/docker-digests` refreshes them).

The Compose stack is for local development: the `app` service, a one-shot `migrate` and a `db`
(Postgres or MySQL) with `database`, `redis` with `jobs`, `rate_limits`, `cache` or `realtime`, a `worker` with `jobs` (and a
`scheduler` when `config/schedule.py` has entries), and an `s3` server (SeaweedFS) with a one-shot
`s3-bucket` with `storage`.

With a `config/storage.py`, compose.yaml sets no STORAGE_DISK or SPACES_* settings: it gives the app the
S3 server's address and development credentials as `DEV_S3_*` variables instead, which the disk from
`storage_disk_snippet` reads (and without which it is not defined, so the app starts anywhere else).

`schedule_is_empty` reads `config/schedule.py` as text (never importing the app's actions) to tell when
it has no entries, so the scheduler would exit at start.

`required_extras` and `missing_extras` say which Bast extras the features need and which of them the
project's `pyproject.toml` does not ask for yet.
"""

import ast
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
    "oauth": "oauth",
    "rate_limits": "rate-limits",
    "cache": "cache",
    "realtime": "realtime",
    "views": "views",
}
# What `Bast[all]` and the extras that include others bring, directly or not (pyproject.toml's
# optional-dependencies; tests/test_docker_render.py checks the two agree).
_INCLUDED_EXTRAS = {
    "dev": {
        "all", "bench", "docs", "testing", "postgres", "sqlite", "mysql", "auth", "jobs", "rate-limits", "cache",
        "mailgun", "resend", "ses", "storage", "s3", "otel", "sentry", "mcp", "oauth", "realtime", "views", "database",
    },
    "all": {
        "postgres", "sqlite", "mysql", "auth", "jobs", "rate-limits", "cache", "mailgun", "resend", "ses", "storage",
        "s3", "otel", "sentry", "mcp", "oauth", "realtime", "views", "database",
    },
    "oauth": {"auth", "mcp", "database"},
    "s3": {"storage"},
    "auth": {"database"},
    "postgres": {"database"},
    "mysql": {"database"},
    "sqlite": {"database"},
    "mssql": {"database"},
    "oracle": {"database"},
}  # fmt: skip

# What compose.yaml gives the app for a `config/storage.py` disk (see `storage_disk_snippet`).
_DEV_S3 = {
    "DEV_S3_ENDPOINT": S3_ENDPOINT,
    "DEV_S3_PUBLIC_ENDPOINT": S3_PUBLIC_ENDPOINT,
    "DEV_S3_BUCKET": S3_BUCKET,
    "DEV_S3_KEY": S3_KEY,
    "DEV_S3_SECRET": S3_SECRET,
}

_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}\n")


def _template(name: str) -> str:
    return (resources.files("bast") / "templates" / "docker" / name).read_text(encoding="utf-8")


# The build stage's git, written only when a dependency comes from git (`needs_git`): uv clones it.
_GIT = """# git: a dependency comes from git (pyproject.toml or uv.lock), and uv clones it.
RUN apt-get update \\
    && apt-get install -y --no-install-recommends git \\
    && rm -rf /var/lib/apt/lists/*
"""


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
    features: tuple[str, ...], database: Database, *, redis: bool, has_storage_config: bool, has_cache_config: bool = False
) -> dict[str, str]:
    environment = {"APP_KEY": _APP_KEY, "DEBUG": "true", "APP_ENV": "local"}  # a development stack, never deployed
    if "database" in features:
        environment["DATABASE_URL"] = _DATABASE_URLS[database]
        environment["DATABASE_LOCK_TIMEOUT"] = "10"
    if "jobs" in features:
        environment["QUEUE_DRIVER"] = "redis"
    if "rate_limits" in features:
        environment["RATE_LIMIT_STORE"] = "redis"
    if "cache" in features and not has_cache_config:  # config/cache.py names its own stores (and the default)
        environment["CACHE_STORE"] = "redis"
    if "realtime" in features:
        environment["REALTIME_BROKER"] = "redis"
    if redis:
        environment["REDIS_URL"] = _REDIS_URL
    if "storage" in features:
        environment["APP_URL"] = "http://localhost:8000"
        # Plain http inside the Compose network; honoured only because DEBUG is on.
        environment["STORAGE_ALLOW_HTTP_ENDPOINT"] = "true"
        if has_storage_config:
            environment |= _DEV_S3
        else:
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


def image_name(project: str) -> str:
    """The Compose image name for a project name: lower-case, other characters as `-` (`app` if none is left)."""
    words = re.findall(r"[a-z0-9]+", project.lower())
    return "-".join(words) or "app"


def _compose(
    features: tuple[str, ...],
    database: Database,
    *,
    has_schedule: bool,
    has_storage_config: bool,
    has_cache_config: bool = False,
    project: str,
) -> str:
    has_database = "database" in features
    jobs = "jobs" in features
    redis = jobs or "rate_limits" in features or "cache" in features or "realtime" in features
    storage = "storage" in features

    # What a service running the app's image waits for.
    ready: dict[str, str] = {}
    if has_database:
        ready["migrate"] = "service_completed_successfully"
    if redis:
        ready["redis"] = "service_healthy"
    if storage:
        ready["s3-bucket"] = "service_completed_successfully"

    environment = _environment(
        features, database, redis=redis, has_storage_config=has_storage_config, has_cache_config=has_cache_config
    )
    if any('"' in value or "\\" in value for value in environment.values()):
        raise RuntimeError("a compose.yaml setting has a quote or a backslash")  # each is written in quotes as it is
    parts = [
        _fill(
            _template("compose/header.tmpl"),
            image=f"  image: {image_name(project)}:dev\n",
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
    features: tuple[str, ...],
    *,
    database: Database,
    has_schedule: bool,
    has_storage_config: bool,
    has_cache_config: bool = False,
    project: str = "app",
    git: bool = True,
) -> dict[str, str]:
    """Each file's text by its path in the project: `Dockerfile`, `.dockerignore` and `compose.yaml`.

    `database` picks the Compose database server (used only with the `database` feature);
    `has_schedule` adds a `scheduler` (with `jobs`); `has_storage_config` (a `config/storage.py`) leaves
    the storage settings to that file's disks; `has_cache_config` (a `config/cache.py`) leaves `CACHE_STORE`
    to that file's stores; `project` names the image Compose builds (`<project>:dev`); `git` installs git in
    the build stage, which a dependency from git needs (`needs_git`) and Bast from PyPI does not."""
    return {
        "Dockerfile": _fill(_template("Dockerfile.tmpl"), git=_GIT if git else ""),
        ".dockerignore": _template("dockerignore.tmpl"),
        "compose.yaml": _compose(
            features,
            database,
            has_schedule=has_schedule,
            has_storage_config=has_storage_config,
            has_cache_config=has_cache_config,
            project=project,
        ),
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


def _requirements(data: dict[str, Any]) -> list[str]:
    """The requirement strings of `[project] dependencies` and `optional-dependencies` (what the image installs)."""
    project: object = data.get("project")
    if not isinstance(project, dict):
        return []
    found: list[object] = []
    dependencies: object = cast("dict[str, Any]", project).get("dependencies")
    if isinstance(dependencies, list):
        found += cast("list[object]", dependencies)
    optional: object = cast("dict[str, Any]", project).get("optional-dependencies")
    if isinstance(optional, dict):
        for group in cast("dict[str, Any]", optional).values():
            if isinstance(group, list):
                found += cast("list[object]", group)
    return [requirement for requirement in found if isinstance(requirement, str)]


def _uv_sources(data: dict[str, Any]) -> dict[str, Any]:
    """`[tool.uv.sources]`, or an empty table."""
    tool: object = data.get("tool")
    uv: object = cast("dict[str, Any]", tool).get("uv") if isinstance(tool, dict) else None
    sources: object = cast("dict[str, Any]", uv).get("sources") if isinstance(uv, dict) else None
    return cast("dict[str, Any]", sources) if isinstance(sources, dict) else {}


def has_bast_source(pyproject_text: str) -> bool:
    """Whether a pyproject.toml has a `[tool.uv.sources]` entry for Bast, of any kind (git, a URL, a path).
    A project from `panther new` on a release has none: its Bast comes from PyPI, pinned in the requirement
    (`bast_specifier`). Raises `tomllib.TOMLDecodeError`."""
    return any(_normalised(str(name)) == "bast" for name in _uv_sources(tomllib.loads(pyproject_text)))


def bast_specifier(pyproject_text: str) -> str | None:
    """What the `[project] dependencies` Bast requirement asks for after its extras: a version specifier
    (`==2.0.0a1`, spaces removed) or a direct reference (`@ git+https://...`); None when it asks for no
    version (`Bast[sqlite]`, which PyPI answers with the old 1.x) or there is no Bast requirement. The first
    Bast requirement with one wins. Raises `tomllib.TOMLDecodeError`."""
    project: object = tomllib.loads(pyproject_text).get("project")
    dependencies: object = cast("dict[str, Any]", project).get("dependencies") if isinstance(project, dict) else None
    if not isinstance(dependencies, list):
        return None
    for dependency in cast("list[object]", dependencies):
        if not isinstance(dependency, str) or not (match := _REQUIREMENT.match(dependency)):
            continue
        if _normalised(match.group(1)) != "bast":
            continue
        rest = dependency[match.end() :].split(";", 1)[0].strip()
        if rest.startswith("@"):
            return "@ " + rest[1:].strip()
        if rest:
            return re.sub(r"\s+", "", rest)
    return None


_GIT_REFERENCE = re.compile(r"@\s*git\+", re.IGNORECASE)


def needs_git(pyproject_text: str, lock_text: str | None) -> bool:
    """Whether building the project needs git: a `[tool.uv.sources]` entry with `git` (Bast from a
    development build, or any other package), a requirement `name @ git+...`, or a git source in uv.lock
    (`lock_text`, None when there is none). The pyproject's `[project]` requirements are read; other lists
    (`[dependency-groups]`, uv's overrides) are seen through uv.lock, which the build requires. A uv.lock
    that is not TOML is taken as needing it, so the build fails on the lock, not on a missing git. Raises
    `tomllib.TOMLDecodeError` for the pyproject."""
    data = tomllib.loads(pyproject_text)
    for source in _uv_sources(data).values():
        entries = cast("list[object]", source) if isinstance(source, list) else [source]
        if any(isinstance(entry, dict) and "git" in entry for entry in entries):
            return True
    if any(_GIT_REFERENCE.search(requirement) for requirement in _requirements(data)):
        return True
    if lock_text is None:
        return False
    try:
        packages: object = tomllib.loads(lock_text).get("package")
    except tomllib.TOMLDecodeError:
        return True
    if not isinstance(packages, list):
        return False
    for package in cast("list[object]", packages):
        source: object = cast("dict[str, Any]", package).get("source") if isinstance(package, dict) else None
        if isinstance(source, dict) and "git" in source:
            return True
    return False


def missing_extras(pyproject_text: str, needed: set[str]) -> set[str]:
    """The extras in `needed` that the pyproject.toml's Bast requirement does not bring (all of them when
    it does not depend on Bast)."""
    asked = bast_extras(pyproject_text) or set()
    brought = set(asked)
    for extra in asked:
        brought |= _INCLUDED_EXTRAS.get(extra, set())
    return {extra for extra in needed if _normalised(extra) not in brought}


def storage_disk_snippet() -> str:
    """Lines for the end of `config/storage.py`: a `compose-s3` disk on the Compose `s3` service, defined only
    when compose.yaml's `DEV_S3_*` variables are set (so the app still starts outside Compose, where a plain-http
    endpoint is refused). No credential is written in it."""
    names = ", ".join(f'"{name}"' for name in _DEV_S3)
    return "\n".join(
        [
            "import os  # (with the other imports)",
            "",
            "# The local S3 server of compose.yaml (`panther docker`), when running there.",
            f"if all(os.environ.get(name) for name in ({names})):",
            '    disks["compose-s3"] = {',
            '        "driver": "s3",',
            '        "bucket": os.environ["DEV_S3_BUCKET"],',
            f'        "region": "{S3_REGION}",',
            '        "endpoint": os.environ["DEV_S3_ENDPOINT"],',
            '        "public_endpoint": os.environ["DEV_S3_PUBLIC_ENDPOINT"],',
            '        "path_style": True,',
            '        "key": os.environ["DEV_S3_KEY"],',
            '        "secret": os.environ["DEV_S3_SECRET"],',
            "    }",
        ]
    )


def schedule_is_empty(source: str) -> bool:
    """Whether the text of a `config/schedule.py` surely has no entries, read without running it: the name
    `schedule` never appears, or appears once, set to an empty list or tuple. Anything else (entries, a
    list built some other way, text that is not Python) is taken as having entries."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    mentions = [node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == "schedule"]
    imported = [
        alias
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
        if (alias.asname or alias.name) == "schedule"
    ]
    defined = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and node.name == "schedule"
    ]
    if imported or defined:
        return False
    if not mentions:
        return True
    if len(mentions) > 1:
        return False
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and statement.targets == [mentions[0]]:
            value = statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.target is mentions[0]:
            value = statement.value
        else:
            continue
        return isinstance(value, ast.List | ast.Tuple) and not value.elts
    return False
