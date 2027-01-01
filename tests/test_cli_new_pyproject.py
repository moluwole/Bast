"""`panther new` writes a `pyproject.toml` so the project can be built with uv (and into a Docker image)."""

import json
import os
import re
import shlex
import shutil
import subprocess
import tomllib
from importlib.metadata import PathDistribution
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from packaging.requirements import Requirement

import bast
from bast.cli import main

runner = CliRunner()
COMMIT = "a" * 40
EDITABLE = json.dumps({"url": "file:///src/Bast", "dir_info": {"editable": True}})


def _direct_url(monkeypatch: pytest.MonkeyPatch, content: str | None) -> None:
    """Pretend the installed Bast has this `direct_url.json` (None: the file is absent)."""
    real = PathDistribution.read_text

    def read_text(self: PathDistribution, filename: str) -> str | None:
        if filename == "direct_url.json":
            return content
        return real(self, filename)

    monkeypatch.setattr(PathDistribution, "read_text", read_text)


def _version(monkeypatch: pytest.MonkeyPatch, version: str, *, module: str | None = None) -> None:
    """Pretend the installed Bast's metadata says `version`, and the running `bast` module `module` (the same
    by default)."""
    monkeypatch.setattr(PathDistribution, "version", property(lambda self: version))
    monkeypatch.setattr(bast, "__version__", version if module is None else module)


