"""ArchUnitPython wrappers for the engine rules: which files may import a third-party package.

ArchUnitPython names third-party imports exactly (`sqlalchemy.ext.asyncio`) and counts every import,
including ones inside functions and under `if TYPE_CHECKING:`: right for "who touches the engine at all".
Modules are named relative to the package (`app`, `auth.request`); a name that is a folder (`database`)
means the whole package. A name that matches no file raises, so a typo cannot make a rule pass vacuously.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from archunitpython import project_files
from archunitpython.files.assertion.depend_on_external_modules import ViolatingExternalModuleDependency

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src"


@dataclass(frozen=True)
class EngineImport:
    source: str  # the importing file's path
    target: str  # the imported module, as written


def _module_pattern(root: Path, package: str, module: str) -> str:
    base = root / package / Path(*module.split("."))
    if base.is_dir():
        return re.escape(base.as_posix()) + "/"
    if base.with_suffix(".py").is_file():
        return re.escape(base.with_suffix(".py").as_posix()) + "$"
    raise ValueError(f"no module {package}.{module} under {root}")


def files_outside(*modules: str, root: Path = SRC, package: str = "bast") -> re.Pattern[str]:
    """A path pattern for the package's `.py` files that are not among `modules`."""
    if not (root / package).is_dir():
        raise ValueError(f"no package {package} under {root}")
    package_dir = re.escape((root / package).as_posix())
    allowed = "|".join(_module_pattern(root, package, m) for m in modules)
    guard = f"(?!(?:{allowed}))" if allowed else ""
    return re.compile(rf"^{guard}{package_dir}/.*\.py$")


def engine_imports_outside(
    engine: str, allowed: Iterable[str], *, root: Path = SRC, package: str = "bast"
) -> list[EngineImport]:
    """Every import of `engine` (or a submodule of it) by a file of `package` not in `allowed`."""
    if not any((root / package).rglob("*.py")):
        raise ValueError(f"no .py file in {package} under {root}: the rule would check nothing")
    subject = files_outside(*allowed, root=root, package=package)
    rule = (
        project_files(str(root))
        .in_path(subject)
        .should_not()
        .depend_on_external_modules()
        .matching(re.compile(rf"^{re.escape(engine)}(\.|$)"))
    )
    found: list[EngineImport] = []
    for violation in rule.check():
        assert isinstance(violation, ViolatingExternalModuleDependency), violation  # e.g. no file matched
        found.append(EngineImport(violation.dependency.source_label, violation.dependency.target_label))
    return sorted(set(found), key=lambda v: (v.source, v.target))
