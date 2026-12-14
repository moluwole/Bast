"""The `ai` feature: off costs nothing, on needs `config/ai.py`, and what it installs."""

import subprocess
import sys
from pathlib import Path

import pytest

from bast import Bast, Settings
from bast.errors import ConfigurationError
from bast.hooks import get_hooks

CONFIG = """
from bast.settings import env

providers = {"main": {"driver": "fake", "api_key": env("BAST_TEST_SURELY_UNSET_VARIABLE")}}
models = {"default": {"provider": "main", "model": "m-1"}}
"""


def config_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str | None) -> str:
    package = tmp_path / name
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text('features = ["ai"]\n')
    if body is not None:
        (package / "ai.py").write_text(body)
    monkeypatch.syspath_prepend(str(tmp_path))  # pyright: ignore[reportUnknownMemberType]
    return name


def test_off_costs_nothing() -> None:
    script = (
        "import sys\n"
        "from bast import Bast, Settings\n"
        "from bast.hooks import get_hooks\n"
        "from bast.models import registry\n"
        "Bast(features=[], settings=Settings())\n"
        "assert 'bast.ai' not in sys.modules, 'bast.ai was imported'\n"
        "assert get_hooks().ai is None\n"
        "assert not [t for t in registry.metadata.tables if t.startswith('bast_ai_')], 'an ai table was built'\n"
        "assert not {'AiUsage', 'AiLimit'} & set(registry.models), 'an ai model was registered'\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True)


def test_ai_needs_config_file(fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match=r"config/ai\.py"):
        Bast(features=["ai"], settings=Settings())


def test_ai_needs_config_file_in_a_config_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    package = config_package(tmp_path, monkeypatch, "noai_config", None)
    with pytest.raises(ConfigurationError, match=r"noai_config/ai\.py"):
        Bast(features=["ai"], settings=Settings(), config_package=package)


def test_on_installs_the_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> None:
    package = config_package(tmp_path, monkeypatch, "ai_config", CONFIG)
    Bast(features=["ai"], settings=Settings(ai_model="default"), config_package=package)
    from bast.ai import runtime

    ai = get_hooks().ai
    assert ai is not None
    assert runtime() is ai
    assert ai.config.model(None).model == "m-1"
    assert set(ai.drivers) == {"main"}


def test_runtime_when_off_is_refused(fresh_process: None) -> None:
    Bast(features=[], settings=Settings())
    from bast.ai import runtime

    with pytest.raises(ConfigurationError, match="the ai feature is off: add it to features in config/app.py"):
        runtime()


def test_a_bad_config_stops_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> None:
    package = config_package(tmp_path, monkeypatch, "bad_ai_config", "providers = {}\nmodels = 3\n")
    with pytest.raises(ConfigurationError, match="models"):
        Bast(features=["ai"], settings=Settings(), config_package=package)


async def test_shutdown_waits_for_usage_writes_before_closing_drivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    import asyncio

    from bast.ai import calling

    package = config_package(tmp_path, monkeypatch, "shutdown_ai_config", CONFIG)
    Bast(features=["ai"], settings=Settings(ai_model="default"), config_package=package)
    ai = get_hooks().ai
    assert ai is not None
    order: list[str] = []

    async def closed() -> None:
        order.append("driver closed")

    monkeypatch.setattr(ai.drivers["main"], "close", closed)

    async def slow_write() -> None:
        await asyncio.sleep(0.05)
        order.append("usage written")

    write = asyncio.ensure_future(slow_write())
    calling._writing.add(write)  # pyright: ignore[reportPrivateUsage]
    write.add_done_callback(calling._writing.discard)  # pyright: ignore[reportPrivateUsage]
    for hook in get_hooks().shutdown:
        await hook()
    assert order == ["usage written", "driver closed"]
