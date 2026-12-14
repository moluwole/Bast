"""The `search` feature: what turns it on, what it needs, and the backend and language it installs."""

import subprocess
import sys
from pathlib import Path

import pytest

from bast import Bast, Settings
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.search import runtime
from tests.search.conftest import SECRET


def config_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str | None) -> str:
    package = tmp_path / name
    package.mkdir()
    (package / "__init__.py").write_text("")
    if body is not None:
        (package / "search.py").write_text(body)
    monkeypatch.syspath_prepend(str(tmp_path))
    return name


def build(package: str | None = None, settings: Settings | None = None) -> Bast:
    return Bast(
        features=["database", "search"],
        settings=settings or Settings(database_url="sqlite+aiosqlite://"),
        config_package=package,
    )


def test_search_requires_database(fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match="database"):
        Bast(features=["search"], settings=Settings())


def test_off_costs_nothing() -> None:
    code = (
        "import sys\n"
        "from bast import Bast, Settings\n"
        "from bast.hooks import get_hooks\n"
        "Bast(features=[], settings=Settings())\n"
        "assert 'bast.search' not in sys.modules\n"
        "assert get_hooks().search is None\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_off_has_no_hook_and_the_runtime_refuses(fresh_process: None) -> None:
    Bast(features=[], settings=Settings())
    assert get_hooks().search is None
    with pytest.raises(ConfigurationError, match="the search feature is off"):
        runtime()


def test_runtime_stays_the_function_once_search_is_installed(fresh_process: None) -> None:
    import importlib

    import bast.search

    build()
    importlib.import_module("bast.search._runtime")
    from bast.search import runtime as imported

    for found in (bast.search.runtime, imported):
        assert callable(found)
        assert found is runtime
    assert runtime().backend == "database"


def test_config_without_file_defaults(fresh_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = config_package(tmp_path, monkeypatch, "cfg_nosearch", None)
    build(package)
    installed = runtime()
    assert (installed.backend, installed.language) == ("database", "english")


def test_no_config_package_defaults(fresh_process: None) -> None:
    build()
    installed = runtime()
    assert (installed.backend, installed.language) == ("database", "english")


def test_config_file_sets_backend_and_language(
    fresh_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = config_package(tmp_path, monkeypatch, "cfg_search", 'backend = "memory"\nlanguage = "french"\n')
    build(package, Settings(database_url="sqlite+aiosqlite://", app_key=SECRET))  # an external backend needs it
    installed = runtime()
    assert (installed.backend, installed.language) == ("memory", "french")


def test_backend_from_env_overrides_config(
    fresh_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = config_package(tmp_path, monkeypatch, "cfg_env", 'backend = "memory"\n')
    monkeypatch.setenv("SEARCH_BACKEND", "database")
    build(package, Settings(database_url="sqlite+aiosqlite://"))
    assert runtime().backend == "database"


def test_unknown_language_refused(fresh_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = config_package(tmp_path, monkeypatch, "cfg_klingon", 'language = "klingon"\n')
    with pytest.raises(ConfigurationError, match=r"klingon.*english.*simple"):
        build(package)


def test_unknown_backend_in_config_refused(
    fresh_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = config_package(tmp_path, monkeypatch, "cfg_badbackend", 'backend = "elastic"\n')
    with pytest.raises(ConfigurationError, match=r"elastic.*database, memory"):
        build(package)
