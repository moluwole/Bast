"""`load_config_module`: the one place the app's `config/<name>.py` files are imported."""

import sys
from pathlib import Path

import pytest

import bast.config
from bast.config import (
    find_features,
    find_middleware,
    load_cache_config,
    load_config_module,
    load_features,
    load_mail_config,
    load_rate_limits_config,
    load_schedule,
    load_storage_config,
)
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


def _on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])


def test_dotted_package_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outer = tmp_path / "qa_outer"
    (outer / "config").mkdir(parents=True)
    (outer / "__init__.py").write_text("")
    (outer / "config" / "__init__.py").write_text("")
    (outer / "config" / "ai.py").write_text("x = 7\n")
    _on_path(tmp_path, monkeypatch)
    module = load_config_module("ai", "qa_outer.config")
    assert module is not None
    assert module.x == 7


def test_dotted_package_missing_parent_is_none() -> None:
    assert load_config_module("ai", "qa_no_parent.config") is None


def test_dotted_package_without_file_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "qa_outer2" / "config").mkdir(parents=True)
    (tmp_path / "qa_outer2" / "__init__.py").write_text("")
    (tmp_path / "qa_outer2" / "config" / "__init__.py").write_text("")
    _on_path(tmp_path, monkeypatch)
    assert load_config_module("ai", "qa_outer2.config") is None


def test_blocked_package_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "qa_blocked_pkg", None)
    assert load_config_module("ai", "qa_blocked_pkg") is None


def test_cwd_is_not_left_on_sys_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "qa_cwd2").mkdir()
    (tmp_path / "qa_cwd2" / "__init__.py").write_text("")
    (tmp_path / "qa_cwd2" / "ai.py").write_text("x = 1\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p not in ("", str(tmp_path))])
    before = list(sys.path)
    assert load_config_module("ai", "qa_cwd2") is not None
    assert sys.path == before


def test_every_loader_returns_its_absent_value_without_a_package() -> None:
    pkg = "qa_absent_pkg"
    assert load_features(pkg) == ()
    assert find_features(pkg) is None
    assert find_middleware(pkg) == (None, None)
    assert load_schedule(pkg) == ()
    assert load_mail_config(pkg) is None
    assert load_storage_config(pkg) is None
    assert load_rate_limits_config(pkg) is None
    assert load_cache_config(pkg) is None


def test_every_loader_returns_its_absent_value_with_an_empty_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "qa_empty_pkg").mkdir()
    (tmp_path / "qa_empty_pkg" / "__init__.py").write_text("")
    _on_path(tmp_path, monkeypatch)
    pkg = "qa_empty_pkg"
    assert load_features(pkg) == ()
    assert find_features(pkg) is None
    assert find_middleware(pkg) == (None, None)
    assert load_schedule(pkg) == ()
    assert load_mail_config(pkg) is None
    assert load_storage_config(pkg) is None
    assert load_rate_limits_config(pkg) is None
    assert load_cache_config(pkg) is None
