"""`load_config_module`: the one place the app's `config/<name>.py` files are imported."""

import sys
from pathlib import Path

import pytest

import bast.config
from bast.config import load_config_module
from tests.architecture._imports import dynamic_imports


def _package(tmp_path: Path, name: str, **files: str) -> None:
    package = tmp_path / name
    package.mkdir()
    (package / "__init__.py").write_text("")
    for module, source in files.items():
        (package / f"{module}.py").write_text(source)


def test_returns_the_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _package(tmp_path, "cfgpkg_found", ai="x = 1\n")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    module = load_config_module("ai", "cfgpkg_found")
    assert module is not None
    assert module.x == 1


def test_absent_file_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _package(tmp_path, "cfgpkg_nofile")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    assert load_config_module("ai", "cfgpkg_nofile") is None


def test_absent_package_is_none() -> None:
    assert load_config_module("ai", "no_such_pkg_xyz") is None


def test_blocked_module_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _package(tmp_path, "cfgpkg_blocked", ai="x = 1\n")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.setitem(sys.modules, "cfgpkg_blocked.ai", None)
    assert load_config_module("ai", "cfgpkg_blocked") is None


def test_file_created_after_first_lookup_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _package(tmp_path, "cfgpkg_late")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    assert load_config_module("ai", "cfgpkg_late") is None
    (tmp_path / "cfgpkg_late" / "ai.py").write_text("x = 2\n")
    module = load_config_module("ai", "cfgpkg_late")
    assert module is not None
    assert module.x == 2


def test_working_directory_is_importable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _package(tmp_path, "cfgpkg_cwd", ai="x = 3\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p not in ("", str(tmp_path))])
    module = load_config_module("ai", "cfgpkg_cwd")
    assert module is not None
    assert module.x == 3


def test_config_py_makes_one_computed_import() -> None:
    calls = dynamic_imports(Path(bast.config.__file__).read_text())
    assert len([c for c in calls if c.literal is None]) == 1
