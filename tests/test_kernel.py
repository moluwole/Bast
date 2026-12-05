"""The kernel imports nothing a feature module brings in, and works without a session provider."""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import bast
from bast._context import system
from bast.errors import ConfigurationError

KERNEL = [
    "bast",
    "bast._context",
    "bast.hooks",
    "bast.actors",
    "bast.actions",
    "bast.policies",
    "bast.pipeline",
    "bast.doors",
    "bast.rest",
    "bast.graphql",
    "bast.settings",
    "bast.cors",
    "bast.errors",
    "bast.events",
    "bast.app",
    "bast.cli",
    "bast.config",
    "bast.modules",
    "bast.modules.database",
    "bast.modules.auth",
    "bast.modules.organizations",
    "bast.modules.audit",
    "bast.modules.mail",
    "bast.modules.jobs",
]
HEAVY = ["sqlalchemy", "alembic", "jwt", "argon2", "bast.database", "bast.auth", "bast.audit", "bast.organizations", "bast.jobs", "redis"]


@pytest.mark.parametrize("module", KERNEL)
def test_kernel_module_imports_nothing_heavy(module: str) -> None:
    out = subprocess.run(
        [sys.executable, "-c", f"import sys, {module}; print([m for m in {HEAVY!r} if m in sys.modules])"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "[]"


def test_lazy_export_loads_on_use() -> None:
    out = subprocess.run(
        [sys.executable, "-c", "import sys, bast; bast.Model; print('sqlalchemy' in sys.modules)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "True"


# Runs Python as on a base install: the extras' packages cannot be imported (a meta path finder refuses them).
BASE_INSTALL = textwrap.dedent(
    """
    import sys

    class _NoExtras:
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in {"sqlalchemy", "alembic", "jwt", "argon2"}:
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)
            return None

    sys.meta_path.insert(0, _NoExtras())
    """
)


def _base_install(code: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", BASE_INSTALL + textwrap.dedent(code)],
        capture_output=True,
        text=True,
        cwd=cwd,
        env={"PATH": "", "PYTHONPATH": ""},
    )


def _panther(*args: str) -> str:
    return f"from bast.cli import main\nmain({list(args)!r}, prog_name='panther')\n"


def test_panther_help_runs_on_a_base_install(tmp_path: Path) -> None:
    out = _base_install(_panther("--help"), tmp_path)
    assert out.returncode == 0, out.stderr
    assert "migration:run" in out.stdout


def test_panther_new_and_feature_check_run_on_a_base_install(tmp_path: Path) -> None:
    out = _base_install(_panther("new", "demo"), tmp_path)
    assert out.returncode == 0, out.stderr
    assert (tmp_path / "demo" / "config" / "app.py").is_file()

    out = _base_install(_panther("migration:run"), tmp_path / "demo")
    assert out.returncode == 2, out.stderr
    assert "needs the 'database' feature" in out.stderr
    assert "Traceback" not in out.stderr


def test_database_export_without_the_extra_names_it(tmp_path: Path) -> None:
    out = _base_install(
        """
        from bast.errors import ConfigurationError
        try:
            from bast import Model
        except ConfigurationError as exc:
            print(exc)
        """,
        tmp_path,
    )
    assert out.returncode == 0, out.stderr
    assert "pip install 'Bast[database]'" in out.stdout


def test_unknown_attribute_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no_such_name"):
        getattr(bast, "no_such_name")


async def test_context_without_session_refuses_session_access() -> None:
    async with bast.context(actor=system("t"), org=None) as ctx:  # no session provider installed
        with pytest.raises(ConfigurationError, match="database"):
            ctx.session
