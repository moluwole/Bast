"""The failover transport: the transport test suite, order, and how failures combine."""

from typing import Literal

import pytest

from bast.mail.message import Message
from bast.mail.testing import TransportContract
from bast.mail.transport import MailError, PermanentMailError, RetryableMailError, Transport
from bast.mail.transports.failover import FailoverTransport
from bast.mail.transports.memory import MemoryTransport

MESSAGE = Message(to=("a@example.com",), subject="Hi", text="Body")


class TestFailoverTransport(TransportContract):
    """The first mailer is always down, so every inherited test also exercises the fall-through."""

    def make_transport(self) -> Transport:
        down = MemoryTransport(fail_with=RetryableMailError("down"))
        return FailoverTransport([("down", down), ("up", MemoryTransport())])

    def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
        error: MailError = RetryableMailError("x") if kind == "retryable" else PermanentMailError("x")
        return FailoverTransport([("a", MemoryTransport(fail_with=error)), ("b", MemoryTransport(fail_with=error))])

    def _up(self, transport: Transport) -> MemoryTransport:
        assert isinstance(transport, FailoverTransport)
        up = transport.transports[1][1]
        assert isinstance(up, MemoryTransport)
        return up

    def delivered(self, transport: Transport) -> list[Message]:
        return [message for message, _ in self._up(transport).sent]

    def delivered_senders(self, transport: Transport) -> list[str]:
        return [sender for _, sender in self._up(transport).sent]


async def test_failover_uses_next_on_failure() -> None:
    first = MemoryTransport(fail_with=PermanentMailError("refused"))
    second = MemoryTransport()
    third = MemoryTransport()
    transport = FailoverTransport([("first", first), ("second", second), ("third", third)])
    await transport.send(MESSAGE, sender="n@example.com")
    assert first.sent == [] and third.sent == []
    assert second.sent == [(MESSAGE, "n@example.com")]


async def test_failover_stops_at_the_first_success() -> None:
    first, second = MemoryTransport(), MemoryTransport()
    await FailoverTransport([("first", first), ("second", second)]).send(MESSAGE, sender="n@example.com")
    assert len(first.sent) == 1 and second.sent == []


async def test_failover_all_failed_retryable_if_any_retryable() -> None:
    transport = FailoverTransport(
        [
            ("mailgun", MemoryTransport(fail_with=PermanentMailError("refused"))),
            ("smtp", MemoryTransport(fail_with=RetryableMailError("timeout"))),
        ]
    )
    with pytest.raises(RetryableMailError) as info:
        await transport.send(MESSAGE, sender="n@example.com")
    assert not isinstance(info.value, PermanentMailError)


async def test_failover_all_permanent_is_permanent() -> None:
    transport = FailoverTransport(
        [
            ("mailgun", MemoryTransport(fail_with=PermanentMailError("refused"))),
            ("smtp", MemoryTransport(fail_with=PermanentMailError("refused too"))),
        ]
    )
    with pytest.raises(PermanentMailError) as info:
        await transport.send(MESSAGE, sender="n@example.com")
    assert not isinstance(info.value, RetryableMailError)


async def test_failover_error_lists_mailer_names_and_classes_only() -> None:
    transport = FailoverTransport(
        [
            ("mailgun", MemoryTransport(fail_with=PermanentMailError("key=SECRET-TOKEN refused"))),
            ("smtp", MemoryTransport(fail_with=RetryableMailError("password hunter2 timed out"))),
        ]
    )
    with pytest.raises(MailError) as info:
        await transport.send(MESSAGE, sender="n@example.com")
    text = str(info.value)
    assert "mailgun" in text and "PermanentMailError" in text
    assert "smtp" in text and "RetryableMailError" in text
    assert "SECRET-TOKEN" not in text and "hunter2" not in text
    assert info.value.__cause__ is None and info.value.__context__ is None


async def test_failover_does_not_swallow_other_errors() -> None:
    class Boom:
        async def send(self, message: Message, *, sender: str) -> None:
            raise RuntimeError("bug")

        async def close(self) -> None:
            return None

    transport = FailoverTransport([("boom", Boom()), ("up", MemoryTransport())])  # type: ignore[list-item]
    with pytest.raises(RuntimeError):
        await transport.send(MESSAGE, sender="n@example.com")


async def test_failover_close_closes_every_transport() -> None:
    closed: list[str] = []

    class Closing(MemoryTransport):
        def __init__(self, name: str) -> None:
            super().__init__()
            self.name = name

        async def close(self) -> None:
            closed.append(self.name)

    await FailoverTransport([("a", Closing("a")), ("b", Closing("b"))]).close()
    assert closed == ["a", "b"]


def test_failover_needs_at_least_one_transport() -> None:
    with pytest.raises(ValueError):
        FailoverTransport([])
