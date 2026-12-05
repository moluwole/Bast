import pytest

import bast
from bast import Actor
from bast.testing import JobsFake, MailFake, StorageFake, TestClient

from actions.digest import MailDigest

from tests.helpers import make_note, sign_up


# --8<-- [start:jobs]
async def test_jobs_wait_until_the_test_runs_them(client: TestClient, jobs: JobsFake) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    note_id = await make_note(ada)
    jobs.assert_nothing_queued()

    await ada.call("pin_note", {"note_id": note_id})

    envelope = jobs.assert_queued("mail_digest")  # by name, or pass the class
    assert envelope.queue == "default"
    assert len(jobs.queued()) == 1
    assert await jobs.run_all() == 2  # the digest, and the mail job the digest queued
# --8<-- [end:jobs]


# --8<-- [start:delayed]
async def test_a_delayed_job_is_not_due(client: TestClient, jobs: JobsFake) -> None:
    await sign_up(client, "ada@example.com", "Acme")

    async with bast.context(actor=Actor("user", "1"), org=1, label="test"):
        await MailDigest.dispatch(delay=60)  # queued when the block commits

    assert await jobs.run_all() == 0  # not due: it waits
    assert len(jobs.queued("mail_digest")) == 1
# --8<-- [end:delayed]


# --8<-- [start:failed]
async def test_a_job_that_is_denied_is_not_silent(client: TestClient, jobs: JobsFake) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")

    async with bast.context(actor=Actor("user", "99"), org=1, label="test"):  # there is no user 99
        job_id = await MailDigest.dispatch()

    with pytest.raises(AssertionError, match="denied"):
        await jobs.run_all()  # drains the queue, then names the job that ended denied
    assert (await ada.call("job_status", {"job_id": job_id})).ok()["state"] == "denied"
# --8<-- [end:failed]


# --8<-- [start:mail]
async def test_what_was_mailed(client: TestClient, jobs: JobsFake, mail: MailFake) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    note_id = await make_note(ada)
    mail.assert_nothing_sent()

    await ada.call("pin_note", {"note_id": note_id})
    await jobs.run_all()

    message = mail.last(to="ada@example.com")
    assert message.subject == "Your pinned notes"
    assert [m.subject for m in mail.sent] == ["Your pinned notes"]
# --8<-- [end:mail]


# --8<-- [start:storage]
async def test_the_upload_is_on_the_disk(client: TestClient, storage: StorageFake) -> None:
    ada, acme = await sign_up(client, "ada@example.com", "Acme")
    note_id = await make_note(ada)
    ticket = (await ada.call("attach_file", {"note_id": note_id, "filename": "agenda.txt", "content_type": "text/plain"})).ok()
    assert await storage.files() == []

    await client.rest.put(ticket["url"], content=b"Mon: write docs", headers=ticket["headers"])

    [path] = await storage.files(org=acme.id)  # as the organization sees it
    await storage.assert_stored(path, org=acme.id, content=b"Mon: write docs")
    await storage.assert_missing("notes/0/never-uploaded", org=acme.id)
    assert (await storage.files())[0].startswith(f"org-{acme.id}/")  # whole disk: paths as stored
# --8<-- [end:storage]
