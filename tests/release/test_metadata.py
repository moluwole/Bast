"""The package metadata PyPI shows, and the one place the version lives.

Bast 2 is published as `Bast` on PyPI, where the name already holds the 1.x series. Every 2.0.0
release before the final one must be a PEP 440 pre-release, so that `pip install Bast` without `--pre`
keeps resolving 1.x until 2.0.0 exists. See docs/project/release-process.md.
"""

import importlib.metadata
import importlib.util
import json
import re
import tomllib
from pathlib import Path
from types import ModuleType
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


def _ci_plan() -> ModuleType:
    """scripts/ci_plan.py, loaded by path: `scripts` is not a package."""
    spec = importlib.util.spec_from_file_location("ci_plan", ROOT / "scripts" / "ci_plan.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_python_classifiers_match_requires_python_and_ci() -> None:
    """The classifiers name the Pythons CI tests: scripts/ci_plan.py's `PYTHONS`. ci.yml's matrix
    fallbacks repeat its `SERVER_PYTHONS`, the oldest and the newest of them."""
    project = _project()
    assert project["requires-python"] == ">=3.12"
    minors = sorted(c.rsplit(" ", 1)[1] for c in project["classifiers"] if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c))
    plan = _ci_plan()
    assert minors == sorted(plan.PYTHONS)
    assert plan.SERVER_PYTHONS == (plan.PYTHONS[0], plan.PYTHONS[-1])
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    fallbacks = re.findall(r"fromJSON\(needs\.plan\.outputs\.\w+ \|\| '(\[[^']*\])'\)", workflow)
    assert fallbacks, "ci.yml has no matrix fallback lists"
    assert all(json.loads(fallback) == list(plan.SERVER_PYTHONS) for fallback in fallbacks), fallbacks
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


def _changelog_sections() -> dict[str, str]:
    """Each `## [NAME]` section of CHANGELOG.md, keyed by NAME (`Unreleased`, `2.0.0a1`, ...), without its heading."""
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unbracketed = re.findall(r"^## (?!\[).*$", changelog, re.MULTILINE)
    assert unbracketed == [], f"a version heading is written `## [NAME]`: {unbracketed}"
    parts = re.split(r"^## \[([^\]]+)\].*$", changelog, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_each_changelog_section_has_each_kind_of_change_once() -> None:
    """A section lists its changes under one `### Added`, one `### Changed`, ...: never a second set stacked below."""
    for name, body in _changelog_sections().items():
        kinds = re.findall(r"^### (.+)$", body, re.MULTILINE)
        assert len(kinds) == len(set(kinds)), f"[{name}] repeats a heading: {kinds}"


def test_every_changelog_section_has_a_link() -> None:
    """Keep a Changelog's headings are links: each `## [NAME]` has a `[NAME]: https://...` line at the bottom."""
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    links = dict(re.findall(r"^\[([^\]]+)\]: (https://\S+)$", changelog, re.MULTILINE))
    assert set(_changelog_sections()) <= set(links)
    assert links["Unreleased"].endswith(f"/compare/v{bast.__version__}...HEAD")


def test_the_2_0_0a1_entry_records_search_and_ai() -> None:
    """Search and the `ai` feature landed before 2.0.0a1 was tagged, so its entry, not a later one, introduces them."""
    entry = _changelog_sections()["2.0.0a1"]
    added = entry.split("### Added", 1)[1].split("\n### ", 1)[0]
    assert "**Search**" in added
    assert "The `ai` feature" in added
    assert "`bast.jobs.Resumable`" in added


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
