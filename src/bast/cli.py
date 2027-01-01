"""The `panther` command line (also installed as `bast`, which is deprecated).

Users never touch Alembic or Granian directly. The app comes from `--app module:attr` or the
`APP_MODULE` environment variable (default `app:app`); `attr` is a `Bast` instance or a
zero-argument factory returning one. The current directory is importable, as with uvicorn.

- `panther run [--host H] [--port P] [--reload]`: serves the app with Granian (the port defaults to
  PORT, else 8000); prints the GraphiQL playground's URL when it is on (`Settings.graphql_ide_enabled`).
- `panther migration:create -m "message"`: creates `./migrations/` on first use, then writes a
  revision for the difference between the registered models and the database (nothing, and "No
  changes detected", when there is none).
- `panther migration:run [--to REV]`: applies migrations (default `head`).
- `panther migration:rollback`: undoes the latest migration.
- `panther migration:reset [--yes]`: undoes every migration (asks first).
- `panther generate:key [--force]`: writes a new `APP_KEY` into `./.env`.
- `panther users:grant EMAIL ROLE [--organization SLUG]`: gives an existing user a role.
- `panther organizations:backfill --name NAME [--slug SLUG]`: writes the migration that moves every
  existing row and user into one organization, for a project turning `organizations` on with data
  (`migration:create` refuses to add `organization_id` to existing tables and points here).
- `panther search:migration [--language NAME]`: writes the migration that creates the search tables and each
  database's full-text DDL (`bast.search.migration`); written again it is refused, unless `--language` names another
  language, when it writes one that moves the full-text index to it.
- `panther search:reindex [MODEL] [--organization ID]`: rebuilds search entries from the records (`bast.search.reindex`):
  queued as the `search.reindex` job with `jobs` on a queue a worker sees (`QUEUE_DRIVER=redis`; the job waits in the
  `search` queue), otherwise run in the command with progress lines.
- `panther worker [--queue NAME ...] [--concurrency N]`: runs queued jobs (the `jobs` feature, on
  `QUEUE_DRIVER=redis`) from the `default` and `mail` queues (`--queue` replaces both) until SIGTERM or SIGINT, then lets the running ones finish and exits 0; prints
  one line per job finished (`<name> <id> <state> attempts=<n>`), never its inputs.
- `panther scheduler`: queues the recurring jobs of `config/schedule.py` (the `jobs` feature, on
  `QUEUE_DRIVER=redis`) until SIGTERM or SIGINT; prints each entry (name, cron, time zone, next fire in UTC) on
  start and one line per job queued. Several schedulers may run: each fire is queued at most once
  (see docs/features/scheduling.md, "Once per fire").
- `panther jobs:failed [--limit N]`: lists the parked jobs; `panther jobs:retry JOB_ID` queues one again,
  re-signed with `APP_KEY` if a staged or previous key signed it; it refuses a job parked as
  `EnvelopeRejected`, or one no configured key verifies (those are for `jobs:reseal`).
- `panther jobs:reseal JOB_ID [--yes] [--old-key-stdin] [--show-inputs]`: after a leaked key was replaced,
  shows one parked job (everything it claims marked unverified; a digest of each input, or with
  `--show-inputs` the values, a sealed input never; a mail job's recipients and subject, never its
  body), asking once for the old APP_KEY (typed hidden or read from stdin) when no configured key opens
  a mail job's message or a job's sealed inputs, then, confirmed, re-signs it with `APP_KEY`, what it
  sealed sealed again, and queues it again (`bast.jobs.reseal.review_of`, `mail_review`,
  `check_inputs_open`, `reseal_one`).
- `panther key:status`: after an APP_KEY rotation, counts the stored jobs that still need a staged or
  previous key (never prints a key); `panther key:reseal` re-signs the waiting and parked ones with
  `APP_KEY` (re-encrypting queued mail and sealed job inputs), each in a compare-and-set (`bast.jobs.reseal`).
- `panther new NAME [--pages] [--sign-in]`: creates a project directory (kernel-only: no features on, a fresh
  `APP_KEY`, `DEBUG=true` in its `.env` but not in `.env.example`); `--pages` turns on `views` with a home page,
  `templates/` and `static/`; `--sign-in` also turns on `database` and `auth` for the cookie sign-in.
- `panther views:check`: compiles every template (the `views` feature); exit 1 listing each that does not.
- `panther sessions:purge`: deletes every ended cookie session (the `views` feature with `auth`).
- `panther create:view NAME`: writes `views/<name>.py` (a page) and `templates/<name>.html`; never overwrites.
- `panther docker [--database postgres|mysql] [--force]`: writes a `Dockerfile`, `.dockerignore` and a local
  development `compose.yaml` for the features in `config/app.py` (`bast.docker`); never overwrites without
  `--force` and never edits `pyproject.toml` (it prints the `uv add` line for missing extras).
- `panther create:model|action|policy NAME`: (`create:action` also writes the policy stub) writes `models/`, `actions/` or `policies/<name>.py`
  in the current directory from a template; never overwrites. They need no registration: `Bast`
  imports every file of the listed packages.
- `panther create:mailer NAME`: writes `mailers/<name>.py` (a mail transport with a working in-memory body
  and a TODO for the provider calls) and `tests/test_<name>_mailer.py` (the transport test suite run against it),
  and an empty `tests/__init__.py` if there is none (so plain `pytest` can import `mailers`).
  A generated mailer must be registered: `register_transport` in app code, or a `bast.mail.transports` entry point.

- `panther create:notification NAME`: writes `notifications/<name>.py` (a `Notification` with the `mail` and `in_app`
  channels) and an empty `notifications/__init__.py` if there is none. It warns when the `notifications` or `mail`
  feature is off, and when `app.py` does not list `"notifications"` in `modules` (an app made before `panther new`
  did): the startup check that refuses a mail notification while `mail` is off only sees the app's own modules.

Commands that need a feature the app has off (`migration:*` need `database`, `users:grant`
needs `auth`, `organizations:backfill` needs `organizations`, `search:migration` and `search:reindex` need `search`, `worker`, `scheduler`, `jobs:*`, `key:status` and `key:reseal` need `jobs`, `views:check` needs `views`, `sessions:purge` needs `views` and `auth`) exit with code 2 and say which
feature to add to `config/app.py`.

Alembic's configuration is built in memory; no `alembic.ini` is written.
"""

import asyncio
import contextlib
import importlib
import importlib.metadata
import json
import inspect
import ipaddress
import keyword
import os
import re
import secrets
import shlex
import signal
import stat
import sys
import tomllib
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, datetime
from importlib import resources
from string import Template
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlsplit

import click
from granian import Granian
from granian.constants import Interfaces
from pydantic import TypeAdapter, ValidationError

from bast._context import finish_left_behind
from bast._naming import pluralize, slugify, snake_case
from bast.app import Bast
from bast.config import load_features
from bast.errors import ConfigurationError, InvalidInput
from bast.graphql import PATH as GRAPHQL_PATH

if TYPE_CHECKING:  # the database extra (alembic, SQLAlchemy) is imported only by the commands that use it
    from bast.docker import Database
    from alembic.config import Config
    from alembic.util.exc import CommandError
    from sqlalchemy.exc import SQLAlchemyError

DEFAULT_APP = "app:app"
RENAME_NOTICE = "'bast' is now 'panther'; the 'bast' command will be removed in the next release."
MIGRATIONS_DIR = "migrations"
FILE_TEMPLATE = "%%(year)d%%(month).2d%%(day).2d_%%(rev)s_%%(slug)s"

_apps: dict[str, Bast] = {}


def _import_target(spec: str) -> object:
    module_name, sep, attr = spec.partition(":")
    if not sep or not module_name or not attr:
        raise click.UsageError(f"Invalid app {spec!r}: expected 'module:attr' (e.g. 'shop.main:app').")
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        raise click.UsageError(
            f"Cannot import app module {module_name!r}: {exc} (pass --app module:attr or set APP_MODULE)"
        ) from exc
    except Exception as exc:
        raise click.UsageError(f"Importing app module {module_name!r} failed: {_describe(exc)}") from exc
    try:
        return getattr(module, attr)
    except AttributeError:
        raise click.UsageError(f"Module {module_name!r} has no attribute {attr!r}.") from None


def _is_factory(target: object) -> bool:
    return not isinstance(target, Bast) and callable(target)


def load_app(spec: str) -> Bast:
    """Import `module:attr` and return the Bast app (building it when `attr` is a factory); cached per command."""
    if spec in _apps:
        return _apps[spec]
    target = _import_target(spec)
    if _is_factory(target):
        try:
            target = target()  # pyright: ignore[reportCallIssue, reportUnknownVariableType]
        except click.ClickException:
            raise
        except Exception as exc:
            raise click.UsageError(f"The app factory {spec!r} failed: {_describe(exc)}") from exc
    if not isinstance(target, Bast):
        raise click.UsageError(f"{spec!r} is not a Bast app or a factory returning one.")
    _apps[spec] = target
    return target


def _app_spec(ctx: click.Context) -> str:
    spec = ctx.obj
    if not isinstance(spec, str) or not spec:
        raise click.UsageError("No app given: pass --app module:attr or set APP_MODULE.")
    return spec


def _require_feature(app: Bast, feature: str) -> None:
    if feature not in app.features:
        raise click.UsageError(f"This command needs the '{feature}' feature: add it to features in config/app.py")


def _database_app(ctx: click.Context) -> tuple[str, Bast]:
    """The app spec and the loaded app, for a command that needs the `database` feature."""
    spec = _app_spec(ctx)
    app = load_app(spec)
    _require_feature(app, "database")
    return spec, app


class DatabaseUnreachable(click.ClickException):
    """The database connection could not be established (raised by the migration environment)."""

    def __init__(self, exc: Exception) -> None:
        from bast.database.engine import tls_hint  # SQLAlchemy is loaded: the environment raised this

        hint = tls_hint(exc)
        super().__init__(
            f"Could not reach the database: {type(exc).__name__} (details withheld: they may contain the database URL)"
            + (f". {hint}" if hint else "")
        )


class BackfillNeeded(click.ClickException):
    """`migration:create` would add `organization_id` to tables that already exist (raised by the migration environment)."""

    exit_code = 2

    def __init__(self) -> None:
        super().__init__(
            "Turning on organizations for existing tables needs a backfill: "
            "run 'panther organizations:backfill --name <organization name>'"
        )


def _database_errors() -> tuple[type[Exception], ...]:
    """`OSError`, plus SQLAlchemy's base error once SQLAlchemy is loaded (never imported here: it may not be installed)."""
    sqlalchemy_exc = sys.modules.get("sqlalchemy.exc")
    if sqlalchemy_exc is None:
        return (OSError,)
    return (OSError, sqlalchemy_exc.SQLAlchemyError)


def _withheld_errors() -> tuple[type[Exception], ...]:
    """The errors whose text can hold a connection URL: the database's, and (once redis-py is loaded) Redis's."""
    redis_exc = sys.modules.get("redis.exceptions")
    if redis_exc is None:
        return _database_errors()
    return (*_database_errors(), redis_exc.RedisError)


_URL_SETTINGS = ("DATABASE_URL", "REDIS_URL")


def _url_secrets(*urls: str | None) -> list[str]:
    """Every URL given, and each one's password (as written and decoded): what to hide, longest first."""
    found: set[str] = set()
    for url in urls:
        if not url:
            continue
        found.add(url)
        try:
            password = urlsplit(url).password
        except ValueError:
            password = None
        if password:
            found.update((password, unquote(password)))
        found.update(_odbc_secrets(url))
    return sorted(found, key=len, reverse=True)


_ODBC_PASSWORD = re.compile(r"(?:^|;)\s*(?:PWD|PASSWORD)\s*=\s*(\{(?:[^}]|\}\})*\}|[^;]*)", re.IGNORECASE)


def _odbc_secrets(url: str) -> set[str]:
    """What an `odbc_connect=` query value (SQL Server) hides: the whole value as written, decoded
    and re-encoded, and the `PWD=` / `Password=` inside it (braced or not)."""
    try:
        values = parse_qs(urlsplit(url).query).get("odbc_connect", [])
    except ValueError:
        return set()
    found: set[str] = set()
    for odbc in values:
        found.update((odbc, quote(odbc), quote_plus(odbc)))
        for match in _ODBC_PASSWORD.finditer(odbc):
            raw = match.group(1)
            password = raw[1:-1].replace("}}", "}") if raw.startswith("{") else raw
            for secret in (raw, password):
                if secret:
                    found.update((secret, quote(secret), quote_plus(secret)))
    return found


def _hide(text: str, secrets: list[str]) -> str:
    """`text` with every secret (a URL, a password, an ODBC string) replaced by `***` where it stands whole: not
    inside a longer run of letters and digits (a one-letter password must not mangle every word holding it)."""
    for secret in secrets:
        text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(secret)}(?![A-Za-z0-9])", "***", text)
    return text


def _configured_urls() -> list[str | None]:
    """The URLs the environment and `./.env` (which `Settings` reads too) give, for when the app is not loaded."""
    urls: list[str | None] = [os.environ.get(name) for name in _URL_SETTINGS]
    try:
        from dotenv import dotenv_values

        values = dotenv_values(Path.cwd() / ".env")
        urls += [values.get(name) for name in _URL_SETTINGS]
    except Exception:  # python-dotenv missing, or the file unreadable: the environment alone
        pass
    return urls


