"""Mail receipts with the `jobs` feature (design 17tnw2buww3, 3.4): the receipt travels in the `mail.send` job's
inputs and is settled where the runner settles the job: sent when it is acknowledged, failed when it is parked
(whichever path parks it), and not at all on a retry."""

from collections.abc import Iterator

import pytest

from bast._context import Context
from bast.jobs.runtime import runtime
from bast.mail import send
from bast.mail import receipts
from bast.mail.receipts import Receipt
from bast.mail.transport import PermanentMailError, RetryableMailError
from tests.jobs.conftest import Build, Clock, queued
from tests.jobs.test_mail_send import build_mail, memory, run_mail

KIND = "test.kind"
settled: list[tuple[Receipt, bool]] = []


async def _handler(ctx: Context, receipt: Receipt, sent: bool) -> None:
    settled.append((receipt, sent))


@pytest.fixture(autouse=True)
def _kind(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    settled.clear()
    monkeypatch.setitem(receipts._handlers, KIND, _handler)  # pyright: ignore[reportPrivateUsage]
    yield


async def test_the_receipt_rides_in_the_job_and_is_settled_sent_on_success(build: Build) -> None:
    await build_mail(build)
    receipt = Receipt(KIND, 7, 1)
    await send("a@example.com", "Hi", "Body", receipt=receipt)
    [envelope] = await queued()
    assert envelope.inputs["receipt"] == {"kind": KIND, "record_id": 7, "attempt": 1}
    assert settled == []
    assert await run_mail() == 1
    assert settled == [(receipt, True)]


async def test_a_parked_mail_settles_failed(build: Build) -> None:
    await build_mail(build)
    memory().fail_with = PermanentMailError("refused")
    await send("a@example.com", "Hi", "Body", receipt=Receipt(KIND, 7, 1))
    assert await run_mail() == 1
    assert [sent for _, sent in settled] == [False]


async def test_a_retry_settles_nothing_until_the_mail_goes(build: Build, clock: Clock) -> None:
    await build_mail(build)
    memory().fail_with = RetryableMailError("down")
    await send("a@example.com", "Hi", "Body", receipt=Receipt(KIND, 7, 1))
    assert await run_mail() == 1
    assert settled == []
    memory().fail_with = None
    clock.advance(30)
    assert await run_mail() == 1
    assert [sent for _, sent in settled] == [True]


async def test_a_failing_handler_leaves_the_job_succeeded(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(ctx: Context, receipt: Receipt, sent: bool) -> None:
        raise ValueError("boom")

    monkeypatch.setitem(receipts._handlers, KIND, broken)  # pyright: ignore[reportPrivateUsage]
    await build_mail(build)
    await send("a@example.com", "Hi", "Body", receipt=Receipt(KIND, 7, 1))
    [envelope] = await queued()
    assert await run_mail() == 1
    status = await runtime().driver.get_status(envelope.job_id)
    assert status is not None and status.state == "succeeded"


async def test_a_mail_without_a_receipt_has_no_receipt_input(build: Build) -> None:
    await build_mail(build)
    await send("a@example.com", "Hi", "Body")
    [envelope] = await queued()
    assert set(envelope.inputs) == {"message", "mailer"}
