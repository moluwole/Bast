"""The `bast` command line: `makemigrations`, `migrate` and `run`.

Users never touch Alembic or Granian directly. The app comes from `--app module:attr` or the
`BAST_APP` environment variable; `attr` is a `Bast` instance or a zero-argument factory returning
one. The current directory is importable, as with uvicorn.

- `bast makemigrations -m "message"`: creates `./migrations/` on first use, then writes a revision
  for the difference between the registered models and the database (nothing, and "No changes
  detected", when there is none).
- `bast migrate [--to REV]`: applies migrations (default `head`; `base` undoes them all).
- `bast run [--host H] [--port P] [--reload]`: serves the app with Granian.

Alembic's configuration is built in memory; no `alembic.ini` is written.
"""

import importlib
import sys
from importlib import resources
from pathlib import Path

import click
from alembic import command
from alembic.config import Config
from alembic.util.exc import CommandError
from granian import Granian
from granian.constants import Interfaces
from pydantic import ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from bast.app import Bast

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
        raise click.UsageError(f"Cannot import app module {module_name!r}: {exc}") from exc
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
        raise click.UsageError("No app given: pass --app module:attr or set BAST_APP.")
    return spec


class DatabaseUnreachable(click.ClickException):
    """The database connection could not be established (raised by the migration environment)."""

    def __init__(self, exc: Exception) -> None:
        super().__init__(
            f"Could not reach the database: {type(exc).__name__} (details withheld: they may contain the database URL)"
        )


def _describe(exc: Exception) -> str:
    """An error as one line, never carrying values: database and settings errors can hold the URL or a secret."""
    if isinstance(exc, ValidationError):
        fields = sorted({".".join(str(part) for part in err["loc"]) for err in exc.errors()})
        return f"invalid settings for {', '.join(fields)} (values withheld)"
    if isinstance(exc, SQLAlchemyError | OSError):
        return f"{type(exc).__name__} (details withheld: they may contain the database URL)"
    return f"{type(exc).__name__}: {exc}"


def _mask(text: str, spec: str) -> str:
    """Hide the configured database URL and its password in `text` (defence in depth)."""
    url = load_app(spec).settings.database_url
    secrets = [url] if url else []
    try:
        password = make_url(url).password if url else None
    except Exception:
        password = None
    if password:
        secrets.append(password)
    for secret in secrets:
        text = text.replace(secret, "***")
    return text


def _failed(exc: SQLAlchemyError, spec: str, what: str) -> click.ClickException:
    """A SQL error raised while a migration step ran: the DBAPI message says what to fix."""
    detail = str(getattr(exc, "orig", None) or type(exc).__name__)
    return click.ClickException(_mask(f"{what}: {type(exc).__name__}: {detail}", spec))


def _alembic_config(spec: str, *, skip_empty: bool = False, allow_drop_tables: bool = False) -> Config:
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


def _command_error(exc: CommandError) -> click.ClickException:
    message = str(exc)
    if "not up to date" in message:
        message += " Run `bast migrate` first."
    return click.ClickException(message)


@click.group()
@click.option("--app", "app_spec", envvar="BAST_APP", help="The app as module:attr (or set BAST_APP).")
@click.pass_context
def main(ctx: click.Context, app_spec: str | None) -> None:
    """Bast: migrations and the development server."""
    _apps.clear()
    ctx.obj = app_spec


@main.command()
@click.option("-m", "--message", default=None, help="A short description of the change.")
@click.option(
    "--allow-drop-tables",
    is_flag=True,
    help="Also write drop_table for database tables no model declares (left alone by default).",
)
@click.pass_context
def makemigrations(ctx: click.Context, message: str | None, allow_drop_tables: bool) -> None:
    """Write a migration for the changes in your models."""
    spec = _app_spec(ctx)
    load_app(spec)
    directory = Path.cwd() / MIGRATIONS_DIR
    _scaffold(directory)
    config = _alembic_config(spec, skip_empty=True, allow_drop_tables=allow_drop_tables)
    try:
        revisions = command.revision(config, message=message, autogenerate=True)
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
        click.echo("Review it before running `bast migrate`.", err=True)


@main.command()
@click.option("--to", "target", default="head", show_default=True, help="Revision to migrate to ('base' undoes all).")
@click.pass_context
def migrate(ctx: click.Context, target: str) -> None:
    """Apply migrations to the database."""
    spec = _app_spec(ctx)
    load_app(spec)
    if not (Path.cwd() / MIGRATIONS_DIR / "env.py").is_file():
        raise click.ClickException("No migrations directory here; run `bast makemigrations` first.")
    try:
        if target == "base":
            command.downgrade(_alembic_config(spec), "base")
        else:
            command.upgrade(_alembic_config(spec), target)
    except CommandError as exc:
        raise click.ClickException(str(exc)) from exc
    except SQLAlchemyError as exc:
        raise _failed(exc, spec, "Migration failed") from exc
    click.echo(f"Migrated to {target}")


@main.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True, type=int)
@click.option("--reload", "reload", is_flag=True, help="Restart when source files change.")
@click.pass_context
def run(ctx: click.Context, host: str, port: int, reload: bool) -> None:
    """Serve the app with Granian."""
    spec = _app_spec(ctx)
    target = _import_target(spec)
    Granian(
        spec,
        address=host,
        port=port,
        interface=Interfaces.ASGI,
        factory=_is_factory(target),
        reload=reload,
        working_dir=Path.cwd(),
    ).serve()


if __name__ == "__main__":
    main()