def _describe(exc: Exception) -> str:
    """An error as one line, never carrying values: database, Redis and settings errors can hold a URL or a secret."""
    if isinstance(exc, ValidationError):
        fields = sorted({".".join(str(part) for part in err["loc"]) for err in exc.errors()})
        return f"invalid settings for {', '.join(fields)} (values withheld)"
    if isinstance(exc, _withheld_errors()):
        return f"{type(exc).__name__} (details withheld: they may contain the database or Redis URL)"
    # The app is not loaded here, so the settings are not known: hide what the environment gives.
    return _hide(f"{type(exc).__name__}: {exc}", _url_secrets(*_configured_urls()))


def _mask(text: str, spec: str) -> str:
    """Hide the configured database and Redis URLs, and their passwords, in `text` (defence in depth)."""
    settings = load_app(spec).settings
    redis_url = settings.redis_url.get_secret_value() if settings.redis_url else None
    secrets = _url_secrets(settings.database_url, redis_url)
    if settings.database_url:
        try:  # SQLAlchemy's own reading of the URL, which differs from urllib's for odd passwords
            from sqlalchemy.engine import make_url

            password = make_url(settings.database_url).password
            if password:
                secrets = sorted({*secrets, password}, key=len, reverse=True)
        except Exception:
            pass
    return _hide(text, secrets)


def _failed(exc: "SQLAlchemyError", spec: str, what: str) -> click.ClickException:
    """A SQL error raised while a migration step ran: the DBAPI message says what to fix."""
    detail = str(getattr(exc, "orig", None) or type(exc).__name__)
    return click.ClickException(_mask(f"{what}: {type(exc).__name__}: {detail}", spec))


def _alembic_config(spec: str, *, skip_empty: bool = False, allow_drop_tables: bool = False) -> "Config":
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(Path.cwd() / MIGRATIONS_DIR).replace("%", "%%"))
    config.set_main_option("file_template", FILE_TEMPLATE)
    config.set_main_option("bast_app", spec.replace("%", "%%"))
    config.attributes["skip_empty"] = skip_empty
    config.attributes["allow_drop_tables"] = allow_drop_tables
    return config


def _scaffold(directory: Path) -> None:
    """Create `migrations/` (env.py, script.py.mako, versions/) from the packaged templates; never overwrite."""
    templates = resources.files("bast") / "migrations"
    (directory / "versions").mkdir(parents=True, exist_ok=True)
    for source, target in (("env.py.tmpl", "env.py"), ("script.py.mako", "script.py.mako")):
        destination = directory / target
        if not destination.exists():
            destination.write_text((templates / source).read_text(encoding="utf-8"), encoding="utf-8")


def _command_error(exc: "CommandError") -> click.ClickException:
    message = str(exc)
    if "not up to date" in message:
        message += " Run `panther migration:run` first."
    return click.ClickException(message)


@click.group()
@click.option(
    "--app",
    "app_spec",
    envvar="APP_MODULE",
    default=DEFAULT_APP,
    show_default=True,
    help="The app as module:attr (or set APP_MODULE).",
)
@click.pass_context
def main(ctx: click.Context, app_spec: str | None) -> None:
    """Panther: migrations, keys, roles and the development server."""
    if ctx.info_name == "bast":
        click.echo(RENAME_NOTICE, err=True)
    _apps.clear()
    ctx.obj = app_spec


@main.command("migration:create")
@click.option("-m", "--message", default=None, help="A short description of the change.")
@click.option(
    "--allow-drop-tables",
    is_flag=True,
    help="Also write drop_table for database tables no model declares (left alone by default).",
)
@click.pass_context
def migration_create(ctx: click.Context, message: str | None, allow_drop_tables: bool) -> None:
    """Write a migration for the changes in your models."""
    spec, app = _database_app(ctx)
    from alembic import command
    from alembic.util.exc import CommandError
    from sqlalchemy.exc import SQLAlchemyError

    directory = Path.cwd() / MIGRATIONS_DIR
    _scaffold(directory)
    config = _alembic_config(spec, skip_empty=True, allow_drop_tables=allow_drop_tables)
    from bast.models import registry
    from bast.models.append_only import guards_of
    from bast.models.migrate import (
        RollbackFallback,
        fallback_warning,
        guard_organization_columns,
        owned_sequences,
        portable_rollbacks,
        unfilled_columns,
    )

    unfilled: list[str] = []
    fallbacks: list[RollbackFallback] = []
    generated_on: list[str] = []

    def find_unfilled(context: Any, revision: Any, directives: list[Any]) -> None:
        # Alembic runs this before env.py's own hook, so every project gets these, whatever its env.py: tables
        # gaining `organization_id` must be empty (else the backfill), the warning about unfilled columns, and
        # Bast's own types in the downgrade of a dropped table or column (a rollback that works on every database).
        if "organizations" in app.features and guard_organization_columns(context.connection, directives):
            raise BackfillNeeded()
        unfilled[:] = unfilled_columns(directives)
        # Last: it retypes, in place, the reflected columns the revision's drops share with their downgrade.
        dialect = "mariadb" if getattr(context.dialect, "is_mariadb", False) else context.dialect.name
        generated_on[:] = [dialect]
        fallbacks[:] = portable_rollbacks(
            directives,
            features=frozenset(app.features),
            public_ids=registry.configured_public_ids(),
            dialect=dialect,
            owned_sequences=owned_sequences(context.connection),
        )

    try:
        revisions = command.revision(
            config, message=message, autogenerate=True, process_revision_directives=find_unfilled
        )
    except CommandError as exc:
        raise _command_error(exc) from exc
    except SQLAlchemyError as exc:
        raise _failed(exc, spec, "Could not generate the migration") from exc
    created = [rev for rev in (revisions if isinstance(revisions, list) else [revisions]) if rev is not None]
    if not created:
        click.echo("No changes detected")
        return
    for rev in created:
        click.echo(f"Created {Path(rev.path).relative_to(Path.cwd())}")
    drops: list[str] = config.attributes.get("drops", [])
    if drops:
        click.echo("WARNING: this migration drops data: " + ", ".join(drops), err=True)
        click.echo("Review it before running `panther migration:run`.", err=True)
    if fallbacks:
        for fallback in fallbacks:
            click.echo(fallback_warning(fallback, generated_on[0]), err=True)
        click.echo("See 'Dropped tables and columns' in the migration:create docs.", err=True)
    # An env.py that kept the `_unfilled` hook of an earlier build reports the same columns: each is said once.
    for column in dict.fromkeys([*unfilled, *config.attributes.get("unfilled", [])]):
        table = registry.metadata.tables.get(column.removeprefix("column ").rpartition(".")[0])
        lifted = "" if table is None or not guards_of(table) else ", inside append_only_lifted (its rows are append-only)"
        click.echo(
            f"WARNING: existing rows need a value for {column}: give it a database default or fill it in the "
            f"revision{lifted}",
            err=True,
        )


def _run_migration(spec: str, step: Callable[["Config"], None], what: str) -> None:
    from alembic.util.exc import CommandError
    from sqlalchemy.exc import SQLAlchemyError

    if not (Path.cwd() / MIGRATIONS_DIR / "env.py").is_file():
        raise click.ClickException("No migrations directory here; run `panther migration:create` first.")
    try:
        step(_alembic_config(spec))
    except CommandError as exc:
        raise click.ClickException(str(exc)) from exc
    except SQLAlchemyError as exc:
        raise _failed(exc, spec, what) from exc
    except Exception as exc:
        if type(exc).__name__ != "BackfillRefused":  # raised by the backfill migration, which says why
            raise
        raise click.ClickException(_mask(f"{what}: {exc}", spec)) from exc


@main.command("migration:run")
@click.option("--to", "target", default="head", show_default=True, help="Revision to migrate to ('base' undoes all).")
@click.pass_context
def migration_run(ctx: click.Context, target: str) -> None:
    """Apply migrations to the database."""
    spec, _ = _database_app(ctx)
    from alembic import command

    if target == "base":
        _run_migration(spec, lambda config: command.downgrade(config, "base"), "Migration failed")
    else:
        _run_migration(spec, lambda config: command.upgrade(config, target), "Migration failed")
    click.echo(f"Migrated to {target}")


@main.command("migration:rollback")
@click.pass_context
def migration_rollback(ctx: click.Context) -> None:
    """Undo the latest migration."""
    spec, _ = _database_app(ctx)
    from alembic import command

    _run_migration(spec, lambda config: command.downgrade(config, "-1"), "Rollback failed")
    click.echo("Rolled back one migration")


@main.command("migration:reset")
@click.option("--yes", "-y", is_flag=True, help="Do not ask for confirmation.")
@click.pass_context
def migration_reset(ctx: click.Context, yes: bool) -> None:
    """Undo every migration (drops the tables they created and their data)."""
    spec, _ = _database_app(ctx)
    if not yes:
        click.confirm("This undoes every migration and drops their tables and data. Continue?", abort=True)
    from alembic import command

    _run_migration(spec, lambda config: command.downgrade(config, "base"), "Reset failed")
    click.echo("Reset to base")


_SLUG = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


@main.command("organizations:backfill")
@click.option("--name", required=True, help="The organization every existing row and user moves into.")
@click.option("--slug", default=None, help="Its slug (default: made from the name).")
@click.pass_context
def organizations_backfill(ctx: click.Context, name: str, slug: str | None) -> None:
    """Write the migration that moves existing rows and users into one organization."""
    spec, app = _database_app(ctx)
    _require_feature(app, "organizations")
    name = name.strip()
    if not name or len(name) > 200 or not name.isprintable():
        raise click.UsageError("--name must be 1 to 200 printable characters.")
    slug = slugify(name) if slug is None else slug
    if len(slug) > 100 or not _SLUG.fullmatch(slug):
        raise click.UsageError("--slug must be lower-case letters and digits joined by '-' (at most 100).")
    from alembic.util.exc import CommandError

    from bast.organizations.backfill import write_backfill

    _scaffold(Path.cwd() / MIGRATIONS_DIR)
    try:
        path = write_backfill(_alembic_config(spec), app.features, name, slug)
    except CommandError as exc:
        raise _command_error(exc) from exc
    except ConfigurationError as exc:  # the models cannot be built without organizations
        raise click.UsageError(f"Could not write the backfill: {exc}") from exc
    click.echo(f"Created {path.relative_to(Path.cwd())}")
    click.echo(f"Every existing row and user moves into the organization {name!r} ({slug}).")
    warning = _ddl_warning(app.settings.database_url)
    if warning:
        click.echo(warning, err=True)
    click.echo("Review it, then run `panther migration:run`.")


_OWNER_ROLE: Final = (
    "run it as the role that owns the tables (DATABASE_URL), not the app's own INSERT and SELECT role: "
    "docs/deployment/configuration.md#database-roles-for-the-change-log"
)


@main.command("audit:prune")
@click.option("--older-than", "older_than", type=click.IntRange(min=1), default=None, metavar="DAYS",
              help="Delete entries older than DAYS (default: AUDIT_RETENTION_DAYS, or CHANGE_LOG_RETENTION_DAYS).")
@click.option("--change-log", "change_log", is_flag=True, help="Prune the change log (bast_changes), not the audit log.")
@click.option("--dry-run", "dry_run", is_flag=True, help="Count the entries that would go; delete nothing.")
@click.option("--yes", "yes", is_flag=True, help="MySQL and MariaDB: accept that the change log is unguarded while each batch runs.")
@click.pass_context
def audit_prune(ctx: click.Context, older_than: int | None, change_log: bool, dry_run: bool, yes: bool) -> None:
    """Delete audit log (or, with --change-log, change log) entries older than the retention.

    Pruning happens only when this command runs: schedule it (cron) as the role that owns the tables.
    """
    spec, app = _database_app(ctx)
    _require_feature(app, "audit")
    setting, days = (
        ("CHANGE_LOG_RETENTION_DAYS", app.settings.change_log_retention_days)
        if change_log
        else ("AUDIT_RETENTION_DAYS", app.settings.audit_retention_days)
    )
    if older_than is not None:
        days = older_than
    elif days == 0:
        raise click.UsageError(f"Entries are kept for ever ({setting}=0): pass --older-than DAYS to prune.")
    import sqlalchemy as sa
    from sqlalchemy.exc import SQLAlchemyError

    from bast.audit import AuditEntry
    from bast.change_log import APPEND_ONLY, ChangeEntry
    from bast.database import retention

    if change_log:
        table: sa.Table = ChangeEntry.__table__  # pyright: ignore[reportAttributeAccessIssue]
        work = retention.prune(table, older_than_days=days, triggers=APPEND_ONLY, dry_run=dry_run, confirm_unguarded=yes)
    else:
        table = AuditEntry.__table__  # pyright: ignore[reportAttributeAccessIssue]
        work = retention.prune(table, older_than_days=days, dry_run=dry_run)
    try:
        pruned = asyncio.run(_closing(app, work))
    except retention.PruneRefused as exc:
        raise click.UsageError(str(exc)) from None
    except SQLAlchemyError as exc:
        raise _failed(exc, spec, f"The prune failed ({_OWNER_ROLE})") from None
    what = "change log" if change_log else "audit log"
    noun = "entry" if pruned.deleted == 1 else "entries"
    verb = "Would delete" if dry_run else "Deleted"
    click.echo(f"{verb} {pruned.deleted} {what} {noun} older than {pruned.cutoff.isoformat()}.")


@main.command("search:migration")
@click.option("--language", default=None, help="The text-search language (default: the one in config/search.py).")
@click.pass_context
def search_migration(ctx: click.Context, language: str | None) -> None:
    """Write the migration that creates the search tables (or moves them to another language)."""
    spec, app = _database_app(ctx)
    _require_feature(app, "search")
    from alembic.util.exc import CommandError

    from bast.search import runtime
    from bast.search.migration import write_search_migration

    _scaffold(Path.cwd() / MIGRATIONS_DIR)
    try:
        path = write_search_migration(_alembic_config(spec), language or runtime().language)
    except CommandError as exc:
        raise _command_error(exc) from exc
    except ConfigurationError as exc:  # an unknown language
        raise click.UsageError(str(exc)) from exc
    click.echo(f"Created {path.relative_to(Path.cwd())}")
    warning = _ddl_warning(app.settings.database_url)
    if warning:
        click.echo(warning, err=True)
    if "_search_language_" in path.name:  # every entry is kept: nothing to reindex
        click.echo("Review it, then run `panther migration:run`.")
    else:
        click.echo("Review it, then run `panther migration:run`, then `panther search:reindex` for records saved before.")


