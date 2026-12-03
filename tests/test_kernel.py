"""The kernel imports nothing a feature module brings in, and works without a session provider."""

import subprocess
import sys

import pytest

import bast
from bast._context import system
from bast.errors import ConfigurationError

KERNEL = [
    "bast",
    "bast._context",
    "bast.hooks",
    "bast.actions",
    "bast.policies",
    "bast.pipeline",
    "bast.doors",
    "bast.rest",
    "bast.graphql",
    "bast.settings",
    "bast.errors",
    "bast.events",
    "bast.app",
    "bast.config",
    "bast.modules",
    "bast.modules.database",
    "bast.modules.auth",
    "bast.modules.organizations",
    "bast.modules.audit",
    "bast.modules.mail",
]
HEAVY = ["sqlalchemy", "alembic", "jwt", "argon2", "bast.database", "bast.auth", "bast.audit", "bast.organizations"]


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


def test_unknown_attribute_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no_such_name"):
        getattr(bast, "no_such_name")


async def test_context_without_session_refuses_session_access() -> None:
    async with bast.context(actor=system("t"), org=None) as ctx:  # no session provider installed
        with pytest.raises(ConfigurationError, match="database"):
            ctx.session
