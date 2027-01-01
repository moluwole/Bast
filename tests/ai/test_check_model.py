"""`check_model` is a required member of the driver protocol: startup refuses a driver without one, a model its
`check_model` refuses, and an answer that is not capabilities."""

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

import pytest

from bast import Bast, Settings
from bast.ai.driver import Capabilities, Driver, DriverStream, Embeddings, ModelReply, ModelRequest, Usage
from bast.ai.drivers.fake import FakeDriver
from bast.errors import ConfigurationError

CONFIG = """
providers = {"main": {"driver": "plugin"}}
models = {"default": {"provider": "main", "model": "m-1"}}
"""


class _Base:
    """A package driver's other members, so each case differs only in `check_model`."""

    capabilities = Capabilities(True, True, True, True)

    def __init__(self, name: str) -> None:
        self.name = name

    async def generate(self, request: ModelRequest) -> ModelReply:
        return ModelReply(text="", tool_calls=[], stop="end", usage=Usage())

    def stream(self, request: ModelRequest) -> DriverStream:
        raise NotImplementedError

    async def embed(
        self, model: str, texts: list[str], timeout: float, *, purpose: Literal["query", "document"] | None = None
    ) -> Embeddings:
        return Embeddings(vectors=[], usage=Usage())

    async def close(self) -> None:
        return None


class NoCheckModel(_Base):
    """A driver written against the old protocol, where `check_model` could be left out."""


class InheritsTheStub(_Base, Driver):  # pyright: ignore[reportUnsafeMultipleInheritance]
    """Subclasses the protocol and inherits its `...` body, which would check nothing and answer None."""

    def __init__(self, name: str) -> None:
        _Base.__init__(self, name)


class RefusesTheModel(_Base):
    def check_model(self, model: str, kind: str, options: Mapping[str, Any]) -> Capabilities | None:
        raise ConfigurationError(f"unknown model {model!r}")


class AnswersNonsense(_Base):
    def check_model(self, model: str, kind: str, options: Mapping[str, Any]) -> Capabilities | None:
        return "yes"  # pyright: ignore[reportReturnType]


class AttributeNotCallable(_Base):
    check_model = None


class ForwardsToAnInnerDriver:
    """A wrapper that forwards every member, `check_model` included, to the driver it wraps."""

    def __init__(self, name: str) -> None:
        self._inner = FakeDriver(name, known_models={"m-1"})

    def __getattr__(self, member: str) -> Any:
        return getattr(self._inner, member)


class SetsItOnTheInstance(_Base, Driver):  # pyright: ignore[reportUnsafeMultipleInheritance]
    def __init__(self, name: str) -> None:
        _Base.__init__(self, name)
        self.check_model = lambda model, kind, options: None  # pyright: ignore[reportAttributeAccessIssue,reportUnknownLambdaType]


class AsyncCheckModel(_Base):
    async def check_model(self, model: str, kind: str, options: Mapping[str, Any]) -> Capabilities | None:
        return None


class FailsInsideCheckModel(_Base):
    def check_model(self, model: str, kind: str, options: Mapping[str, Any]) -> Capabilities | None:
        raise ValueError("provider said: secret-ish detail")


def _boot_with(
    driver_class: Callable[[str], object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str = CONFIG
) -> Bast:
    import bast.ai.config

    original = bast.ai.config.driver_for

    def factory(provider: str, options: Mapping[str, Any]) -> object:
        return driver_class(provider)

    def driver_for(name: str) -> Any:
        return factory if name == "plugin" else original(name)

    monkeypatch.setattr(bast.ai.config, "driver_for", driver_for)
    name = f"check_model_config_{abs(hash(str(tmp_path)))}"  # one per test: a config module is imported once
    package = tmp_path / name
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text('features = ["ai"]\n')
    (package / "ai.py").write_text(body)
    monkeypatch.syspath_prepend(str(tmp_path))  # pyright: ignore[reportUnknownMemberType]
    return Bast(features=["ai"], settings=Settings(), config_package=name)


@pytest.mark.parametrize("driver_class", [NoCheckModel, InheritsTheStub, AttributeNotCallable])
def test_a_driver_without_check_model_stops_startup(
    driver_class: Callable[[str], object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    with pytest.raises(ConfigurationError, match=r"provider 'main': its driver 'plugin' has no check_model"):
        _boot_with(driver_class, tmp_path, monkeypatch)


def test_a_provider_no_model_uses_is_still_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    body = """
providers = {"main": {"driver": "fake"}, "spare": {"driver": "plugin"}}
models = {"default": {"provider": "main", "model": "m-1"}}
"""
    with pytest.raises(ConfigurationError, match=r"provider 'spare': its driver 'plugin' has no check_model"):
        _boot_with(NoCheckModel, tmp_path, monkeypatch, body)


def test_a_model_its_driver_refuses_stops_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    with pytest.raises(ConfigurationError, match=r"model 'default': unknown model 'm-1'"):
        _boot_with(RefusesTheModel, tmp_path, monkeypatch)


def test_check_model_must_answer_capabilities_or_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    with pytest.raises(ConfigurationError, match=r"model 'default': provider 'main'.*check_model.*Capabilities or None"):
        _boot_with(AnswersNonsense, tmp_path, monkeypatch)


def test_the_fake_refuses_a_model_id_it_does_not_know_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    body = """
providers = {"main": {"driver": "fake", "known_models": ["m-1", "e-1"]}}
models = {"default": {"provider": "main", "model": "m-9"}}
"""
    with pytest.raises(ConfigurationError, match=r"model 'default': unknown model 'm-9' \(known: e-1, m-1\)"):
        _boot_with(FakeDriver, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("driver_class", [ForwardsToAnInnerDriver, SetsItOnTheInstance])
def test_a_check_model_found_on_the_instance_counts(
    driver_class: Callable[[str], object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    _boot_with(driver_class, tmp_path, monkeypatch)


def test_an_async_check_model_is_refused_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, recwarn: pytest.WarningsRecorder
) -> None:
    with pytest.raises(ConfigurationError, match=r"model 'default': provider 'main'.*check_model is synchronous"):
        _boot_with(AsyncCheckModel, tmp_path, monkeypatch)
    import gc

    gc.collect()
    assert not [w for w in recwarn if "never awaited" in str(w.message)]


def test_another_error_from_check_model_stops_startup_naming_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    with pytest.raises(ConfigurationError, match=r"model 'default': provider 'main'.*check_model failed \(ValueError\)") as raised:
        _boot_with(FailsInsideCheckModel, tmp_path, monkeypatch)
    assert "secret-ish" not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__  # nor in the traceback's chain


def test_the_fake_accepts_the_model_ids_it_knows() -> None:
    fake = FakeDriver("main", known_models={"m-1", "e-1"})
    assert fake.check_model("m-1", "chat", {}) is None
    assert fake.check_model("e-1", "embeddings", {}) is None
    with pytest.raises(ConfigurationError, match=r"unknown model 'm-2'"):
        fake.check_model("m-2", "chat", {})
    assert FakeDriver("main").check_model("anything", "chat", {}) is None  # no known_models: accept any id


def test_the_fake_factory_checks_known_models() -> None:
    from bast.ai.drivers.fake import fake_factory

    with pytest.raises(ConfigurationError, match="known_models"):
        fake_factory("main", {"known_models": "m-1"})
    with pytest.raises(ConfigurationError, match="known_models"):
        fake_factory("main", {"known_models": [1]})
    assert fake_factory("main", {"known_models": ["m-1"]}).known_models == frozenset({"m-1"})
