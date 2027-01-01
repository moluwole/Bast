"""Mail receipts without the `jobs` feature (design 17tnw2buww3, 3.4): `send(..., receipt=...)` settles the receipt
once the mail's fate is final, in a context of its own as the system actor "mail": after the commit for the memory
and console transports, after the background delivery for a provider, and never for an action that rolls back."""

import logging
from collections.abc import Iterator

import pytest

from bast._context import Context, context, system
from bast.database import Database
from bast.mail import flush, send
from bast.mail import receipts
from bast.mail.receipts import Receipt
from bast.mail.transport import PermanentMailError
from tests.mail.test_send import memory

SYSTEM = system("test")
KIND = "test.kind"
settled: list[tuple[Receipt, bool, str, bool]] = []


async def _handler(ctx: Context, receipt: Receipt, sent: bool) -> None:
    settled.append((receipt, sent, ctx.actor.id, ctx.has_session))


@pytest.fixture(autouse=True)
def _kind(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    settled.clear()
    monkeypatch.setitem(receipts._handlers, KIND, _handler)  # pyright: ignore[reportPrivateUsage]
    yield


async def test_a_receipt_is_settled_sent_after_the_commit(database: Database) -> None:
    receipt = Receipt(KIND, 7, 1)
    async with context(actor=SYSTEM, org=None):
        await send("a@example.com", "Hi", "Body", receipt=receipt)
        assert settled == []
    assert settled == [(receipt, True, "mail", True)]


async def test_a_rolled_back_action_settles_no_receipt(database: Database) -> None:
    with pytest.raises(RuntimeError):
        async with context(actor=SYSTEM, org=None):
            await send("a@example.com", "Hi", "Body", receipt=Receipt(KIND, 7, 1))
            raise RuntimeError("boom")
    assert settled == []


async def test_a_failed_delivery_is_settled_failed(database: Database) -> None:
    memory().fail_with = PermanentMailError("refused")
    async with context(actor=SYSTEM, org=None):
        await send("a@example.com", "Hi", "Body", receipt=Receipt(KIND, 7, 2))
    await flush()
    assert [(r.attempt, sent) for r, sent, _, _ in settled] == [(2, False)]


async def test_a_send_outside_any_context_settles_at_once(database: Database) -> None:
    await send("a@example.com", "Hi", "Body", receipt=Receipt(KIND, 3, 1))
    assert [(r.record_id, sent) for r, sent, _, _ in settled] == [(3, True)]


async def test_a_failing_handler_is_logged_by_type_and_the_mail_still_goes(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(ctx: Context, receipt: Receipt, sent: bool) -> None:
        raise ValueError("secret detail")

    monkeypatch.setitem(receipts._handlers, KIND, broken)  # pyright: ignore[reportPrivateUsage]
    with caplog.at_level(logging.ERROR, logger="bast.mail"):
        async with context(actor=SYSTEM, org=None):
            await send("a@example.com", "Hi", "Body", receipt=Receipt(KIND, 7, 1))
    assert len(memory().sent) == 1
    assert "ValueError" in caplog.text
    assert "secret detail" not in caplog.text


async def test_a_receipt_of_an_unregistered_kind_is_logged(database: Database, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.mail"):
        async with context(actor=SYSTEM, org=None):
            await send("a@example.com", "Hi", "Body", receipt=Receipt("nobody", 7, 1))
    assert "nobody" in caplog.text


def test_a_receipt_round_trips_and_refuses_bad_shapes() -> None:
    receipt = Receipt(KIND, 7, 1)
    assert Receipt.from_json(receipt.to_json()) == receipt
    for bad in ({}, {"kind": KIND, "record_id": "7", "attempt": 1}, {"kind": 1, "record_id": 7, "attempt": 1}):
        with pytest.raises(ValueError):
            Receipt.from_json(bad)