@main.command("search:reindex")
@click.argument("model", required=False)
@click.option("--organization", "organization", type=int, default=None, metavar="ID", help="Only this organization's records.")
@click.pass_context
def search_reindex(ctx: click.Context, model: str | None, organization: int | None) -> None:
    """Rebuild the search entries of MODEL (default: every searchable model), from the records."""
    spec, app = _database_app(ctx)
    _require_feature(app, "search")
    from bast.search.reindex import ReindexRefused, resolve_models

    try:
        resolve_models(model, organization)
    except ReindexRefused as exc:
        raise click.UsageError(exc.message) from None
    if "jobs" in app.features and app.settings.queue_driver != "memory":
        spec, app = _queue_app(ctx, what=_MEMORY_COMMAND)
        job_id = _run_queue_command(app, spec, _queue_reindex(model, organization), "Could not queue the reindex")
        click.echo(f"Queued search.reindex {job_id}: a worker serving the 'search' queue runs it (panther worker --queue search)")
        return
    _run_queue_command(app, spec, _reindex_inline(model, organization), "The reindex failed")


async def _queue_reindex(model: str | None, organization: int | None) -> str:
    from bast.search.reindex import queue_reindex

    await _check_queue()
    return await queue_reindex(model, organization)


async def _reindex_inline(model: str | None, organization: int | None) -> int:
    from bast.search.reindex import reindex_inline

    return await reindex_inline(model, organization, echo=click.echo)


def _ddl_warning(database_url: str | None) -> str | None:
    """The warning for a database whose failed DDL cannot be rolled back (from the URL: nothing connects)."""
    if not database_url:
        return None
    from sqlalchemy.engine import make_url

    from bast.database.dialect import _ddl_warning as ddl_warning  # pyright: ignore[reportPrivateUsage]

    return ddl_warning(make_url(database_url).get_backend_name())


def _env_line(name: str) -> re.Pattern[str]:
    return re.compile(rf"^{re.escape(name)}=(.*)$", re.MULTILINE)


def _env_value(text: str, name: str) -> str | None:
    """The value of `name` in env-file `text` (stripped, quotes removed); None when the line is absent."""
    found = _env_line(name).search(text)
    return None if found is None else found.group(1).strip().strip("'\"")


def _set_env_value(text: str, name: str, value: str | None) -> str:
    """`text` with `name` set to `value` (appended when absent); None removes the line."""
    found = _env_line(name).search(text)
    if value is None:
        if found is None:
            return text
        end = found.end() + 1 if text[found.end() : found.end() + 1] == "\n" else found.end()
        return text[: found.start()] + text[end:]
    line = f"{name}={value}"
    if found is not None:
        return text[: found.start()] + line + text[found.end() :]
    return text + ("" if not text or text.endswith("\n") else "\n") + line + "\n"


def _write_app_key(path: Path, *, force: bool) -> None:
    """Set `APP_KEY` in the env file `path` (created with mode 0600 when missing); never prints the key."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if _env_value(text, "APP_KEY") and not force:
        raise click.ClickException(
            "APP_KEY is already set in .env; pass --force to replace it (this invalidates tokens)."
        )
    text = _set_env_value(text, "APP_KEY", secrets.token_urlsafe(48))
    created = not path.exists()
    path.write_text(text, encoding="utf-8")
    if created:
        path.chmod(0o600)


@main.command("generate:key")
@click.option("--force", is_flag=True, help="Replace an APP_KEY that is already set.")
def generate_key(force: bool) -> None:
    """Write a new random APP_KEY into ./.env."""
    _write_app_key(Path.cwd() / ".env", force=force)
    click.echo("Application key set in .env")


_ROTATED_NAMES = ("APP_KEY", "APP_KEY_NEXT", "APP_KEY_PREVIOUS")


def _keys_in_environment() -> list[str]:
    """The key variables set in the real environment, named as they are set (matched ignoring case, as
    settings read them). Such a variable wins over .env, so editing .env would change nothing."""
    wanted = {name.lower() for name in _ROTATED_NAMES}
    return sorted(name for name in os.environ if name.lower() in wanted)


def _env_problem(text: str) -> str | None:
    """Why key:rotate must not edit env-file `text`, or None. It edits one plain `NAME=value` line per key
    name, so it refuses a name set twice (the last line wins, in a form it might not rewrite), a line in
    another form (`export NAME=`, spaces around `=`, another case, indented, a trailing comment, a
    variable reference), and a line it would find inside another variable's quoted value. Names only,
    never values."""
    import io

    from dotenv import dotenv_values
    from dotenv.parser import parse_stream

    effective = dotenv_values(stream=io.StringIO(text))
    bindings = [
        (name, binding)
        for binding in parse_stream(io.StringIO(text))
        for name in _ROTATED_NAMES
        if binding.key is not None and binding.key.lower() == name.lower()
    ]
    found: dict[str, int] = {}
    for name, _ in bindings:
        found[name] = found.get(name, 0) + 1
        if found[name] > 1:
            return f"{name} is set more than once in .env (the last one wins): keep one {name}= line, by hand"
    for name, binding in bindings:
        line = binding.original.string.strip("\r\n")
        if not re.fullmatch(rf"{re.escape(name)}=[^\r\n]*", line) or _env_value(line, name) != effective.get(name):
            return (
                f"The {name} line in .env is in a form key:rotate does not edit (it edits plain {name}=value "
                "lines: no export, no spaces around =, no comment after the value): fix it by hand"
            )
    for name in _ROTATED_NAMES:
        if len(_env_line(name).findall(text)) != found.get(name, 0):
            return f"A {name}= line in .env is part of another value: fix the file by hand"
    return None


def _effective_env(path: Path) -> dict[str, str | None]:
    """What settings will read from the env file at `path` (python-dotenv, as pydantic-settings reads it)."""
    from dotenv import dotenv_values

    return dict(dotenv_values(path, encoding="utf-8"))


def _write_env_file(path: Path, text: str) -> tuple[int, int]:
    """Replace the env file at `path` with `text` in one step, private: written to a temporary file
    beside it (mode 0600, or the file's own mode with group and other bits cleared), synced, then
    renamed over it, so a failure part-way leaves the old file whole and no reader sees half a file.
    A symbolic link is followed (its target is replaced; the link stays). The new file belongs to
    whoever runs this. Returns the file's mode before and after."""
    import tempfile

    path = path.resolve()
    mode = stat.S_IMODE(path.stat().st_mode)
    private = mode & 0o700 or 0o600
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as file:
            os.chmod(temporary, private)  # by path: os.fchmod is POSIX-only before Python 3.13
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return mode, private


@main.command("key:rotate")
@click.option(
    "--stage",
    is_flag=True,
    help="Write a new key to APP_KEY_NEXT (step one of a rotation).",
)
@click.option(
    "--leaked",
    is_flag=True,
    help="Replace a leaked APP_KEY now. The old key is not kept, nor (unless --keep-previous) any previous key.",
)
@click.option(
    "--keep-previous",
    is_flag=True,
    help="With --leaked: keep the APP_KEY_PREVIOUS keys other than the leaked one. Kept keys stay fully trusted "
    "(they still verify and decrypt): keep them only if you are sure they were not exposed.",
)
@click.option("--yes", is_flag=True, help="With --leaked: do not ask before replacing the key (for scripts).")
def key_rotate(stage: bool, leaked: bool, keep_previous: bool, yes: bool) -> None:
    """Rotate APP_KEY in ./.env: stage a new key, promote it, or replace a leaked one.

    Refuses, changing nothing, when a key is set in the real environment (it would win over .env) or
    when .env sets a key twice or in a form it does not edit. Never prints a key."""
    from bast.keys import split_keys
    from bast.modules.auth import MIN_APP_KEY_BYTES

    if stage and leaked:
        raise click.UsageError("--stage and --leaked cannot be used together.")
    if (keep_previous or yes) and not leaked:
        raise click.UsageError("--keep-previous and --yes go with --leaked only.")
    in_environment = _keys_in_environment()
    if in_environment:
        raise click.ClickException(
            f"{', '.join(in_environment)} is set in the environment, which wins over .env: key:rotate cannot "
            "rotate it. Set APP_KEY, APP_KEY_NEXT and APP_KEY_PREVIOUS where the environment is set, or unset "
            "them there and keep the keys in .env"
        )
    path = Path.cwd() / ".env"
    if not path.exists():
        raise click.ClickException("No ./.env to rotate; run `panther generate:key` first.")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:  # unreadable to this user: the reason, never the content
        raise click.ClickException(f"Could not read .env ({type(exc).__name__}): nothing was changed") from None
    problem = _env_problem(text)
    if problem is not None:
        raise click.ClickException(f"{problem}. Nothing was changed")
    current = _env_value(text, "APP_KEY")
    if not current:
        raise click.ClickException("No APP_KEY in ./.env to rotate; run `panther generate:key` first.")
    staged = _env_value(text, "APP_KEY_NEXT")
    previous = split_keys(_env_value(text, "APP_KEY_PREVIOUS") or "")
    if stage:
        if staged:
            raise click.ClickException(
                "A key is already staged in APP_KEY_NEXT; run `panther key:rotate` to promote it."
            )
        text = _set_env_value(text, "APP_KEY_NEXT", secrets.token_urlsafe(48))
        lines = [
            "New key staged in .env as APP_KEY_NEXT.",
            "Next: restart every process (staggered is fine), then run `panther key:rotate`.",
        ]
    elif leaked:
        kept = [key for key in previous if key != current] if keep_previous else []
        _confirm_leak(yes)
        text = _set_env_value(text, "APP_KEY", secrets.token_urlsafe(48))
        text = _set_env_value(text, "APP_KEY_PREVIOUS", ",".join(kept) or None)
        text = _set_env_value(text, "APP_KEY_NEXT", None)
        lines = ["APP_KEY replaced in .env; the old key was not kept."]
        removed = len(previous) - len(kept)
        lines.append(f"Removed {removed} previous {'key' if removed == 1 else 'keys'} from APP_KEY_PREVIOUS.")
        if kept:
            lines.append(
                f"Kept {len(kept)} previous {'key' if len(kept) == 1 else 'keys'} in APP_KEY_PREVIOUS: "
                "they stay fully trusted (they still verify and decrypt). Keep them only if you are sure "
                "they were not exposed; otherwise run `panther key:rotate --leaked` again without --keep-previous."
            )
        lines.append(
            "Next: stop every process and restart them together, then run `panther jobs:failed` and "
            "`panther jobs:reseal JOB_ID` to review parked jobs."
        )
    else:
        if not staged:
            raise click.ClickException("No key is staged; run `panther key:rotate --stage` first.")
        if len(staged.encode()) < MIN_APP_KEY_BYTES or staged == current:
            raise click.ClickException(
                f"APP_KEY_NEXT is shorter than {MIN_APP_KEY_BYTES} bytes or the same as APP_KEY: fix it by hand, "
                "or run `panther key:rotate --leaked` to replace APP_KEY outright. Nothing was changed"
            )
        if "," in current or current != current.strip():
            raise click.ClickException(
                "APP_KEY has a comma or surrounding spaces, so it would not survive the move into the "
                "comma-separated APP_KEY_PREVIOUS: fix it by hand, or run `panther key:rotate --leaked` to "
                "replace it outright. Nothing was changed"
            )
        kept_keys = ",".join((current, *(key for key in previous if key not in (current, staged))))
        text = _set_env_value(text, "APP_KEY", staged)
        text = _set_env_value(text, "APP_KEY_PREVIOUS", kept_keys)
        text = _set_env_value(text, "APP_KEY_NEXT", None)
        lines = [
            "Staged key promoted to APP_KEY in .env; the old key moved to APP_KEY_PREVIOUS.",
            "Next: restart every process (staggered is fine), then run `panther key:reseal`, then `panther key:status`.",
        ]
    expected = {name: _env_value(text, name) for name in _ROTATED_NAMES}
    if _env_problem(text) is not None:  # never write what this command would itself refuse to read
        raise click.ClickException("key:rotate could not edit .env safely: fix it by hand. Nothing was changed")
    try:
        before, after = _write_env_file(path, text)
    except OSError as exc:  # the file's path and the reason, never its content
        raise click.ClickException(f"Could not write .env ({type(exc).__name__}): it was left as it was") from None
    if before & 0o077:  # group or other bits were set: say what they were and what was written
        click.echo(
            f".env was open to other users: its permissions were changed from {before:04o} to {after:04o} (owner only)."
        )
    effective = _effective_env(path)
    if any(effective.get(name) != value for name, value in expected.items()):
        raise click.ClickException(
            ".env was written but does not read back as key:rotate wrote it: check the APP_KEY, APP_KEY_NEXT "
            "and APP_KEY_PREVIOUS lines by hand before restarting anything"
        )
    click.echo("\n".join(lines))


def _confirm_leak(yes: bool) -> None:
    """Before a leak rotation: say that queued mail and the secret inputs of queued jobs need the old key
    to be resealed, and ask. `--yes` skips the question; without a terminal and without `--yes` it
    refuses rather than guess."""
    click.echo(
        "Queued mail and the secret inputs of queued jobs were sealed with the current APP_KEY: resealing them "
        "later (`panther jobs:reseal`) needs that old key, and this replaces it. If mail or jobs with secret "
        "inputs are queued, copy the current APP_KEY from .env somewhere safe first."
    )
    if yes:
        return
    if not _stdin_is_terminal():
        raise click.ClickException("No terminal to confirm on: pass --yes to replace the key. Nothing was changed")
    if not _confirmed("Replace APP_KEY now?"):
        raise click.ClickException("Not replaced: .env is unchanged")


# (template under templates/project, path in the new project)
_PROJECT_FILES = (
    ("app.py.tmpl", "app.py"),
    ("config/__init__.py.tmpl", "config/__init__.py"),
    ("config/app.py.tmpl", "config/app.py"),
    ("models/__init__.py.tmpl", "models/__init__.py"),
    ("actions/__init__.py.tmpl", "actions/__init__.py"),
    ("policies/__init__.py.tmpl", "policies/__init__.py"),
    ("notifications/__init__.py.tmpl", "notifications/__init__.py"),
    ("env.example.tmpl", ".env.example"),
    ("gitignore.tmpl", ".gitignore"),
    ("pytest.ini.tmpl", "pytest.ini"),
    ("pyproject.toml.tmpl", "pyproject.toml"),
    ("tests/__init__.py.tmpl", "tests/__init__.py"),
    ("tests/conftest.py.tmpl", "tests/conftest.py"),
    ("tests/test_health.py.tmpl", "tests/test_health.py"),
)


def _template(*parts: str) -> str:
    source = resources.files("bast") / "templates"
    for part in parts:
        source = source / part
    return source.read_text(encoding="utf-8")


_BAST_REPOSITORY = "https://github.com/moluwole/Bast"


def _is_bast_repository(url: object) -> bool:
    """Whether `url` (from `direct_url.json`) is the Bast repository on GitHub, over https. A fork's or a
    mirror's commit may not exist there, so only this one's commit is pinned."""
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    path = parts.path.rstrip("/").removesuffix(".git")
    return (
        parts.scheme in ("https", "git+https")
        and parts.netloc.lower() == "github.com"
        and path.lower() == urlsplit(_BAST_REPOSITORY).path.lower()
    )


def _bast_commit() -> str | None:
    """The commit this install of Bast was made from, when that was the Bast repository itself (not a fork
    or a mirror); None otherwise (an editable or local install, or no commit recorded)."""
    commit: object = None
    try:
        raw = importlib.metadata.distribution("Bast").read_text("direct_url.json")
        origin: Any = json.loads(raw) if raw else None
        if isinstance(origin, dict) and _is_bast_repository(cast("dict[str, Any]", origin).get("url")):
            vcs: Any = cast("dict[str, Any]", origin).get("vcs_info")
            if isinstance(vcs, dict) and cast("dict[str, Any]", vcs).get("vcs") == "git":
                commit = cast("dict[str, Any]", vcs).get("commit_id")
    except (importlib.metadata.PackageNotFoundError, ValueError, OSError):
        pass
    return commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) else None


