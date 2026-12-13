"""The package metadata PyPI shows, and the one place the version lives.

Bast 2 is published as `Bast` on PyPI, where the name already holds the 1.x series. Every 2.0.0
release before the final one must be a PEP 440 pre-release, so that `pip install Bast` without `--pre`
keeps resolving 1.x until 2.0.0 exists. See docs/project/release-process.md.
"""

import importlib.metadata
import re
import tomllib
from pathlib import Path
from typing import Any

from packaging.version import Version

import bast

ROOT = Path(__file__).resolve().parents[2]


def _pyproject() -> dict[str, Any]:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _project() -> dict[str, Any]:
    return _pyproject()["project"]


def test_the_version_has_one_source() -> None:
    """pyproject.toml reads the version from `bast/__init__.py`; it does not repeat it."""
    project = _project()
    assert "version" not in project
    assert "version" in project["dynamic"]
    assert _pyproject()["tool"]["hatch"]["version"]["path"] == "src/bast/__init__.py"


def test_the_installed_metadata_matches_the_source() -> None:
    assert importlib.metadata.version("Bast") == bast.__version__


def test_the_version_is_canonical_pep440() -> None:
    assert str(Version(bast.__version__)) == bast.__version__


def test_until_2_0_0_every_version_is_a_pre_release() -> None:
    """A final version below 2.0.0 cannot exist, and a 2.0.0 pre-release stays out of a plain `pip install`."""
    version = Version(bast.__version__)
    assert version.major == 2
    if version.release == (2, 0, 0):
        assert version.is_prerelease, f"{version} would replace 1.x for `pip install Bast` before 2.0.0"


def test_the_development_status_matches_the_version() -> None:
    version = Version(bast.__version__)
    if version.is_devrelease or (version.pre is not None and version.pre[0] == "a"):
        expected = "Development Status :: 3 - Alpha"
    elif version.pre is not None:  # b or rc
        expected = "Development Status :: 4 - Beta"
    else:
        expected = "Development Status :: 5 - Production/Stable"
    statuses = [c for c in _project()["classifiers"] if c.startswith("Development Status ::")]
    assert statuses == [expected]


def test_python_classifiers_match_requires_python_and_ci() -> None:
    project = _project()
    assert project["requires-python"] == ">=3.12"
    minors = sorted(c.rsplit(" ", 1)[1] for c in project["classifiers"] if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c))
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    tested = re.search(r'python-version: \[("3\.\d+"(?:, "3\.\d+")*)\]', workflow)
    assert tested is not None
    assert minors == sorted(re.findall(r"3\.\d+", tested.group(1)))
    assert "Programming Language :: Python :: 3 :: Only" in project["classifiers"]


def test_the_license_is_an_spdx_expression() -> None:
    """PEP 639: `license` is an SPDX expression and the file is listed. A license classifier alongside it is refused by PyPI tooling."""
    project = _project()
    assert project["license"] == "MIT"
    assert project["license-files"] == ["LICENSE"]
    assert not [c for c in project["classifiers"] if c.startswith("License ::")]


def test_pypi_page_metadata_is_complete() -> None:
    project = _project()
    assert project["name"] == "Bast"
    assert project["readme"] == "README.md"
    assert project["description"]
    assert project["keywords"]
    assert project["authors"] and all(set(a) == {"name"} for a in project["authors"])
    assert project["maintainers"] and all(set(a) == {"name"} for a in project["maintainers"])
    urls = project["urls"]
    assert set(urls) == {"Homepage", "Documentation", "Source", "Issues", "Changelog"}
    assert all(url.startswith("https://") for url in urls.values())
    assert "CHANGELOG.md" in urls["Changelog"]


def test_the_build_backend_is_pinned() -> None:
    """The release workflow builds with exactly this hatchling: one version, reviewed when it changes."""
    requires = _pyproject()["build-system"]["requires"]
    assert len(requires) == 1 and re.fullmatch(r"hatchling==\d+\.\d+\.\d+", requires[0])


def test_the_release_build_constraints_pin_the_same_backend_by_hash() -> None:
    """.github/build-constraints.txt (the release build's `--build-constraints --require-hashes`) names
    the hatchling pyproject.toml requires, and every requirement in it carries a hash."""
    text = (ROOT / ".github" / "build-constraints.txt").read_text(encoding="utf-8")
    requirements = re.findall(r"^([A-Za-z0-9._-]+==\S+) \\$", text, re.MULTILINE)
    assert _pyproject()["build-system"]["requires"][0] in requirements
    blocks = re.split(r"^(?=[A-Za-z0-9._-]+==)", text, flags=re.MULTILINE)[1:]
    assert len(blocks) == len(requirements)
    assert all("--hash=sha256:" in block for block in blocks)


def test_the_changelog_has_an_entry_for_this_version() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(rf"^## \[{re.escape(bast.__version__)}\] - \d{{4}}-\d{{2}}-\d{{2}}$", changelog, re.MULTILINE)
    assert "keepachangelog.com" in changelog


def test_the_releases_page_names_this_version() -> None:
    page = (ROOT / "docs/project/releases.md").read_text(encoding="utf-8")
    assert f"`{bast.__version__}`" in page


def test_the_installation_page_lists_every_extra() -> None:
    """Each extra pyproject.toml defines has a row in the installation page's table, and no row names one that does not exist."""
    extras = set(_project()["optional-dependencies"])
    page = (ROOT / "docs/get-started/installation.md").read_text(encoding="utf-8")
    rows = set(re.findall(r"^\| `([a-z0-9-]+)` \|", page, re.MULTILINE))
    assert rows == extras


def test_the_readme_has_no_relative_links() -> None:
    """PyPI shows README.md without the repository around it, so a relative link there goes nowhere."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    targets = re.findall(r"\]\(([^)\s]+)\)", readme) + re.findall(r'(?:src|href)="([^"]+)"', readme)
    relative = [t for t in targets if not re.match(r"(https://|mailto:|#)", t)]
    assert relative == []
