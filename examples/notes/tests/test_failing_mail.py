from collections.abc import Iterator

import pytest

from bast import Settings
from bast.jobs import run_pending
from bast.mail import RetryableMailError, register_transport
from bast.mail.transports.memory import MemoryTransport
from bast.testing import JobsFake, MailFake, TestClient

from tests.helpers import make_note, sign_up


# --8<-- [start:outbox]
@pytest.fixture
def outbox() -> Iterator[MemoryTransport]:
    """The transport the app sends through, registered under the name `memory` before the app is built."""
    transport = MemoryTransport()
    register_transport("memory", lambda config: transport)
    yield transport
    register_transport("memory", lambda config: MemoryTransport())  # a registered name stays registered


@pytest.fixture
def bast_settings(bast_settings: Settings, outbox: MemoryTransport) -> Settings:
    """Asking for `outbox` here is what puts it first: `bast_app` is built from these settings."""
    return bast_settings
# --8<-- [end:outbox]


# --8<-- [start:failing]
async def test_a_failing_provider_sends_nothing(
    client: TestClient, jobs: JobsFake, mail: MailFake, outbox: MemoryTransport
) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    note_id = await make_note(ada)
    outbox.fail_with = RetryableMailError("the provider is down")

    assert (await ada.call("pin_note", {"note_id": note_id})).ok()  # the request does not wait on the provider
    await run_pending()  # the digest job queues the mail
    assert await run_pending(queues=["mail"]) == 1  # the first attempt fails

    mail.assert_nothing_sent()
    assert await run_pending(queues=["mail"]) == 0  # the retry is not due for several seconds
    assert len(jobs.queued()) == 1  # it waits on the queue
# --8<-- [end:failing]