# A public release version in the normal form PyPI publishes: no dev segment (`.dev3`), no local one (`+g1a2b`).
_RELEASE_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?")


def _bast_release() -> str | None:
    """The running Bast's version when it is a release from a package index, which a new project can take
    from PyPI; None for a development build, which it takes from git (`_bast_source`).

    It is a release when all of these hold: the installed distribution has no `direct_url.json` (it was
    installed from an index, not from git, a local path, a wheel file or an editable checkout, any of which
    can carry a release's version on other code); its version is a public release in normal form, with no
    dev or local segment; and the `bast` module running is that distribution's own files, at that version
    (not a checkout on `sys.path` in front of it, which may say the same version)."""
    import bast

    try:
        distribution = importlib.metadata.distribution("Bast")
        if distribution.read_text("direct_url.json") is not None:
            return None
        version = distribution.version or ""  # None when the metadata has no Version
        installed = Path(str(distribution.locate_file("bast"))).resolve()
        running = Path(bast.__file__).resolve().parent
    except (importlib.metadata.PackageNotFoundError, ValueError, OSError, TypeError):
        return None
    if running != installed or not _RELEASE_VERSION.fullmatch(version) or version != bast.__version__:
        return None
    return version


def _bast_requirement(extras: str, release: str | None) -> str:
    """The Bast requirement for these extras: pinned to `release` (an exact pin, as uv and pip take a
    pre-release only when the requirement names one), or bare for a development build."""
    return f"Bast[{extras}]=={release}" if release else f"Bast[{extras}]"


def _bast_git_reference() -> str:
    """Bast's git URL as a requirement's direct reference, at `_bast_commit()` or else `main`."""
    return f"git+{_BAST_REPOSITORY}@{_bast_commit() or 'main'}"


def _bast_source(release: str | None) -> str:
    """The `[tool.uv.sources]` table for Bast in a new project's pyproject.toml, as lines to append: empty
    for a `release` (`_bast_release`), whose Bast comes from PyPI; for a development build, git, at
    `_bast_commit()` when it was installed from a commit of the Bast repository, else following `main`."""
    if release:
        return ""
    if commit := _bast_commit():
        source = f'{{ git = "{_BAST_REPOSITORY}", rev = "{commit}" }}'
    else:
        source = f'{{ git = "{_BAST_REPOSITORY}", branch = "main" }}  # follows main: pin a commit with rev = "<sha>"'
    return f"\n[tool.uv.sources]\nbast = {source}\n"


_PROJECT_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9_-])?")
_MAX_PROJECT_NAME = 255
# Windows device names, which no directory can have there (with or without an extension: `nul.txt`).
_RESERVED_PROJECT_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}
)


def _check_project_name(name: str) -> None:
    """NAME is one directory name in the current directory, the same on every OS: never a path, `.`,
    `..`, a hidden name or a Windows device name."""
    if not name:
        raise click.UsageError("A project name is required.")
    if "/" in name or "\\" in name:
        raise click.UsageError(
            f"{name!r} is a path; give one directory name and run `panther new` from the folder it should go in."
        )
    if len(name) > _MAX_PROJECT_NAME:
        raise click.UsageError(f"A project name is at most {_MAX_PROJECT_NAME} characters long.")
    if not _PROJECT_NAME.fullmatch(name):
        raise click.UsageError(
            f"{name!r} cannot be a project name: use only letters, digits, '.', '_' and '-', "
            "starting with a letter or digit and not ending with '.'."
        )
    if name.split(".")[0].lower() in _RESERVED_PROJECT_NAMES:
        raise click.UsageError(f"{name!r} cannot be a project name: Windows reserves it for a device.")
    if _distribution_name(name) == "bast":
        raise click.UsageError(
            f"{name!r} cannot be a project name: the project would depend on itself (it needs Bast). Pick another name."
        )


def _development_env(example: str) -> str:
    """The new project's own .env: `.env.example` with DEBUG on and APP_ENV=local, since it is the developer's
    local file."""
    env, count = re.subn(r"^# DEBUG=false$", "DEBUG=true", example, count=1, flags=re.M)
    if count != 1:  # the template is ours: a test keeps the line there
        raise RuntimeError("the project template's .env.example has no '# DEBUG=false' line")
    env, count = re.subn(r"^# APP_ENV=production$", "APP_ENV=local", env, count=1, flags=re.M)
    if count != 1:
        raise RuntimeError("the project template's .env.example has no '# APP_ENV=production' line")
    return env


# (template under templates/pages, path in the new project): `panther new --pages`
_PAGES_FILES = (
    ("views/__init__.py.tmpl", "views/__init__.py"),
    ("views/home.py.tmpl", "views/home.py"),
    ("templates/base.html.tmpl", "templates/base.html"),
    ("static/app.css.tmpl", "static/app.css"),
)
_DEVELOPMENT_DATABASE: Final = "sqlite+aiosqlite:///app.db"


def _with_pages(root: Path, *, sign_in: bool) -> None:
    """Turn the new project at `root` into one that serves pages (and, with `sign_in`, a cookie sign-in)."""
    for source, target in _PAGES_FILES:
        destination = root / target
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(_template("pages", *source.split("/")), encoding="utf-8")
    home = "home_sign_in.html.tmpl" if sign_in else "home.html.tmpl"
    (root / "templates" / "home.html").write_text(_template("pages", "templates", home), encoding="utf-8")
    features = '["database", "auth", "views"]' if sign_in else '["views"]'
    _replace_once(root / "config" / "app.py", "features: list[str] = []", f"features: list[str] = {features}")
    _replace_once(root / "app.py", '"actions", "notifications"]', '"actions", "notifications", "views"]')
    extras = "sqlite,auth,views" if sign_in else "sqlite,views"
    _replace_once(root / "pyproject.toml", '"Bast[sqlite]', f'"Bast[{extras}]')  # keeps a release's pin
    if sign_in:
        _replace_once(root / ".env", "# DATABASE_URL=", f"DATABASE_URL={_DEVELOPMENT_DATABASE}")


def _replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    if text.count(old) != 1:  # the templates are ours: tests/test_scaffold.py keeps them in step
        raise RuntimeError(f"the project template {path.name} has no single {old!r}")
    path.write_text(text.replace(old, new), encoding="utf-8")


def _pip_line(extras: str, release: str | None) -> str:
    """The quoted requirement `pip install` needs for these extras: the release from PyPI, or for a
    development build Bast from git (a bare `Bast[...]` would get the old 1.x from PyPI)."""
    requirement = _bast_requirement(extras, release)
    return shlex.quote(requirement if release else f"{requirement} @ {_bast_git_reference()}")


def _distribution_name(name: str) -> str:
    """NAME as a normalised (PEP 503) project name, which `uv` requires of `[project] name`."""
    return re.sub(r"[-_.]+", "-", name).strip("-").lower()


@main.command("new")
@click.argument("name")
@click.option("--pages", is_flag=True, help="Serve server-rendered pages: the 'views' feature, a home page, templates/ and static/.")
@click.option("--sign-in", "sign_in", is_flag=True, help="Pages with a cookie sign-in (implies --pages; turns on 'database' and 'auth', SQLite in .env).")
def new(name: str, pages: bool, sign_in: bool) -> None:
    """Create a project directory NAME with no features on and a fresh APP_KEY.

    NAME is a single directory name made of letters, digits, '.', '_' and '-', starting with a
    letter or digit, not ending with '.' and not a Windows device name (con, nul, com1, ...). It is
    created in the current directory; an existing empty directory is used, a symbolic link is not.

    --pages starts it with the 'views' feature on: a home page (views/home.py), templates/ and static/.
    --sign-in also turns on 'database' and 'auth' (a SQLite database in .env) for the cookie sign-in at /sign-in."""
    _check_project_name(name)
    root = Path.cwd() / name
    if root.is_symlink():
        raise click.ClickException(f"{name} is a symbolic link; give the name of a new or empty directory.")
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise click.ClickException(f"{name} already exists and is not an empty directory.")
    root.mkdir(parents=True, exist_ok=True)
    release = _bast_release()
    for source, target in _PROJECT_FILES:
        destination = root / target
        destination.parent.mkdir(parents=True, exist_ok=True)
        text = _template("project", *source.split("/"))
        if target == "pyproject.toml":
            text = Template(text).substitute(
                name=_distribution_name(name),
                bast_requirement=_bast_requirement("sqlite", release),
                bast_source=_bast_source(release),
            )
        destination.write_text(text, encoding="utf-8")
    env = root / ".env"
    env.touch(mode=0o600)
    env.write_text(_development_env((root / ".env.example").read_text(encoding="utf-8")), encoding="utf-8")
    _write_app_key(env, force=False)
    if pages or sign_in:
        _with_pages(root, sign_in=sign_in)
    click.echo(f"Created {name}/ with a new APP_KEY in {name}/.env")
    if sign_in:
        click.echo(f"It needs: pip install {_pip_line('views,auth,sqlite', release)}")
        click.echo(
            f"Next: cd {name} && panther migration:create -m init && panther migration:run && panther run   "
            "(register a user with POST /api/auth/register, then sign in at /sign-in)"
        )
    elif pages:
        click.echo(f"It needs: pip install {_pip_line('views', release)}")
        click.echo(f"Next: cd {name} && panther run   (the home page is views/home.py)")
    else:
        click.echo(f"Next: cd {name} && panther run   (features are chosen in config/app.py)")


_COMPOSE_DATABASES = ("postgres", "mysql")
_OTHER_DATABASES = {
    "sqlite": "SQLite runs inside the app's own container, so Compose has no database server for it",
    "mssql": "SQL Server needs Microsoft's ODBC driver in the image, which the generated Dockerfile does not install",
    "oracle": "Oracle is supported best-effort only, with no Compose service",
}


def _compose_database(features: tuple[str, ...], database: str | None) -> "Database":
    """The `--database` for Compose: postgres (the default, said so) or mysql; ignored without `database`."""
    chosen = database.strip().lower() if database is not None else None
    if chosen is not None and chosen not in _COMPOSE_DATABASES:
        reason = _OTHER_DATABASES.get(chosen, f"{database!r} is not a database Compose can run")
        raise click.UsageError(f"--database: {reason}; use postgres or mysql.")
    if "database" not in features:
        if chosen is not None:
            click.echo("WARNING: the 'database' feature is off in config/app.py, so --database is ignored.", err=True)
        return "postgres"
    if chosen is None:
        click.echo("Database: postgres (the default; pass --database mysql for MySQL).")
        return "postgres"
    return chosen


def _project_name() -> str:
    """pyproject.toml's `[project] name`, else the directory's name: names the Compose image."""
    try:
        name: object = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8")).get("project", {}).get("name")
    except (OSError, ValueError, AttributeError):
        name = None
    return name if isinstance(name, str) and name else Path.cwd().name


