"""The driver test suite, run against the fake driver, and `fake_ai`."""

from pathlib import Path

import pytest

from bast import Bast, Settings
from bast.ai.driver import Driver, ModelReply, Usage
from bast.ai.drivers.fake import FakeDriver
from bast.hooks import get_hooks
from bast.testing.ai import DriverSuite, fake_ai


class TestFake(DriverSuite):
    @pytest.fixture
    def driver(self) -> Driver:
        return FakeDriver("main", dimensions=8)

    @pytest.fixture
    def chat_model(self) -> str:
        return "m-1"

    @pytest.fixture
    def embeddings_model(self) -> tuple[str, int] | None:
        return ("e-1", 8)


CONFIG = """
from bast.settings import env

providers = {
    "one": {"driver": "fake", "api_key": env("BAST_TEST_SURELY_UNSET_VARIABLE")},
    "two": {"driver": "fake", "api_key": env("BAST_TEST_SURELY_UNSET_VARIABLE")},
}
models = {"default": {"provider": "one", "model": "m-1"}, "other": {"provider": "two", "model": "m-2"}}
"""


async def test_fake_ai_swaps_every_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    package = tmp_path / "suite_ai_config"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text('features = ["ai"]\n')
    (package / "ai.py").write_text(CONFIG)
    monkeypatch.syspath_prepend(str(tmp_path))  # pyright: ignore[reportUnknownMemberType]
    app = Bast(features=["ai"], settings=Settings(ai_model="default"), config_package="suite_ai_config")
    original = get_hooks().ai
    assert original is not None
    before = dict(original.drivers)

    with fake_ai(app) as fake:
        swapped = get_hooks().ai
        assert swapped is not None
        assert set(swapped.drivers) == {"one", "two"}
        assert all(d is fake for d in swapped.drivers.values())
        assert swapped.config is original.config
        fake.script(ModelReply(text="hi", tool_calls=[], stop="end", usage=Usage()))

    assert get_hooks().ai is original
    assert dict(original.drivers) == before


def test_fake_ai_needs_the_ai_feature(fresh_process: None) -> None:
    from bast.errors import ConfigurationError

    app = Bast(features=[], settings=Settings())
    with pytest.raises(ConfigurationError, match="ai"), fake_ai(app):
        pass


async def test_fake_driver_reports_usage_when_a_stream_is_closed_early() -> None:
    from bast.ai.driver import Message, ModelRequest

    fake = FakeDriver("main")
    assert fake.last_usage is None
    fake.script(ModelReply(text="abc", tool_calls=[], stop="end", usage=Usage(input=7, output=2)))
    stream = fake.stream(ModelRequest(model="m", system=None, messages=[Message(role="user", content="hi")]))
    await anext(stream)
    await stream.aclose()  # type: ignore[attr-defined]
    assert fake.last_usage == Usage(input=7)