def _installed_here(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend the installed distribution's `bast` package is the running module's directory."""
    real = PathDistribution.locate_file

    def locate_file(self: PathDistribution, path: Any) -> Any:
        return Path(bast.__file__).parent if str(path) == "bast" else real(self, path)

    monkeypatch.setattr(PathDistribution, "locate_file", locate_file)


def _release(monkeypatch: pytest.MonkeyPatch, version: str = "2.0.0a1") -> None:
    """Pretend Bast `version` was installed from a package index: no `direct_url.json`, and the running
    `bast` is the installed one."""
    _direct_url(monkeypatch, None)
    _version(monkeypatch, version)
    _installed_here(monkeypatch)


def _new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "shop", *options: str
) -> tuple[str, dict[str, Any]]:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["new", name, *options])
    assert result.exit_code == 0, result.output
    text = (tmp_path / name / "pyproject.toml").read_text(encoding="utf-8")
    return text, tomllib.loads(text)


def test_new_writes_a_pyproject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _direct_url(monkeypatch, EDITABLE)
    _, data = _new(tmp_path, monkeypatch)
    assert data["project"]["requires-python"] == ">=3.12"
    (dependency,) = data["project"]["dependencies"]
    requirement = Requirement(dependency)
    assert requirement.name == "Bast"
    assert requirement.extras == {"sqlite"}
    assert data["tool"]["uv"]["sources"]["bast"]["git"] == "https://github.com/moluwole/Bast"
    assert data["tool"]["uv"]["package"] is False


def test_new_pins_the_installed_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = {"url": "https://github.com/moluwole/Bast", "vcs_info": {"vcs": "git", "commit_id": COMMIT}}
    _direct_url(monkeypatch, json.dumps(url))
    _, data = _new(tmp_path, monkeypatch)
    source = data["tool"]["uv"]["sources"]["bast"]
    assert source["rev"] == COMMIT
    assert "branch" not in source


@pytest.mark.parametrize(
    "content",
    [EDITABLE, "not json", "[]", ""],  # any direct_url.json: not installed from an index
)
def test_new_without_a_vcs_commit_follows_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    _direct_url(monkeypatch, content)
    text, data = _new(tmp_path, monkeypatch)
    assert data["tool"]["uv"]["sources"]["bast"]["branch"] == "main"
    assert "pin a commit" in text


def test_new_pyproject_name_is_normalised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, data = _new(tmp_path, monkeypatch, "my.app_1")
    assert data["project"]["name"] == "my-app-1"
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", data["project"]["name"])


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/moluwole/Bast",
        "https://github.com/moluwole/Bast.git",
        "git+https://github.com/moluwole/Bast",
        "git+https://github.com/moluwole/Bast.git",
        "https://github.com/moluwole/bast/",
    ],
)
def test_new_pins_a_commit_of_the_bast_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    _direct_url(monkeypatch, json.dumps({"url": url, "vcs_info": {"vcs": "git", "commit_id": COMMIT}}))
    _, data = _new(tmp_path, monkeypatch)
    assert data["tool"]["uv"]["sources"]["bast"]["rev"] == COMMIT


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/someone/Bast",  # a fork: its commit may not exist upstream
        "https://gitlab.example.com/mirror/Bast.git",
        "http://github.com/moluwole/Bast",
        "ssh://git@github.com/moluwole/Bast.git",
        "https://github.com/moluwole/Bast-fork",
        "https://user@github.com/moluwole/Bast",
    ],
)
def test_new_follows_main_for_a_commit_of_another_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _direct_url(monkeypatch, json.dumps({"url": url, "vcs_info": {"vcs": "git", "commit_id": COMMIT}}))
    _, data = _new(tmp_path, monkeypatch)
    source = data["tool"]["uv"]["sources"]["bast"]
    assert source == {"git": "https://github.com/moluwole/Bast", "branch": "main"}


def test_new_follows_main_when_bast_is_not_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.metadata

    def missing(name: str) -> None:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "distribution", missing)
    monkeypatch.setattr(importlib.metadata, "version", missing)
    _, data = _new(tmp_path, monkeypatch)
    assert data["tool"]["uv"]["sources"]["bast"]["branch"] == "main"


@pytest.mark.parametrize(
    "vcs_info",
    [
        {"vcs": "hg", "commit_id": COMMIT},
        {"vcs": "git", "commit_id": "abc123"},  # short
        {"vcs": "git", "commit_id": "g" * 40},  # not hex
        {"vcs": "git", "commit_id": "A" * 40},  # not lower-case
        {"vcs": "git"},
    ],
)
def test_new_follows_main_without_a_usable_git_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vcs_info: dict[str, str]
) -> None:
    _direct_url(monkeypatch, json.dumps({"url": "https://github.com/moluwole/Bast", "vcs_info": vcs_info}))
    _, data = _new(tmp_path, monkeypatch)
    assert data["tool"]["uv"]["sources"]["bast"]["branch"] == "main"


def test_new_pyproject_name_drops_a_trailing_underscore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, data = _new(tmp_path, monkeypatch, "app_")
    assert data["project"]["name"] == "app"


@pytest.mark.parametrize("name", ["bast", "Bast", "BAST", "bast_", "Bast-"])
def test_new_refuses_a_project_named_bast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["new", name])
    assert result.exit_code == 2
    assert "depend on itself" in result.output
    assert not (tmp_path / name).exists()


# A release from PyPI, or a development build


@pytest.mark.parametrize("version", ["2.0.0a1", "2.0.0b2", "2.0.0rc1", "2.0.0", "2.1.3", "2.0.0.post1"])
def test_new_from_a_release_pins_bast_on_pypi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    _release(monkeypatch, version)
    text, data = _new(tmp_path, monkeypatch)
    (dependency,) = data["project"]["dependencies"]
    assert dependency == f"Bast[sqlite]=={version}"  # exact: uv and pip skip a pre-release otherwise
    assert "sources" not in data["tool"]["uv"]
    assert "git" not in text
    assert data["tool"]["uv"]["package"] is False


@pytest.mark.parametrize(
    ("option", "extras", "needs"),
    [("--pages", "sqlite,views", "views"), ("--sign-in", "sqlite,auth,views", "views,auth,sqlite")],
)
def test_new_from_a_release_keeps_the_pin_with_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, extras: str, needs: str
) -> None:
    _release(monkeypatch)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["new", "shop", option])
    assert result.exit_code == 0, result.output
    data = tomllib.loads((tmp_path / "shop" / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["dependencies"] == [f"Bast[{extras}]==2.0.0a1"]
    assert "sources" not in data["tool"]["uv"]
    assert f"It needs: pip install 'Bast[{needs}]==2.0.0a1'\n" in result.output


@pytest.mark.parametrize(
    "version",
    [
        "2.0.0a2.dev0",  # a dev segment: built between releases
        "2.0.0a1+g0123abc",  # a local segment: never on PyPI
        "2.1.0.dev3+dirty",
        "2.0.0-alpha1",  # not in normal form: not how a release is published
        "not a version",
    ],
)
def test_new_from_a_development_version_keeps_the_git_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    _release(monkeypatch, version)
    _, data = _new(tmp_path, monkeypatch)
    assert data["project"]["dependencies"] == ["Bast[sqlite]"]
    assert data["tool"]["uv"]["sources"]["bast"] == {"git": "https://github.com/moluwole/Bast", "branch": "main"}


def test_new_from_an_editable_checkout_of_a_release_version_keeps_the_git_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _release(monkeypatch, "2.0.0a1")
    _direct_url(monkeypatch, EDITABLE)
    _, data = _new(tmp_path, monkeypatch)
    assert data["project"]["dependencies"] == ["Bast[sqlite]"]
    assert data["tool"]["uv"]["sources"]["bast"]["branch"] == "main"


def test_new_from_a_git_install_of_a_release_version_pins_its_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit after a release still says the release's version: only an index install is that release."""
    _release(monkeypatch, "2.0.0a1")
    _direct_url(monkeypatch, json.dumps({"url": "https://github.com/moluwole/Bast", "vcs_info": {"vcs": "git", "commit_id": COMMIT}}))
    _, data = _new(tmp_path, monkeypatch)
    assert data["project"]["dependencies"] == ["Bast[sqlite]"]
    assert data["tool"]["uv"]["sources"]["bast"]["rev"] == COMMIT


def test_new_keeps_the_git_source_when_the_running_bast_is_not_the_installed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkout on PYTHONPATH in front of an installed release runs other code than the release's."""
    _release(monkeypatch, "2.0.0a1")
    _version(monkeypatch, "2.0.0a1", module="2.0.0a2")
    _, data = _new(tmp_path, monkeypatch)
    assert data["project"]["dependencies"] == ["Bast[sqlite]"]
    assert data["tool"]["uv"]["sources"]["bast"]["branch"] == "main"


def test_new_keeps_the_git_source_for_a_checkout_in_front_of_the_same_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`main` after a release still says the release's version: the running files must be the installed ones."""
    _direct_url(monkeypatch, None)
    _version(monkeypatch, "2.0.0a1")  # the same version, but the running `bast` is not the distribution's own
    real = PathDistribution.locate_file
    monkeypatch.setattr(
        PathDistribution,
        "locate_file",
        lambda self, path: tmp_path / "site-packages" / "bast" if str(path) == "bast" else real(self, path),
    )
    _, data = _new(tmp_path, monkeypatch)
    assert data["project"]["dependencies"] == ["Bast[sqlite]"]
    assert data["tool"]["uv"]["sources"]["bast"]["branch"] == "main"


@pytest.mark.parametrize(
    ("content", "reference"),
    [
        (EDITABLE, "git+https://github.com/moluwole/Bast@main"),
        (json.dumps({"url": "https://github.com/moluwole/Bast", "vcs_info": {"vcs": "git", "commit_id": COMMIT}}), f"git+https://github.com/moluwole/Bast@{COMMIT}"),
    ],
)
def test_new_from_a_development_build_says_to_install_bast_from_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str, reference: str
) -> None:
    """A bare `pip install 'Bast[views]'` would get the old 1.x from PyPI."""
    _direct_url(monkeypatch, content)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["new", "shop", "--pages"])
    assert result.exit_code == 0, result.output
    (line,) = [line for line in result.output.splitlines() if line.startswith("It needs: ")]
    assert shlex.split(line.removeprefix("It needs: ")) == ["pip", "install", f"Bast[views] @ {reference}"]


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to lock the project")
def test_a_new_project_from_a_release_resolves_bast_2_on_pypi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end: `uv lock` resolves the generated project to Bast 2.0.0a1 on PyPI, not 1.x. Needs the
    network (PyPI), like tests/release; 2.0.0a1 is the first Bast 2 there, so it stays resolvable."""
    _release(monkeypatch, "2.0.0a1")
    _new(tmp_path, monkeypatch)
    project = tmp_path / "shop"
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(("UV_", "VIRTUAL_ENV"))
    }
    locked = subprocess.run(
        ["uv", "lock", "--no-config", "--default-index", "https://pypi.org/simple"],
        cwd=project, capture_output=True, text=True, timeout=300, check=False, env=environment,
    )  # fmt: skip
    assert locked.returncode == 0, locked.stderr
    lock = tomllib.loads((project / "uv.lock").read_text(encoding="utf-8"))
    (bast_package,) = [package for package in lock["package"] if package["name"] == "bast"]
    assert bast_package["version"] == "2.0.0a1"
    assert bast_package["source"] == {"registry": "https://pypi.org/simple"}
    assert {package["name"] for package in lock["package"]} >= {"aiosqlite", "sqlalchemy", "starlette"}