def _check_writable(files: dict[str, str], *, force: bool) -> None:
    """Refuse, before anything is written, every target `panther docker` could not write whole."""
    paths = [Path(name) for name in files]
    links = [path.name for path in paths if path.is_symlink()]
    if links:
        raise click.ClickException(f"{', '.join(links)}: a symbolic link; remove it first. Nothing was written.")
    directories = [path.name for path in paths if path.is_dir()]
    if directories:
        what = "is a directory; remove it" if len(directories) == 1 else "are directories; remove them"
        raise click.ClickException(f"{', '.join(directories)} {what} first. Nothing was written.")
    existing = [path for path in paths if path.exists()]
    if existing and not force:
        raise click.ClickException(
            f"{', '.join(path.name for path in existing)} already exist{'s' if len(existing) == 1 else ''}; nothing "
            "was written. Pass --force to replace them."
        )
    locked = [path.name for path in existing if not os.access(path, os.W_OK)]
    if locked:
        verb = "is" if len(locked) == 1 else "are"
        raise click.ClickException(f"{', '.join(locked)} {verb} not writable; nothing was written.")
    if len(existing) < len(paths) and not os.access(Path.cwd(), os.W_OK | os.X_OK):
        raise click.ClickException(f"The directory {Path.cwd()} is not writable; nothing was written.")


def _extras_advice(features: tuple[str, ...], database: "Database") -> None:
    """Say which Bast extras pyproject.toml lacks for the features, as the `uv add` line that adds them. The
    line keeps the requirement's own version or reference; when it has none and there is no
    `[tool.uv.sources]` entry (PyPI would give the old 1.x), it pins the running release
    (`_bast_release`), or for a development build gives the git reference. It is quoted for a shell."""
    from bast.docker import bast_extras, bast_specifier, has_bast_source, missing_extras, required_extras

    path = Path("pyproject.toml")
    if not path.is_file():
        click.echo(
            "WARNING: there is no pyproject.toml here: the Dockerfile installs the app from pyproject.toml and "
            "uv.lock (`panther new` writes one).",
            err=True,
        )
        return
    text = path.read_text(encoding="utf-8")
    try:
        asked = bast_extras(text)
    except tomllib.TOMLDecodeError as exc:
        click.echo(f"WARNING: pyproject.toml could not be read ({exc}), so its Bast extras were not checked.", err=True)
        return
    missing = missing_extras(text, required_extras(features, database))
    specifier = bast_specifier(text)
    sourced = specifier is not None or has_bast_source(text)
    if not missing and sourced:
        return
    extras = ",".join(sorted(missing | (asked or set())))
    requirement = f"Bast[{extras}]" if extras else "Bast"
    arguments: list[str] = []
    if specifier is not None:
        requirement += f" {specifier}" if specifier.startswith("@") else specifier
    elif not sourced:
        if release := _bast_release():
            requirement += f"=={release}"
        else:  # uv turns a git reference with --rev/--branch into the [tool.uv.sources] entry `panther new` writes
            commit = _bast_commit()
            requirement += f" @ git+{_BAST_REPOSITORY}"
            arguments = ["--rev", commit] if commit else ["--branch", "main"]
    # Quoted for a shell: the extras and the specifier are the project's own text.
    line = shlex.join(["uv", "add", requirement, *arguments])
    reasons = [
        *(["its Bast lacks extras these features need"] if missing else []),
        *(
            []
            if sourced
            else ["its Bast asks for no version and has no [tool.uv.sources] entry, so PyPI would give the old 1.x"]
        ),
    ]
    click.echo(f"pyproject.toml: {'; '.join(reasons)}. Fix it with:\n  {line}")


def _docker_needs_git() -> bool:
    """Whether the image's build stage needs git (`bast.docker.needs_git`): yes when pyproject.toml is
    missing or unreadable, so the Dockerfile still builds a project whose Bast comes from git."""
    from bast.docker import needs_git

    try:
        pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return True
    lock = Path("uv.lock")
    try:
        lock_text = lock.read_text(encoding="utf-8") if lock.is_file() else None
    except (OSError, UnicodeDecodeError):
        return True
    try:
        return needs_git(pyproject, lock_text)
    except tomllib.TOMLDecodeError:
        return True


