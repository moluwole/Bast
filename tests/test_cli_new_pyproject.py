"""`panther new` writes a `pyproject.toml` so the project can be built with uv (and into a Docker image)."""

import json
import re
import tomllib
from importlib.metadata import PathDistribution
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from packaging.requirements import Requirement

from bast.cli import main

runner = CliRunner()
COMMIT = "a" * 40


def _direct_url(monkeypatch: pytest.MonkeyPatch, content: str | None) -> None:
    """Pretend the installed Bast has this `direct_url.json` (None: the file is absent)."""
    real = PathDistribution.read_text

    def read_text(self: PathDistribution, filename: str) -> str | None:
        if filename == "direct_url.json":
            return content
        return real(self, filename)

    monkeypatch.setattr(PathDistribution, "read_text", read_text)


def _new(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "shop") -> tuple[str, dict[str, Any]]:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(main, ["new", name])
    assert result.exit_code == 0, result.output
    text = (tmp_path / name / "pyproject.toml").read_text(encoding="utf-8")
    return text, tomllib.loads(text)


def test_new_writes_a_pyproject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    [None, json.dumps({"url": "file:///src/Bast", "dir_info": {"editable": True}}), "not json", "[]"],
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
