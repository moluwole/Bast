"""The transport test suite: subclass `TransportContract` (implementing its five hooks) to prove a
transport behaves like the built-ins.

Needs only pytest and pytest-asyncio; the tests are `async def` methods, marked for asyncio so
they run in strict mode too::

    class TestPostmark(TransportContract):
        def make_transport(self) -> Transport:
            return PostmarkTransport(client=FakePostmark())

        def make_failing_transport(self, kind):
            return PostmarkTransport(client=FakePostmark(fail=kind))

        def delivered(self, transport):
            return transport.client.messages_seen

        def delivered_senders(self, transport):
            return transport.client.senders_seen
"""

import asyncio
import copy
from typing import Literal

import pytest

from bast.mail.message import Attachment, Message
from bast.mail.transport import MailError, PermanentMailError, RetryableMailError, Sent, Transport


class TransportContract:
    """Base class of the suite. Implement the five hooks below; the inherited tests do the rest."""

    pytestmark = pytest.mark.asyncio

    def make_transport(self) -> Transport:
        """A transport wired to a fake backend that accepts every message."""
        raise NotImplementedError

    def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
        """A transport whose fake backend fails the way a provider would for `kind`
        (network error, timeout, 429 or 5xx for retryable; a refusal or other 4xx for permanent)."""
        raise NotImplementedError

    def delivered(self, transport: Transport) -> list[Message]:
        """The messages the fake backend received, in order."""
        raise NotImplementedError

    def delivered_senders(self, transport: Transport) -> list[str]:
        """The resolved from address the fake backend saw for each delivered message, in order."""
        raise NotImplementedError

    async def test_minimal_message_returns_sent(self) -> None:
        transport = self.make_transport()
        message = Message(to=("a@example.com",), subject="Hi", text="Body")
        try:
            result = await transport.send(message, sender="noreply@example.com")
            assert isinstance(result, Sent)
            assert self.delivered(transport) == [message]
        finally:
            await transport.close()

    async def test_every_part_of_the_message_is_delivered(self) -> None:
        transport = self.make_transport()
        message = Message(
            to=("Zoë <zoe@example.com>", "b@example.com"),
            subject="Café ☕ 日本語",
            text="héllo wörld ☕",
            html="<p>héllo <b>wörld</b> ☕</p>",
            cc=("c@example.com",),
            bcc=("d@example.com",),
            reply_to=("reply@example.com",),
            attachments=(
                Attachment(filename="data.bin", content=bytes(range(256))),
                Attachment(filename="résumé.pdf", content=b"%PDF-1.4", content_type="application/pdf"),
            ),
            headers={"X-Trace": "abc"},
            tags={"campaign": "welcome"},
        )
        try:
            await transport.send(message, sender="Shop <shop@example.com>")
            assert self.delivered(transport) == [message]
        finally:
            await transport.close()

    async def test_retryable_failure_raises_retryable_mail_error(self) -> None:
        transport = self.make_failing_transport("retryable")
        try:
            with pytest.raises(MailError) as info:
                await transport.send(Message(to=("a@example.com",), subject="Hi", text="Body"), sender="n@example.com")
            assert isinstance(info.value, RetryableMailError)
            assert not isinstance(info.value, PermanentMailError)
        finally:
            await transport.close()

    async def test_permanent_failure_raises_permanent_mail_error(self) -> None:
        transport = self.make_failing_transport("permanent")
        try:
            with pytest.raises(MailError) as info:
                await transport.send(Message(to=("a@example.com",), subject="Hi", text="Body"), sender="n@example.com")
            assert isinstance(info.value, PermanentMailError)
            assert not isinstance(info.value, RetryableMailError)
        finally:
            await transport.close()

    async def test_resolved_sender_reaches_the_backend(self) -> None:
        transport = self.make_transport()
        message = Message(to=("a@example.com",), subject="Hi", text="Body", sender="override@example.com")
        try:
            await transport.send(message, sender="Resolved <resolved@example.com>")
            assert self.delivered_senders(transport) == ["Resolved <resolved@example.com>"]
        finally:
            await transport.close()

    async def test_message_is_not_mutated(self) -> None:
        transport = self.make_transport()
        message = Message(
            to=("a@example.com",),
            subject="Hi",
            text="Body",
            attachments=(Attachment(filename="a.txt", content=b"x"),),
            headers={"X-A": "1"},
            tags={"k": "v"},
        )
        before = copy.deepcopy(message)
        try:
            await transport.send(message, sender="n@example.com")
        finally:
            await transport.close()
        assert message == before

    async def test_ten_concurrent_sends_all_deliver(self) -> None:
        transport = self.make_transport()
        messages = [Message(to=(f"user{i}@example.com",), subject=f"Mail {i}", text="Body") for i in range(10)]
        try:
            results = await asyncio.gather(*(transport.send(m, sender="n@example.com") for m in messages))
            assert all(isinstance(r, Sent) for r in results)
            delivered = self.delivered(transport)
            assert len(delivered) == 10
            assert {m.subject for m in delivered} == {m.subject for m in messages}
        finally:
            await transport.close()

    async def test_close_is_idempotent(self) -> None:
        transport = self.make_transport()
        await transport.close()
        await transport.close()
