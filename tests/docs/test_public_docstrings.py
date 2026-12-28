"""Every name Bast exports has a docstring, so the API reference (docs/reference/) says what it is.

The reference covers what `bast` and its feature packages list in `__all__`, and the public methods
of those classes. A class needs its own docstring; a method may inherit one. An action's `handle` is covered by the
action's class docstring, which is also its API description.
"""

import ast
import importlib
import inspect
import textwrap

from bast import Action

PUBLIC_PACKAGES: tuple[str, ...] = (
    "bast",
    "bast.auth",
    "bast.organizations",
    "bast.database",
    "bast.jobs",
    "bast.mail",
    "bast.storage",
    "bast.reports",
    "bast.mcp",
    "bast.testing",
    "bast.views",
    "bast.ai",
    "bast.error_reports",
)


def _source_docstring(cls: type) -> str | None:
    """The docstring written in the class's own source, or None."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(cls)))
    node = tree.body[0]
    assert isinstance(node, ast.ClassDef)
    return ast.get_docstring(node)


def _missing_docstrings() -> list[str]:
    missing: list[str] = []
    for package_name in PUBLIC_PACKAGES:
        package = importlib.import_module(package_name)
        for name in package.__all__:
            obj = getattr(package, name)
            if not (inspect.isclass(obj) or inspect.isfunction(obj)):
                continue
            # A class needs its own docstring, read from its source as the reference reads it: an
            # inherited one would show its base's text (for an error class, Python's "Common base
            # class for all non-exit exceptions"), and a dataclass's `__doc__` is only its signature.
            own_doc = _source_docstring(obj) if inspect.isclass(obj) else inspect.getdoc(obj)
            if not (own_doc and own_doc.strip()):
                missing.append(f"{package_name}.{name}")
            if not inspect.isclass(obj):
                continue
            for member_name, member in vars(obj).items():
                if member_name.startswith("_"):
                    continue
                # An action's `handle` is described by the action's own docstring (its API description).
                if member_name == "handle" and issubclass(obj, Action):
                    continue
                function = member.__func__ if isinstance(member, (classmethod, staticmethod)) else member
                if inspect.isfunction(function) and not inspect.getdoc(getattr(obj, member_name)):
                    missing.append(f"{package_name}.{name}.{member_name}")
    return sorted(set(missing))


def test_every_public_name_has_a_docstring() -> None:
    assert _missing_docstrings() == []