@main.command("docker")
@click.option(
    "--database",
    default=None,
    metavar="postgres|mysql",
    help="The database server in compose.yaml, with the database feature (default: postgres).",
)
@click.option("--force", is_flag=True, help="Replace a Dockerfile, .dockerignore or compose.yaml that exists.")
def docker(database: str | None, force: bool) -> None:
    """Write a Dockerfile, .dockerignore and compose.yaml for the features in config/app.py.

    Run it in the project's root. It never changes pyproject.toml: it prints the `uv add` line when the
    features need Bast extras the project does not ask for, and `uv lock` when there is no uv.lock."""
    from bast.config import find_features
    from bast.docker import render, schedule_is_empty, storage_disk_snippet

    try:
        found = find_features()
    except ConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc
    except Exception as exc:
        raise click.ClickException(f"Reading config/app.py failed: {_describe(exc)}") from exc
    if found is None:
        raise click.ClickException(
            "There is no config/app.py here: run `panther docker` in a project's root (`panther new` makes a project)."
        )
    features = found
    chosen = _compose_database(features, database)
    has_storage_config = Path("config/storage.py").is_file()
    has_cache_config = Path("config/cache.py").is_file()
    schedule = Path("config/schedule.py")
    has_schedule = schedule.is_file()
    try:  # read as text: importing it would import the app's actions
        empty_schedule = "jobs" in features and has_schedule and schedule_is_empty(schedule.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        empty_schedule = False  # unreadable here: keep the scheduler, which reports its own error
    files = render(
        features,
        database=chosen,
        has_schedule=has_schedule and not empty_schedule,
        has_storage_config=has_storage_config,
        has_cache_config=has_cache_config,
        project=_project_name(),
        git=_docker_needs_git(),
    )
    _check_writable(files, force=force)
    for name, text in files.items():
        try:
            Path(name).write_text(text, encoding="utf-8")
        except OSError as exc:  # checked above; this is a race or a full disk
            raise click.ClickException(f"Writing {name} failed: {exc.strerror or type(exc).__name__}") from exc
    click.echo(f"Wrote {', '.join(files)}")
    if empty_schedule:
        click.echo(
            "config/schedule.py has no entries, so compose.yaml has no scheduler (it would exit at start). "
            "Add entries, then run `panther docker --force`."
        )
    if "storage" in features and has_storage_config:
        click.echo(
            "config/storage.py exists, so compose.yaml sets no STORAGE_DISK or SPACES_* settings; it gives the app "
            "the s3 service as DEV_S3_* variables. To use it, add these lines at the end of config/storage.py (the "
            "disk exists only inside Compose):\n\n"
            + storage_disk_snippet()
            + "\n\nand make it the default in Compose with a compose.override.yaml (`--force` leaves that file alone):\n\n"
            + "services:\n  app:\n    environment:\n      STORAGE_DISK: compose-s3\n"
            + "(add worker and scheduler the same way when compose.yaml has them)"
        )
    if "cache" in features and has_cache_config:
        click.echo(
            "config/cache.py exists, so compose.yaml sets no CACHE_STORE (CACHE_STORE=redis would name none of its "
            "stores). Unless it has a store named redis, name its default in a compose.override.yaml (`--force` "
            "leaves that file alone):\n\n"
            "services:\n  app:\n    environment:\n      CACHE_STORE: <a store in config/cache.py>\n"
            "(add worker and scheduler the same way when compose.yaml has them). Its redis stores without a url of "
            "their own reach the redis service through REDIS_URL."
        )
    _extras_advice(features, chosen)
    if not Path("uv.lock").is_file():
        click.echo("Next: uv lock   (the image installs exactly what uv.lock pins)")
    click.echo("Then: docker compose up --build")


_CREATE_DIRECTORIES = {"model": "models", "action": "actions", "policy": "policies"}
DEFAULT_QUEUES = ("default", "mail")
"""What `panther worker` serves without `--queue`: mail is a built-in queue, and unsent mail is the worse failure."""
_RESERVED_MAILERS = frozenset({"console", "memory", "smtp", "mailgun", "resend", "ses", "failover"})
_TEMPLATE_IMPORTS = {"Model", "Action", "Context", "Actor", "policy", "Any"}


def _pascal_case(name: str, reserved: frozenset[str] | set[str] = frozenset(_TEMPLATE_IMPORTS)) -> str:
    words = [word for word in re.split(r"[_\-\s]+", name) if word]
    pascal = "".join(word[0].upper() + word[1:] for word in words)
    if not pascal.isidentifier() or not pascal.isascii() or keyword.iskeyword(pascal) or pascal in reserved:
        raise click.UsageError(f"{name!r} cannot be used as a class name.")
    return pascal


# Every built-in policy (bast.policies._BUILTINS once every feature is imported), and below it every one an app may
# replace (`_DEFAULTS`), listed here because the CLI must not import the features; tests/test_scaffold.py fails if
# they ever differ.
_BUILT_IN_POLICIES = frozenset(
    {
        "public",
        "authenticated",
        "invitations.deliver",
        "email.verified",
        "jobs.view",
        "jobs.status",
        "mail.send",
        "events.handle",
        "mcp_tokens.manage",
        "notifications.own",
        "oauth.consent",
        "search.reindex",
    }
)
# Not generated either: the stub lets any signed-in caller through, and would replace Bast's rule with that.
_REPLACEABLE_POLICIES = frozenset(
    {
        "members.invite",
        "members.manage",
        "members.act_on",
        "api_keys.create",
        "api_keys.manage",
        "roles.assign",
        "roles.grant",
    }
)
_CRUD_OPERATIONS = ("list", "get", "create", "update", "delete")


def _already_plural(noun: str) -> bool:
    """`orders` is plural; `address`, `status` and `analysis` are not."""
    return noun.endswith("s") and not noun.endswith(("ss", "us", "is"))


def _policy_name(snake: str) -> str:
    """`approve_order` -> `orders.approve`: the verb is the first word, the noun the rest, made plural as
    `Meta.plural` makes a model's (`list_orders` -> `orders.list`). One word has no noun: `ping` -> `ping`."""
    verb, _, noun = snake.partition("_")
    if not noun:
        return verb
    return f"{noun if _already_plural(noun) else pluralize(noun)}.{verb}"


def _create(kind: str, name: str, *, keep_existing: bool = False) -> None:
    """Write the file for `kind`; an existing file is an error, or left alone with `keep_existing`."""
    class_name = _pascal_case(name)
    snake = snake_case(class_name)
    policy_name = "" if kind == "model" else _policy_name(snake)  # a model has no one policy
    if policy_name in _BUILT_IN_POLICIES:
        raise click.UsageError(f"{name!r} would name its policy {policy_name!r}, a built-in policy; pick another name.")
    if policy_name in _REPLACEABLE_POLICIES:
        raise click.UsageError(
            f"{name!r} would name its policy {policy_name!r}, a policy Bast already has; pick another name. To replace "
            f"Bast's rule with your own, write @policy(\"{policy_name}\") in a file of policies/ yourself: a generated "
            "stub would let any signed-in caller through."
        )
    directory = Path.cwd() / _CREATE_DIRECTORIES[kind]
    target = directory / f"{snake}.py"
    relative = target.relative_to(Path.cwd())
    if target.exists():
        if keep_existing:
            click.echo(f"Kept existing {relative}")
            return
        raise click.ClickException(f"{relative} already exists; nothing was written.")
    if kind == "model" and "database" not in _project_features():
        click.echo(
            "WARNING: the 'database' feature is off, so the app will not start with a model: "
            "add 'database' to features in config/app.py",
            err=True,
        )
    directory.mkdir(exist_ok=True)
    (directory / "__init__.py").touch()
    text = Template(_template("create", f"{kind}.py.tmpl")).substitute(
        class_name=class_name,
        snake_name=snake,
        snake_plural=pluralize(snake),
        policy_name=policy_name,
    )
    target.write_text(text, encoding="utf-8")
    click.echo(f"Created {relative}")
    noun, _, operation = policy_name.rpartition(".")
    if kind == "policy" and noun and operation in _CRUD_OPERATIONS:  # a model's are always dotted
        click.echo(
            f"NOTE: {policy_name!r} is also the policy of the {operation} operation of a model whose plural is "
            f"{noun!r}: if there is one, this stub guards that endpoint too.",
            err=True,
        )


def _project_features() -> tuple[str, ...]:
    try:
        return load_features()
    except ConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc
    except Exception as exc:
        raise click.ClickException(f"Reading config/app.py failed: {_describe(exc)}") from exc


@main.command("create:model")
@click.argument("name")
def create_model(name: str) -> None:
    """Write models/<name>.py with a model class NAME."""
    _create("model", name)


@main.command("create:action")
@click.argument("name")
def create_action(name: str) -> None:
    """Write actions/<name>.py with an action class NAME, and its policy stub unless one exists.

    The policy is named "<plural noun>.<verb>", as a model's are "<Meta.plural>.<operation>": the first
    word of NAME is the verb and the rest the noun, so ApproveOrder is "orders.approve" and ListOrders
    "orders.list" (a last word ending in -s, other than -ss, -us or -is, is taken as already plural;
    a model named like a plural, such as Series, needs Meta.plural set to match). A one-word NAME has no
    noun and names the policy after itself: Ping is "ping". A name that would be a built-in policy's
    (public, authenticated, jobs.view, jobs.status, mail.send, mcp_tokens.manage, oauth.consent) is refused, and so is one of
    those an app may replace (members.invite, members.manage, api_keys.create, api_keys.manage, roles.assign,
    roles.grant): write that policy yourself, as the stub lets any signed-in caller through. A name that is also
    a model operation's policy (orders.list) is pointed out.
    """
    _create("action", name)
    _create("policy", name, keep_existing=True)


@main.command("create:policy")
@click.argument("name")
def create_policy(name: str) -> None:
    """Write policies/<name>.py with the policy for the action or model operation NAME.

    The policy is named "<plural noun>.<verb>", as a model's are "<Meta.plural>.<operation>": the first
    word of NAME is the verb and the rest the noun, so ApproveOrder is "orders.approve" and ListOrders
    "orders.list" (a last word ending in -s, other than -ss, -us or -is, is taken as already plural;
    a model named like a plural, such as Series, needs Meta.plural set to match). A one-word NAME has no
    noun and names the policy after itself: Ping is "ping". A name that would be a built-in policy's
    (public, authenticated, jobs.view, jobs.status, mail.send, mcp_tokens.manage, oauth.consent) is refused, and so is one of
    those an app may replace (members.invite, members.manage, api_keys.create, api_keys.manage, roles.assign,
    roles.grant): write that policy yourself, as the stub lets any signed-in caller through. A name that is also
    a model operation's policy (orders.list) is pointed out.
    """
    _create("policy", name)


@main.command("create:view")
@click.argument("name")
def create_view(name: str) -> None:
    """Write views/<name>.py (a page at /<name>) and templates/<name>.html (the `views` feature).

    The page's path is NAME in lower case with dashes (OrderHistory is /order-history). Change it in the
    file. The `views` package must be in the app's `modules` (`panther new --pages` puts it there)."""
    class_name = _pascal_case(name)
    snake = snake_case(class_name)
    files = (
        ("view.py.tmpl", Path("views") / f"{snake}.py"),
        ("view.html.tmpl", Path("templates") / f"{snake}.html"),
    )
    existing = [str(relative) for _, relative in files if (Path.cwd() / relative).exists()]
    if existing:
        raise click.ClickException(f"{', '.join(existing)} already exists; nothing was written.")
    words = snake.split("_")
    values = {
        "snake_name": snake,
        "path": "/" + "-".join(words),
        "title": " ".join(words).capitalize(),
    }
    for template, relative in files:
        target = Path.cwd() / relative
        target.parent.mkdir(exist_ok=True)
        if relative.parts[0] == "views":
            (target.parent / "__init__.py").touch()
        target.write_text(Template(_template("create", template)).substitute(values), encoding="utf-8")
        click.echo(f"Created {relative}")
    if not (Path.cwd() / "templates" / "base.html").exists():
        click.echo("NOTE: the template extends templates/base.html, which does not exist yet: write one.", err=True)
    if "views" not in _project_features():
        click.echo("WARNING: the 'views' feature is off: add 'views' to features in config/app.py", err=True)
    app_file = Path.cwd() / "app.py"
    if app_file.exists() and '"views"' not in app_file.read_text(encoding="utf-8"):
        click.echo('NOTE: add "views" to modules in app.py so the page is imported at start-up.', err=True)


@main.command("create:mailer")
@click.argument("name")
def create_mailer(name: str) -> None:
    """Write mailers/<name>.py (a mail transport) and tests/test_<name>_mailer.py (its test suite)."""
    class_name = _pascal_case(name)
    snake = snake_case(class_name)
    if snake in _RESERVED_MAILERS:
        raise click.UsageError(f"{snake!r} is a built-in transport name; pick another.")
    files = (
        ("mailer.py.tmpl", Path("mailers") / f"{snake}.py"),
        ("mailer_test.py.tmpl", Path("tests") / f"test_{snake}_mailer.py"),
    )
    existing = [str(relative) for _, relative in files if (Path.cwd() / relative).exists()]
    if existing:
        raise click.ClickException(f"{', '.join(existing)} already exists; nothing was written.")
    for template, relative in files:
        target = Path.cwd() / relative
        target.parent.mkdir(exist_ok=True)
        # Both are packages: `mailers` to be imported, and `tests` so that plain `pytest` (rootdir
        # imports) puts the project, not tests/, on sys.path and the test can import `mailers`.
        # An existing __init__.py is left as it is.
        (target.parent / "__init__.py").touch()
        text = Template(_template("create", template)).substitute(class_name=class_name, snake_name=snake)
        target.write_text(text, encoding="utf-8")
        click.echo(f"Created {relative}")


@main.command("views:check")
@click.pass_context
def views_check(ctx: click.Context) -> None:
    """Compile every template (yours and Bast's) without rendering any; exit 1 listing each that does not compile.

    It finds syntax errors, unknown filters and tests, and escaping turned off, so a broken template fails CI
    instead of a request. It cannot find a variable a page forgets to pass: that fails when the page renders."""
    app = load_app(_app_spec(ctx))
    _require_feature(app, "views")
    from bast.hooks import get_hooks

    runtime = get_hooks().views
    assert runtime is not None  # the feature is on
    problems = runtime.templates.check()
    for problem in problems:
        click.echo(str(problem), err=True)
    if problems:
        raise click.exceptions.Exit(1)
    click.echo("Every template compiles.")


@main.command("sessions:purge")
@click.pass_context
def sessions_purge(ctx: click.Context) -> None:
    """Delete every ended cookie session (past its absolute or idle timeout) and say how many.

    An ended session signs nobody in and is deleted when its browser comes back; this removes those of browsers
    that never do. Run it on a schedule (daily is plenty). With SESSION_STORE=redis sessions expire on their own."""
    spec = _app_spec(ctx)
    app = load_app(spec)
    _require_feature(app, "views")
    _require_feature(app, "auth")
    if app.settings.session_store == "redis":
        click.echo("SESSION_STORE is redis: each session expires on its own, so there is nothing to purge.")
        return
    try:
        count = asyncio.run(_closing(app, _purge_sessions(app)))
    except _database_errors() as exc:
        raise click.ClickException(_mask(f"Could not purge the sessions: {type(exc).__name__}", spec)) from None
    click.echo(f"Deleted {count} ended session{'' if count == 1 else 's'}.")


async def _purge_sessions(app: Bast) -> int:
    from bast.views.sessions import purge

    return await purge(app.settings)


_NOTIFICATION_NAMES = {"Notification", "InAppContent", "MailContent", "User", "TYPE_CHECKING"}
_NOTIFICATIONS_MODULE = re.compile(r"""modules\s*=\s*\[[^\]]*["']notifications["']""")
_COMMENT = re.compile(r"#.*")


@main.command("create:notification")
@click.argument("name")
def create_notification(name: str) -> None:
    """Write notifications/<name>.py with a notification class NAME (mail and in-app channels)."""
    class_name = _pascal_case(name, _NOTIFICATION_NAMES)
    snake = snake_case(class_name)
    directory = Path.cwd() / "notifications"
    target = directory / f"{snake}.py"
    relative = target.relative_to(Path.cwd())
    if target.exists():
        raise click.ClickException(f"{relative} already exists; nothing was written.")
    features = _project_features()
    for feature, why in (
        ("notifications", "the app will not serve notifications"),
        ("mail", "this notification, which sends mail, stops the app starting once 'notifications' is on"),
    ):
        if feature not in features:
            click.echo(f"WARNING: the '{feature}' feature is off, so {why}: add '{feature}' to features in config/app.py", err=True)
    app_file = Path.cwd() / "app.py"
    if app_file.is_file() and not _NOTIFICATIONS_MODULE.search(_COMMENT.sub("", app_file.read_text(encoding="utf-8"))):
        click.echo(
            'WARNING: app.py does not list "notifications" in modules, so the app will not import this file at '
            'start-up: change the Bast(...) line to include it, for example modules=["models", "policies", '
            '"actions", "notifications"]',
            err=True,
        )
    directory.mkdir(exist_ok=True)
    (directory / "__init__.py").touch()
    text = Template(_template("create", "notification.py.tmpl")).substitute(class_name=class_name, snake_name=snake)
    target.write_text(text, encoding="utf-8")
    click.echo(f"Created {relative}")


@main.command("users:grant")
@click.argument("email")
@click.argument("role")
@click.option(
    "--organization",
    "organization",
    default=None,
    metavar="SLUG",
    help="The organization (needed with the 'organizations' feature).",
)
@click.pass_context
def users_grant(ctx: click.Context, email: str, role: str, organization: str | None) -> None:
    """Give the user EMAIL the role ROLE (app-wide, or in the organization SLUG)."""
    spec = _app_spec(ctx)
    app = load_app(spec)
    _require_feature(app, "auth")
    with_organizations = "organizations" in app.features
    if with_organizations and organization is None:
        raise click.UsageError("This app has organizations: pass --organization SLUG.")
    if organization is not None and not with_organizations:
        raise click.UsageError("--organization needs the 'organizations' feature: add it to features in config/app.py")
    from bast.auth.actions import Role  # the same role-name rule the API applies

    try:
        role = TypeAdapter(Role).validate_python(role)
    except ValidationError as exc:
        raise click.ClickException(f"Invalid role: {exc.errors()[0]['msg'].removeprefix('Value error, ')}") from None
    email = email.strip().lower()
    try:
        message = asyncio.run(_closing(app, _grant(app, email, role, organization)))
    except GrantError as exc:
        raise click.ClickException(str(exc)) from None
    except InvalidInput as exc:  # a refused membership: a second owner with ORGANIZATION_OWNERS=one
        raise click.ClickException(f"Could not grant the role: {exc}") from None
    except _database_errors() as exc:
        raise click.ClickException(_mask(f"Could not grant the role: {type(exc).__name__}", spec)) from None
    click.echo(message)


class GrantError(Exception):
    """A grant that cannot be made (unknown user or organization); the message is shown as is."""


async def _grant(app: Bast, email: str, role: str, organization: str | None) -> str:
    import bast
    from bast.auth.models import User, UserRole

    try:
        async with bast.context(actor=bast.system("cli"), org=None, label="cli.users.grant"):
            user = await User.where(email=email).first()
            if user is None:
                raise GrantError(f"No user with the email {email}")
            if organization is None:
                if await UserRole.where(user_id=user.id, role=role).first() is None:
                    await UserRole(user_id=user.id, role=role).save()
                return f"Granted {role} to {email}"
            from bast.organizations.models import Organization

            org = await Organization.where(slug=organization).first()
            if org is None:
                raise GrantError(f"No organization with the slug {organization}")
            from bast.organizations.actions import add_member

            # A removed member's soft-deleted row is restored (with `role`, active, joined now), as a fresh add.
            membership, added = await add_member(user.id, org.id, role)
            if not added:
                membership.role = role
                await membership.save()
            return f"Granted {role} to {email} in {organization}"
    finally:
        await app.database.engine.dispose()


def _queue_app(ctx: click.Context, *, what: str) -> tuple[str, Bast]:
    """The app spec and the loaded app, for a command that needs the `jobs` feature on Redis (the
    memory queue lives in one process: a command here could not see its jobs)."""
    spec = _app_spec(ctx)
    app = load_app(spec)
    _require_feature(app, "jobs")
    if app.settings.queue_driver == "memory":
        raise click.UsageError(what)
    return spec, app


_MEMORY_WORKER = "the memory driver keeps jobs in one process and runs nothing by itself; use QUEUE_DRIVER=redis for a worker"
_MEMORY_COMMAND = "the memory driver keeps jobs in one process, so this command cannot see them; use QUEUE_DRIVER=redis"


def _queue_failure(exc: Exception, spec: str, what: str) -> click.ClickException:
    """A failure while talking to the queue, as one line that never carries the Redis URL."""
    sqlalchemy_exc = sys.modules.get("sqlalchemy.exc")
    if sqlalchemy_exc is not None and isinstance(exc, sqlalchemy_exc.SQLAlchemyError):
        return click.ClickException(f"{what}: {type(exc).__name__} (details withheld: they may contain the database URL)")
    if isinstance(exc, OSError):  # a socket error: from the database's driver or from Redis
        return click.ClickException(
            f"{what}: {type(exc).__name__} (details withheld: they may contain the database or Redis URL)"
        )
    if isinstance(exc, _withheld_errors()):
        return click.ClickException(f"{what}: {type(exc).__name__} (details withheld: they may contain the Redis URL)")
    return click.ClickException(_mask(f"{what}: {type(exc).__name__}: {exc}", spec))


async def _check_database_server(app: Bast) -> None:
    """The database server's settings check (`Database.check_server`): a refusal (ConfigurationError) is the
    command's one-line error. A server that cannot be reached is not refused here."""
    if "database" not in app.features:
        return
    try:
        await app.database.check_server()
    except ConfigurationError as exc:
        raise click.ClickException(exc.message) from None


async def _closing(app: Bast, work: Awaitable[Any], *, lasting: bool = False) -> Any:
    """Await `work`, then run the app's shutdown callbacks (the queue's connection among them). `lasting`: the command
    runs until it is stopped, as a server does (the worker, the scheduler)."""
    from bast.hooks import get_hooks

    try:
        if get_hooks().error_reports is not None:
            from bast.error_reports.handler import serving

            try:
                serving(lasting=lasting)  # as the server does: the app may have set its logging up since it was built
            except ConfigurationError as exc:
                raise click.ClickException(exc.message) from None
        await _check_database_server(app)  # SQL Server without RCSI (or TLS refused): stop before serving
        return await work
    finally:
        if inspect.iscoroutine(work) and inspect.getcoroutinestate(work) == inspect.CORO_CREATED:
            work.close()  # an early exit: it never started (and never warns that it was not awaited)
        await finish_left_behind()  # an audit entry a stopped job left, before what it needs is closed
        for callback in reversed(get_hooks().shutdown):
            try:
                await callback()
            except Exception:  # closing never hides the result
                pass
        if "database" in app.features:
            await app.database.engine.dispose()


def _run_queue_command(app: Bast, spec: str, work: Awaitable[Any], what: str, *, lasting: bool = False) -> Any:
    try:
        return asyncio.run(_closing(app, work, lasting=lasting))
    except click.ClickException:
        raise
    except Exception as exc:
        failure = _queue_failure(exc, spec, what)
    # raised outside the `except`, so the exception has no __context__ (the Redis URL)
    raise failure


async def _check_queue() -> None:
    """Fail early, with a short message, when Redis cannot be reached."""
    from bast.jobs.drivers.redis import RedisDriver
    from bast.jobs.runtime import runtime

    driver = runtime().driver
    if isinstance(driver, RedisDriver):
        await driver.ping()


_heartbeat_option = click.option(
    "--heartbeat",
    type=click.Path(dir_okay=False, path_type=Path),
    envvar="BAST_HEARTBEAT_FILE",
    default=None,
    help="A file to touch every few seconds while running, for `panther health --heartbeat` (or set BAST_HEARTBEAT_FILE).",
)


def _check_heartbeat_path(heartbeat: Path | None) -> None:
    """Refuse a heartbeat path that cannot be written, before anything else (Redis included) is touched."""
    from bast.health import writable_directory

    if heartbeat is not None and (problem := writable_directory(heartbeat)):
        raise click.UsageError(problem)


@contextlib.asynccontextmanager
async def _heartbeat(path: Path | None) -> AsyncGenerator[None]:
    """Touch `path` on a timer beside the body (the first touch is made before the body starts). The timer
    runs until the body returns, not until the stop signal: a worker draining its jobs is still alive."""
    if path is None:
        yield
        return
    from bast.health import beat

    task = asyncio.ensure_future(beat(path, asyncio.Event()))  # an event that is never set
    await asyncio.sleep(0)  # let the first touch happen
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@main.command()
@click.option("--queue", "queues", multiple=True, metavar="NAME", help="A queue to serve (repeatable; default: default and mail).")
@click.option("--concurrency", default=4, show_default=True, type=click.IntRange(1, 256), help="Jobs to run at once.")
@_heartbeat_option
@click.pass_context
def worker(ctx: click.Context, queues: tuple[str, ...], concurrency: int, heartbeat: Path | None) -> None:
    """Run queued jobs until SIGTERM or SIGINT (running jobs finish first)."""
    _check_heartbeat_path(heartbeat)
    spec, app = _queue_app(ctx, what=_MEMORY_WORKER)
    names = tuple(dict.fromkeys(name.strip() for name in queues)) or DEFAULT_QUEUES
    if not all(names):
        raise click.UsageError("--queue needs a name.")
    _run_queue_command(app, spec, _serve(names, concurrency, heartbeat), "The worker stopped", lasting=True)


def _stop_on_signals(stop: asyncio.Event, message: str) -> None:
    """First SIGTERM or SIGINT sets `stop` (and says `message`); a second quits at once."""
    loop = asyncio.get_running_loop()

    def on_signal() -> None:
        if stop.is_set():  # a second signal: do not wait
            os._exit(130)
        stop.set()
        click.echo(message, err=True)

    for number in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(number, on_signal)
        except NotImplementedError:  # no signal handlers on this platform
            pass


async def _check_redis() -> None:
    try:
        await _check_queue()
        return
    except Exception as exc:
        kind = type(exc).__name__
    # raised outside the `except`, so the exception has no __context__ (the Redis URL)
    raise click.ClickException(f"Could not reach Redis: {kind} (details withheld: they may contain the Redis URL)")


async def _reached_redis(stop: asyncio.Event) -> bool:
    """Check that Redis can be reached, unless `stop` is set first (a signal while the connect
    hangs): False then, and the check is abandoned, so the command stops cleanly at once."""
    check = asyncio.ensure_future(_check_redis())
    stopped = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({check, stopped}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (check, stopped):
            if not task.done():
                task.cancel()
        await asyncio.gather(check, stopped, return_exceptions=True)
    if stop.is_set():  # signalled while connecting
        return False
    check.result()  # raises the check's ClickException
    return True


async def _serve(queues: tuple[str, ...], concurrency: int, heartbeat: Path | None) -> None:
    from bast.jobs.runtime import runtime
    from bast.jobs.worker import work

    stop = asyncio.Event()
    _stop_on_signals(stop, "Stopping: waiting for the running jobs to finish (signal again to quit now)")
    if not await _reached_redis(stop):
        return
    click.echo(f"Worker serving {', '.join(queues)} (concurrency {concurrency})", err=True)
    async with _heartbeat(heartbeat):
        await work(runtime(), queues, concurrency=concurrency, stop=stop, report=click.echo)


_MEMORY_SCHEDULER = "the memory driver keeps jobs in one process; use QUEUE_DRIVER=redis for the scheduler"


@main.command()
@_heartbeat_option
@click.pass_context
def scheduler(ctx: click.Context, heartbeat: Path | None) -> None:
    """Queue the recurring jobs of config/schedule.py until SIGTERM or SIGINT."""
    from bast.jobs.runtime import runtime

    _check_heartbeat_path(heartbeat)
    spec, app = _queue_app(ctx, what=_MEMORY_SCHEDULER)
    if not runtime().schedule:
        if app.config_package is None:
            raise click.ClickException(
                "config/schedule.py was not read: the app gives its features in code without a "
                "config_package (pass config_package to Bast to read a schedule)"
            )
        raise click.ClickException("config/schedule.py has no entries: nothing to schedule")
    _run_queue_command(app, spec, _run_scheduler(heartbeat), "The scheduler stopped", lasting=True)


async def _run_scheduler(heartbeat: Path | None) -> None:
    stop = asyncio.Event()
    _stop_on_signals(stop, "Stopping the scheduler (signal again to quit now)")
    if not await _reached_redis(stop):
        return
    async with _heartbeat(heartbeat):
        await _schedule(stop)


async def _schedule(stop: asyncio.Event) -> None:
    """Print the entries, then queue their fires until `stop` is set."""
    from bast.jobs.cron import next_fire
    from bast.jobs.runtime import runtime
    from bast.jobs.scheduler import missing_organizations, serve

    jobs = runtime()
    for entry, organization in await missing_organizations(jobs.schedule):
        raise click.ClickException(
            f"config/schedule.py: schedule entry {entry.name!r}: organization {organization} does not exist"
        )
    now = datetime.fromtimestamp(jobs.clock(), UTC)
    for entry in jobs.schedule:
        following = next_fire(entry.parsed, entry.zone, now)
        when = following.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if following else "-"
        click.echo(f"{entry.name} {entry.cron} {entry.timezone} {when}")
    count = len(jobs.schedule)
    click.echo(f"Scheduler serving {count} {'entry' if count == 1 else 'entries'}", err=True)
    await serve(stop=stop, report=click.echo)


def _clean_field(text: str | None) -> str:
    from bast.jobs.envelope import clean

    return "-" if not text else clean(text)


@main.command("jobs:failed")
@click.option("--limit", default=100, show_default=True, type=click.IntRange(min=1), help="Most jobs to list.")
@click.pass_context
def jobs_failed(ctx: click.Context, limit: int) -> None:
    """List the parked jobs: id, name, state, error, attempts and when they finished."""
    spec, app = _queue_app(ctx, what=_MEMORY_COMMAND)
    parked = _run_queue_command(app, spec, _list_parked(limit), "Could not list the parked jobs")
    if not parked:
        click.echo("No parked jobs")
        return
    click.echo("ID NAME STATE ERROR ATTEMPTS FINISHED")
    for status in parked:
        finished = _finished_time(status.finished_at)
        click.echo(
            f"{_clean_field(status.id)} {_clean_field(status.name)} {status.state} {_clean_field(status.error)} "
            f"{status.attempts} {finished}"
        )


def _finished_time(value: object) -> str:
    """A finish time as UTC ISO; "-" when there is none or it cannot be read (a tampered status)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    try:
        return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return "-"


async def _list_parked(limit: int) -> list[Any]:
    from bast.jobs.runtime import runtime

    return await runtime().driver.parked(limit)


class _JobIdCommand(click.Command):
    """A command whose one argument is a job id, read as an id even when it starts with "-".

    A random job id is URL-safe base64, so about 1 in 64 start with "-" (and an id derived by the
    scheduler or chosen by the caller can too); click would read `-MjXtloV...` as options. Every
    other argument is an id here, so this puts "--" in front of them. Left as they are: args that
    already start with "--" (`-- JOB_ID`, or a lone `--`, which is a missing JOB_ID) and args that
    ask for `--help` anywhere (no job id is ever exactly "--help").

    The command's own flags (`--yes`) are still read as flags anywhere before a "--": an arg that is
    exactly one of them is moved in front. Only flags: an option that takes a value is not supported."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        help_names = set(self.get_help_option_names(ctx))
        if any(arg in help_names for arg in args):
            return super().parse_args(ctx, args)
        flags = {
            name for param in self.params if isinstance(param, click.Option) and param.is_flag for name in param.opts
        }
        end = args.index("--") if "--" in args else len(args)
        before, after = args[:end], args[end + 1 :]
        options = [arg for arg in before if arg in flags]
        rest = [arg for arg in before if arg not in flags]
        return super().parse_args(ctx, [*options, "--", *rest, *after])


@main.command("jobs:retry", cls=_JobIdCommand)
@click.argument("job_id")
@click.pass_context
def jobs_retry(ctx: click.Context, job_id: str) -> None:
    """Queue the parked job JOB_ID again, its attempts reset.

    Only a job whose envelope a configured key verifies, re-signed with APP_KEY if another key
    signed it; a refused one (EnvelopeRejected) is for `jobs:reseal`, which shows it for review first."""
    spec, app = _queue_app(ctx, what=_MEMORY_COMMAND)
    _run_queue_command(app, spec, _requeue(job_id), "Could not queue the job again")
    click.echo(f"Queued {_clean_field(job_id)} again with its attempts reset")


async def _requeue(job_id: str) -> None:
    """Queue the parked job again, re-signed with the current key first if a staged or previous key
    signed it. Each refusal (ClickException) says which case it is, and changes nothing:

    - no job with that id is parked; or one is, but its entry is not a job envelope (nothing to queue);
    - the job was refused for its envelope (EnvelopeRejected), or no configured key verifies it now:
      re-signing it unseen could vouch for a forgery, so it is left parked for `jobs:reseal`;
    - it changed between reading and re-signing it, or someone queued it again first."""
    from bast.jobs.envelope import REJECTED, sign, signed_with_current, verify
    from bast.jobs.runtime import runtime

    driver = runtime().driver
    shown = _clean_field(job_id)
    found = await driver.parked_envelope(job_id)
    if found is None:
        if await driver.is_parked(job_id):
            raise click.ClickException(
                f"Job {shown} is parked, but its entry is not a job envelope: it cannot be retried (or resealed), "
                "as there is no job to run"
            )
        raise click.ClickException("No parked job with that id")
    envelope, status = found
    if status.error == REJECTED:
        raise click.ClickException(
            f"Job {shown} was refused for its envelope when it ran (EnvelopeRejected): it was not queued again. "
            f"Review it with `panther jobs:reseal {shown}`"
        )
    if not verify(envelope):
        raise click.ClickException(
            f"Job {shown}: no configured key verifies its envelope, so it may be forged: it was not queued again. "
            f"Review it with `panther jobs:reseal {shown}`"
        )
    if not signed_with_current(envelope) and not await driver.replace_envelope(envelope, sign(envelope)):
        raise click.ClickException(
            f"Job {shown} changed while it was being re-signed: it was not queued again. "
            "Check `panther jobs:failed` and try again"
        )
    if not await driver.requeue(job_id):
        raise click.ClickException(
            f"Job {shown} is no longer parked: someone else already queued it again (or removed it) meanwhile"
        )


@main.command("jobs:reseal", cls=_JobIdCommand)
@click.argument("job_id")
@click.option("--yes", is_flag=True, help="Do not ask before re-signing (for scripts). The job is still shown.")
@click.option(
    "--old-key-stdin",
    is_flag=True,
    help="For a mail.send job, or a job with sealed inputs, read the old APP_KEY from the first line of standard "
    "input instead of a hidden prompt (on a terminal it is still asked for hidden).",
)
@click.option(
    "--show-inputs",
    is_flag=True,
    help="Show the job's input values (whole, control characters cleaned) instead of a digest of each. "
    "A sealed input (a job's secret input, or a mail.send job's message) is never shown.",
)
@click.pass_context
def jobs_reseal(ctx: click.Context, job_id: str, yes: bool, old_key_stdin: bool, show_inputs: bool) -> None:
    """Show the parked job JOB_ID, then re-sign it with APP_KEY and queue it again.

    For a job refused for its signature (EnvelopeRejected) after a leaked key was replaced: what it
    claims is shown, marked unverified, and it is re-signed only once you confirm. A mail.send job's
    message, or a job's sealed inputs, may need the old APP_KEY: asked for once, hidden (or read with
    --old-key-stdin), used for this run only and never printed."""
    spec, app = _queue_app(ctx, what=_MEMORY_COMMAND)
    _run_queue_command(
        app,
        spec,
        _reseal_reviewed(job_id, yes=yes, old_key_stdin=old_key_stdin, show_inputs=show_inputs),
        "Could not reseal the job",
    )


def _stdin_is_terminal() -> bool:
    return sys.stdin.isatty()


def _shown_value(value: str) -> str:
    """An input's value for one line, whole: control characters and whitespace but plain spaces as "?".
    Never cut short: the operator re-signs exactly what is shown, so nothing may hide past a cut."""
    from bast.jobs.envelope import clean

    return " ".join(clean(word, whole=True) for word in value.split(" "))


async def _reseal_reviewed(job_id: str, *, yes: bool, old_key_stdin: bool, show_inputs: bool = False) -> None:
    """Show the parked job, then (confirmed, or `--yes`) re-sign exactly what was shown and queue it.

    The job is shown first, then the old key is asked for, once (only if no configured key opens a
    mail job's message or a job's sealed inputs: the mail key and the inputs key are both derived from
    it), then a mail job's recipients and subject. Every refusal leaves the job as it was: not parked,
    a message or sealed inputs the key given does not open, sealed inputs that are not the inputs shown
    (a forgery: the worker would run with them), declined, or the job changed between the
    read and the write (a compare-and-set on the envelope read, so what is re-signed is what was
    reviewed)."""
    from bast.jobs.envelope import REJECTED, verify
    from bast.jobs.reseal import (
        MAIL_JOB,
        SEALED,
        InputsNotOpened,
        MessageNotOpened,
        check_inputs_open,
        mail_review,
        reseal_one,
        review_of,
    )
    from bast.jobs.runtime import runtime

    shown = _clean_field(job_id)
    driver = runtime().driver
    found = await driver.parked_envelope(job_id)
    if found is None:
        raise click.ClickException(
            f"Job {shown} is not parked (or not a job): only a parked job can be resealed. See `panther jobs:failed`"
        )
    envelope, status = found
    review = review_of(envelope, status)
    click.echo(f"Job: {_clean_field(review.job_id)}")
    click.echo(f"Name (unverified): {_clean_field(review.name)}")
    click.echo(f"Queue (unverified): {_clean_field(review.queue)}")
    click.echo(f"Enqueued at (unverified): {_finished_time(review.enqueued_at)}")
    click.echo(f"Attempts (unverified): {review.attempts}")
    click.echo(f"Parked as (unverified): {_clean_field(status.state)} {_clean_field(status.error)}")
    click.echo(f"Actor (unverified): {_clean_field(review.claimed_actor)}")
    organization = "-" if review.claimed_organization is None else str(review.claimed_organization)
    click.echo(f"Organization (unverified): {organization}")
    if show_inputs:
        inputs = ", ".join(
            f"{_clean_field(name)}={value if value == SEALED else _shown_value(value)}"
            for name, value in review.input_values
        )
        click.echo(f"Inputs (unverified): {inputs or '-'}")
    else:
        inputs = ", ".join(f"{_clean_field(name)}={digest}" for name, digest in review.input_digests)
        click.echo(f"Inputs (unverified, sha256 digests): {inputs or '-'}")
    is_mail = envelope.name == MAIL_JOB
    mail_keys: tuple[bytes, ...] = ()
    input_keys: tuple[bytes, ...] = ()
    mail = None
    failed: str | None = None
    try:
        needs_old_key = False
        if is_mail:
            try:
                mail_review(envelope)
            except MessageNotOpened:
                needs_old_key = True
        try:
            check_inputs_open(envelope)
        except InputsNotOpened:
            needs_old_key = True
        if needs_old_key:  # asked for once: both keys come from the one old APP_KEY
            mail_keys, input_keys = _old_keys(old_key_stdin, mail=is_mail, inputs=envelope.sealed is not None)
        mail = mail_review(envelope, mail_keys=mail_keys) if is_mail else None
        check_inputs_open(envelope, input_keys=input_keys)
    except ValueError as exc:
        failed = str(exc)
    if failed is not None:  # raised outside the `except`, so the exception has no __context__
        raise click.ClickException(f"{failed}: nothing was changed")
    if mail is not None:
        recipients = ", ".join(
            _clean_field(address) if kind == "to" else f"{_clean_field(address)} ({kind})"
            for kind, address in mail.recipients
        )
        click.echo(f"Recipients (unverified): {recipients}")
        click.echo(f"Subject (unverified): {_clean_words(mail.subject)}")
    if not verify(envelope):
        click.echo(
            "No configured key verifies this job: what it claims may be forged (anyone who held the old key "
            "could have written it). Queue it again only if you expected exactly this job"
        )
    elif status.error == REJECTED:
        click.echo("A configured key verifies this job now, though it was refused for its envelope when it ran")
    else:
        click.echo(f"A configured key verifies this job: `panther jobs:retry {shown}` would also queue it again")
    if not yes and not _confirmed("Re-sign with the current key and queue it again?"):
        raise click.ClickException(f"Not queued: job {shown} is still parked, unchanged")
    if not await reseal_one(driver, envelope, mail_keys=mail_keys, input_keys=input_keys):
        raise click.ClickException(
            f"Job {shown} changed, or left the parked jobs, while it was being reviewed: it was not queued again "
            f"by this command. Check `panther jobs:failed`, and run `panther jobs:reseal {shown}` to review it as it is now"
        )
    click.echo(f"Re-signed {shown} with APP_KEY and queued it again")


def _confirmed(question: str) -> bool:
    """`click.confirm`, default no; no answer at all (end of input, Ctrl-C) is no."""
    try:
        return click.confirm(question, default=False)
    except click.Abort:
        return False


def _old_keys(from_stdin: bool, *, mail: bool, inputs: bool) -> tuple[tuple[bytes, ...], tuple[bytes, ...]]:
    """The keys derived from the old APP_KEY the operator gives, read once: the mail key (if `mail`)
    and the sealed-inputs key (if `inputs`), each as a tuple to pass on (empty when not wanted). It is
    read from the first line of standard input (`--old-key-stdin`, when standard input is not a
    terminal), or a hidden prompt on a terminal. Surrounding whitespace is dropped (a pasted key often
    ends in a newline). The key is never echoed or quoted, and only the keys derived from it leave
    here. Without a terminal or `--old-key-stdin` it fails at once rather than wait on input."""
    from bast.jobs.sealed import inputs_key_from
    from bast.mail.sealed import mail_key_from

    what = "This job's sealed message or inputs open"
    if from_stdin and not _stdin_is_terminal():
        line: str | None = None
        try:
            line = sys.stdin.readline()
        except UnicodeDecodeError:
            pass
        if line is None:  # raised outside the `except`, so the exception has no __context__ (the key's bytes)
            raise click.ClickException("The old APP_KEY is not valid text: nothing was changed")
        raw = line
    elif _stdin_is_terminal():  # even with --old-key-stdin: read on a terminal, a key would echo
        click.echo(f"{what} only with the old APP_KEY (used for this run only, never stored)")
        try:
            raw = click.prompt("Old APP_KEY", hide_input=True, show_default=False)
        except click.Abort:
            raise click.ClickException("No old APP_KEY given: nothing was changed") from None
    else:
        raise click.ClickException(
            f"{what} only with the old APP_KEY, read from a terminal (hidden) or, "
            "with --old-key-stdin, from the first line of standard input: nothing was changed"
        )
    try:
        mail_keys = (mail_key_from(raw.strip()),) if mail else ()
        input_keys = (inputs_key_from(raw.strip()),) if inputs else ()
        return mail_keys, input_keys
    except ValueError as exc:  # names the problem; an encoding error also holds the key itself
        problem = "The old APP_KEY is not valid text" if isinstance(exc, UnicodeError) else str(exc)
    # raised outside the `except`, so the exception has no __context__ (the key)
    raise click.ClickException(f"{problem}: nothing was changed")


def _clean_words(text: str | None) -> str:
    """Like `_clean_field`, but plain spaces stay (a subject reads as one); other whitespace and
    control characters still become "?"."""
    if not text:
        return "-"
    from bast.jobs.envelope import clean

    return " ".join(clean(word) for word in text.split(" "))[:200]


@main.command("key:status")
@click.pass_context
def key_status(ctx: click.Context) -> None:
    """Report what in the queue still needs a staged or previous APP_KEY (counts, never keys)."""
    from bast.storage.base import MAX_LINK_LIFETIME

    spec, app = _queue_app(ctx, what=_MEMORY_COMMAND)
    report = _run_queue_command(app, spec, _key_report(), "Could not read the queue")
    click.echo(f"Staged key: {'yes' if report.staged else 'no'}")
    click.echo(f"Previous keys: {report.previous}")
    click.echo(f"Jobs signed with APP_KEY: {report.current}")
    click.echo(f"Jobs that need a previous key (ready, delayed or parked): {report.old_key_only}")
    click.echo(f"Jobs that need a previous key (in flight): {report.in_flight_old}")
    click.echo(f"Jobs no configured key verifies: {report.unverifiable}")
    click.echo(f"{_UNOPENABLE}: {report.unopenable}")
    if report.old_key_only or report.in_flight_old:
        click.echo(
            "Not yet: run `panther key:reseal` (a job in flight moves to APP_KEY when it is retried or "
            "finishes), then `panther key:status` again"
        )
    elif report.previous == 0:
        click.echo("No previous keys are configured: there is nothing to remove")
    else:
        click.echo("Safe to remove APP_KEY_PREVIOUS from the queue's side")
    if report.unverifiable:
        click.echo(
            "A delayed job signed with a key no longer configured is refused only when it comes due: only then is "
            "it parked (EnvelopeRejected), listed by `panther jobs:failed` and resealable with `panther jobs:reseal`. "
            "Check again after the longest delay you queue"
        )
    if report.previous:
        tokens = (
            f"access tokens signed with an old key have expired ({app.settings.access_token_ttl} seconds, "
            "ACCESS_TOKEN_TTL) and "
            if "auth" in app.features
            else ""
        )
        click.echo(
            f"Also wait until {tokens}no storage link an old key signed is still needed (they last up to "
            f"{MAX_LINK_LIFETIME.days} days) before removing it"
        )


_UNOPENABLE = "Jobs whose sealed inputs or mail no configured key opens"
"""The one label `key:status` and `key:reseal` give a job a configured key verifies whose sealed inputs,
or mail message, no configured key opens."""


async def _key_report() -> Any:
    from bast.jobs.reseal import key_report
    from bast.jobs.runtime import runtime

    return await key_report(runtime().driver)


@main.command("key:reseal")
@click.pass_context
def key_reseal(ctx: click.Context) -> None:
    """Re-sign with APP_KEY every waiting or parked job a previous key signed (re-encrypting queued mail
    and sealed job inputs)."""
    spec, app = _queue_app(ctx, what=_MEMORY_COMMAND)
    result = _run_queue_command(app, spec, _reseal_all(), "Could not reseal the queue")
    click.echo(f"Resealed: {result.resealed}")
    click.echo(f"Skipped (taken or changed meanwhile): {result.skipped}")
    click.echo(f"{_UNOPENABLE}: {result.unopenable}")
    click.echo(f"Left for review (no configured key verifies them): {result.unverifiable}")


async def _reseal_all() -> Any:
    from bast.jobs.reseal import reseal_all
    from bast.jobs.runtime import runtime

    return await reseal_all(runtime().driver)


def _playground_url(host: str, port: int) -> str:
    """Where a browser on this machine reaches GraphiQL when the server listens on `host`:`port`.

    Every interface (`0.0.0.0`, `::` in any spelling, no host) is reached as localhost. An IPv6 address is
    bracketed, whether or not it was given in brackets, with its zone's `%` written `%25` (RFC 6874)."""
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        address = ipaddress.ip_address(bare)
    except ValueError:  # a host name
        name = host or "localhost"
    else:
        if address.is_unspecified:
            name = "localhost"
        elif address.version == 6:
            name = "[" + str(address).replace("%", "%25") + "]"
        else:
            name = str(address)
    return f"http://{name}:{port}{GRAPHQL_PATH}"


@main.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True, type=int, envvar="PORT", help="The port (or set PORT).")
@click.option("--reload", "reload", is_flag=True, help="Restart when source files change.")
@click.pass_context
def run(ctx: click.Context, host: str, port: int, reload: bool) -> None:
    """Serve the app with Granian."""
    spec = _app_spec(ctx)
    target = _import_target(spec)
    app = load_app(spec)
    if "database" in app.features:
        # The server-settings check before serving: a refusal is one error line, not a lifespan traceback.
        async def check() -> None:
            try:
                await _check_database_server(app)
            finally:
                await app.database.engine.dispose()

        asyncio.run(check())
    if app.settings.graphql_ide_enabled and "graphql" in app.doors:  # no playground with the GraphQL door off
        click.echo(f"GraphiQL playground: {_playground_url(host, port)}")
    Granian(
        spec,
        address=host,
        port=port,
        interface=Interfaces.ASGI,
        factory=_is_factory(target),
        reload=reload,
        working_dir=Path.cwd(),
    ).serve()


@main.command()
@click.option("--url", default=None, help="The app's health URL (default: http://127.0.0.1:$PORT/health, PORT 8000).")
@click.option("--timeout", default=3.0, show_default=True, type=click.FloatRange(min=0, min_open=True), help="Seconds to wait for the app.")
@click.option(
    "--heartbeat",
    type=click.Path(path_type=Path),  # not a regular file: reported as missing
    default=None,
    help="Check a worker or scheduler heartbeat file instead of the web app.",
)
@click.option("--max-age", default=60.0, show_default=True, type=click.FloatRange(min=0), help="Seconds a heartbeat may be old.")
def health(url: str | None, timeout: float, heartbeat: Path | None, max_age: float) -> None:
    """Exit 0 when the app (or a heartbeat file) is healthy, 1 when not: a container HEALTHCHECK.

    `python -m bast.health` takes the same options and starts faster (the generated Dockerfile and
    compose.yaml use it)."""
    from bast.health import check_app, check_heartbeat

    problem = check_heartbeat(heartbeat, max_age) if heartbeat is not None else check_app(url, timeout)
    if problem is not None:
        click.echo(problem, err=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
