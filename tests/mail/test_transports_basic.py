"""The transport registry, the console and memory transports, and the transport test suite run
against both of them."""

import importlib.metadata
import logging
from collections.abc import Mapping
from typing import Any, Literal

import pytest

from bast.errors import ConfigurationError
from bast.mail import transport as transport_module
from bast.mail.message import Message
from bast.mail.testing import TransportContract
from bast.mail.transport import (
    PermanentMailError,
    RetryableMailError,
    Transport,
    register_transport,
    transport_factory,
)
from bast.mail.transports.console import OUTBOX_LIMIT, ConsoleTransport
from bast.mail.transports.memory import MemoryTransport

MESSAGE = Message(to=("a@example.com",), subject="Hi", text="Body")


class TestMemoryTransport(TransportContract):
    def make_transport(self) -> Transport:
        return MemoryTransport()

    def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
        error = RetryableMailError("down") if kind == "retryable" else PermanentMailError("refused")
        return MemoryTransport(fail_with=error)

    def delivered(self, transport: Transport) -> list[Message]:
        assert isinstance(transport, MemoryTransport)
        return [message for message, _ in transport.sent]

    def delivered_senders(self, transport: Transport) -> list[str]:
        assert isinstance(transport, MemoryTransport)
        return [sender for _, sender in transport.sent]


class TestConsoleTransport(TransportContract):
    def make_transport(self) -> Transport:
        return ConsoleTransport()

    def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
        pytest.skip("the console transport never fails")

    def delivered(self, transport: Transport) -> list[Message]:
        assert isinstance(transport, ConsoleTransport)
        return list(transport.outbox)

    def delivered_senders(self, transport: Transport) -> list[str]:
        assert isinstance(transport, ConsoleTransport)
        return list(transport.senders)


async def test_memory_transport_records_message_and_resolved_sender() -> None:
    transport = MemoryTransport()
    await transport.send(MESSAGE, sender="noreply@example.com")
    assert transport.sent == [(MESSAGE, "noreply@example.com")]


async def test_memory_transport_fail_with_can_be_switched_on_and_off() -> None:
    transport = MemoryTransport()
    transport.fail_with = PermanentMailError("no")
    with pytest.raises(PermanentMailError):
        await transport.send(MESSAGE, sender="n@example.com")
    assert transport.sent == []
    transport.fail_with = None
    await transport.send(MESSAGE, sender="n@example.com")
    assert len(transport.sent) == 1


async def test_console_transport_logs_recipient_and_subject_never_the_body(caplog: pytest.LogCaptureFixture) -> None:
    transport = ConsoleTransport()
    message = Message(to=("a@example.com",), subject="Reset", text="secret-token-123", html="<b>secret-token-123</b>")
    with caplog.at_level(logging.INFO, logger="bast.mail"):
        await transport.send(message, sender="n@example.com")
        await transport.send(message, sender="n@example.com")
    assert "a@example.com" in caplog.text and "Reset" in caplog.text
    assert "secret-token-123" not in caplog.text
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "not being delivered" in r.getMessage()]
    assert len(warnings) == 1


async def test_console_transport_senders_stay_aligned_with_the_bounded_outbox() -> None:
    transport = ConsoleTransport()
    for i in range(OUTBOX_LIMIT + 3):
        await transport.send(Message(to=("a@example.com",), subject="s", text="b"), sender=f"{i}@example.com")
    assert len(transport.senders) == len(transport.outbox) == OUTBOX_LIMIT
    assert transport.senders[0] == "3@example.com"


async def test_console_transport_outbox_is_bounded() -> None:
    transport = ConsoleTransport()
    for i in range(OUTBOX_LIMIT + 5):
        await transport.send(Message(to=(f"{i}@example.com",), subject="s", text="b"), sender="n@example.com")
    assert OUTBOX_LIMIT == 100
    assert len(transport.outbox) == 100
    assert transport.outbox[0].to == ("5@example.com",)
    assert transport.outbox[-1].to == ("104@example.com",)


def test_built_in_transports_resolve_without_entry_points(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(**_: Any) -> Any:
        raise AssertionError("entry points must be consulted only for names that are not built in")

    monkeypatch.setattr(importlib.metadata, "entry_points", forbidden)
    assert isinstance(transport_factory("console")({}), ConsoleTransport)
    assert isinstance(transport_factory("memory")({}), MemoryTransport)


def test_built_in_names_win_over_entry_points(monkeypatch: pytest.MonkeyPatch) -> None:
    class Hijack:
        name = "console"

        def load(self) -> Any:
            raise AssertionError("an entry point must never shadow a built-in transport")

    monkeypatch.setattr(importlib.metadata, "entry_points", lambda **_: [Hijack()])
    assert isinstance(transport_factory("console")({}), ConsoleTransport)


def test_register_transport_makes_a_name_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport_module, "_registered", {})
    created: list[Mapping[str, Any]] = []

    def factory(config: Mapping[str, Any]) -> Transport:
        created.append(config)
        return MemoryTransport()

    register_transport("mine", factory)
    assert transport_factory("mine") is factory
    transport_factory("mine")({"key": "v"})
    assert created == [{"key": "v"}]


def test_unknown_transport_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda **_: [])
    with pytest.raises(ConfigurationError, match="postmark") as info:
        transport_factory("postmark")
    assert "console" in str(info.value) and "memory" in str(info.value)  # what is available


def test_entry_point_transport_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def factory(config: Mapping[str, Any]) -> Transport:
        return MemoryTransport()

    class FakeEntryPoint:
        def __init__(self, name: str) -> None:
            self.name = name

        def load(self) -> Any:
            return factory

    asked: list[str] = []

    def fake_entry_points(*, group: str) -> list[FakeEntryPoint]:
        asked.append(group)
        return [FakeEntryPoint("other"), FakeEntryPoint("postmark")]

    monkeypatch.setattr(importlib.metadata, "entry_points", fake_entry_points)
    assert transport_factory("postmark") is factory
    assert asked == ["bast.mail.transports"]


def test_contract_hooks_are_required() -> None:
    class Bare(TransportContract):
        pass

    with pytest.raises(NotImplementedError):
        Bare().make_transport()
