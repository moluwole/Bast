"""The wheel and sdist a release uploads, built here the way the release workflow builds them
(the backend pinned by hash, the wheel built from the sdist).

Skipped when `uv` is not on PATH (CI always has it). The build downloads the pinned hatchling from PyPI,
so these tests need the network.
"""

import shutil
import subprocess
import tarfile
import zipfile
from email.parser import Parser
from pathlib import Path

import pytest

import bast

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "bast"

pytestmark = pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to build the distributions")


@pytest.fixture(scope="module")
def dist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("dist")
    constraints = ROOT / ".github" / "build-constraints.txt"
    command = ["uv", "build", "--no-config", "--build-constraints", str(constraints), "--require-hashes", "--out-dir", str(out), str(ROOT)]
    subprocess.run(command, check=True, capture_output=True)
    return out


def _one(dist: Path, pattern: str) -> Path:
    found = sorted(dist.glob(pattern))
    assert len(found) == 1, found
    return found[0]


def _package_files() -> set[str]:
    """Every file of the package in the checkout, as a path inside the wheel (no caches)."""
    return {
        "bast/" + p.relative_to(PACKAGE).as_posix()
        for p in PACKAGE.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix not in {".pyc", ".pyo"}
    }


def test_the_distributions_are_named_for_the_version(dist: Path) -> None:
    _one(dist, f"bast-{bast.__version__}-py3-none-any.whl")
    _one(dist, f"bast-{bast.__version__}.tar.gz")


def test_the_wheel_holds_the_package_and_its_data(dist: Path) -> None:
    """Templates, migrations' templates, the views' HTML and py.typed ship, not only the .py files."""
    with zipfile.ZipFile(_one(dist, "*.whl")) as wheel:
        names = set(wheel.namelist())
    package = {n for n in names if not n.startswith(f"bast-{bast.__version__}.dist-info/")}
    assert package == _package_files()
    for data in ("bast/py.typed", "bast/templates/project/app.py.tmpl", "bast/migrations/script.py.mako", "bast/views/templates/bast/base.html", "bast/auth/common-passwords.txt.gz", "bast/auth/COMMON-PASSWORDS-LICENSE"):
        assert data in package


def test_the_wheel_metadata(dist: Path) -> None:
    with zipfile.ZipFile(_one(dist, "*.whl")) as wheel:
        info = f"bast-{bast.__version__}.dist-info"
        metadata = Parser().parsestr(wheel.read(f"{info}/METADATA").decode())
        entry_points = wheel.read(f"{info}/entry_points.txt").decode()
        assert f"{info}/licenses/LICENSE" in wheel.namelist()
    assert metadata["Name"] == "Bast"
    assert metadata["Version"] == bast.__version__
    assert metadata["Requires-Python"] == ">=3.12"
    assert metadata["License-Expression"] == "MIT"
    assert metadata["Description-Content-Type"] == "text/markdown"
    assert "panther = bast.cli:main" in entry_points
    assert "bast = bast.cli:main" in entry_points


def test_the_sdist_holds_the_package_and_nothing_private(dist: Path) -> None:
    """The sdist rebuilds the same wheel, and carries none of the repository's tooling, tests or local files."""
    prefix = f"bast-{bast.__version__}/"
    with tarfile.open(_one(dist, "*.tar.gz")) as sdist:
        names = {n.removeprefix(prefix) for n in sdist.getnames() if n.startswith(prefix)}
    package = {"src/" + n for n in _package_files()}
    assert package <= names
    # Hatchling always adds .gitignore to an sdist, so a rebuild excludes what the repository excludes.
    assert names - package == {"PKG-INFO", "pyproject.toml", "README.md", "LICENSE", "CHANGELOG.md", "UPGRADE.md", ".gitignore"}
    assert not any(n.startswith((".github/", "tests/", "bench/", "docs/", "examples/", "scripts/", ".plan/", ".env")) for n in names)
