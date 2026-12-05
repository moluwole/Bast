"""APP_KEY rotation, start to finish, as an operator lives it: a planned rollover with old and new
processes running side by side, and a leaked key. Each "process" is a Settings configured with
`use_keys`; they share one queue, one disk root and the same clock."""

from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

import bast.mail.job  # noqa: F401  # pyright: ignore[reportUnusedImport]  (registers mail.send before an app is built)
from bast import hooks
from bast.auth.tokens import decode_access_claims, issue_access_token
from bast.errors import Unauthenticated
from bast.jobs import run_pending
from bast.jobs.envelope import REJECTED, signed_with_current, verify
from bast.jobs.reseal import ResealResult, key_report, reseal_all, reseal_one
from bast.jobs.runtime import runtime
from bast.jobs.scheduler import job_id_for
from bast.mail import send
from bast.mail.sealed import mail_key_from
from bast.mail.transports.memory import MemoryTransport
from bast.storage.links import storage_key, storage_keys
from bast.storage.local import LocalDisk
from tests.jobs import conftest as jobs
from tests.jobs.conftest import Build, Clock, queued, shop, use_keys

# The job shop, its clock and its queue, as tests/jobs builds them.
build = jobs.build
clock = jobs.clock
queue_driver = jobs.queue_driver

A = "key-a-the-key-in-use-at-least-32-bytes-long!!"
N = "key-n-the-new-key-at-least-32-bytes-long-too!"
B = "key-b-the-replacement-for-a-leaked-key-32-bytes"

BASE = "http://testserver"
NOW = 1_800_000_000.0
FEATURES = ("database", "auth", "audit", "jobs", "mail")
USER = 7


def disk_of_this_process(root: Path) -> LocalDisk:
    """The local disk as the process configured now builds it: sign with the current key, verify with all."""
    keys = storage_keys()
    return LocalDisk(
        "local",
        root,
        url=BASE,
        signing_key=storage_key(),
        verify_keys=keys[1:],
        clock=lambda: NOW,
    )


async def signed_link(root: Path, path: str) -> str:
    return await disk_of_this_process(root).download_link(path, expires_in=timedelta(hours=1))


def link_opens(root: Path, url: str) -> str | None:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    return disk_of_this_process(root).link_is_valid(
        "GET",
        parts.path.removeprefix("/storage/local/"),
        expires=int(query["expires"]),
        signature=query["signature"],
        extra={k: v for k, v in query.items() if k not in ("expires", "signature")},
    )


def token_is_accepted(token: str) -> bool:
    try:
        return decode_access_claims(token) == (USER, 0)
    except Unauthenticated:
        return False


def sent_subjects() -> list[str]:
    mailers = hooks.get_hooks().mail
    assert mailers is not None
    transport = mailers.get().transport
    assert isinstance(transport, MemoryTransport)
    return sorted(message.subject for message, _ in transport.sent)


async def work() -> int:
    """One worker pass over the default and the mail queues."""
    return await run_pending() + await run_pending(queues=("mail",))


def labels_run() -> list[str]:
    return sorted(run.inputs["label"] for run in shop().runs)


async def all_verify() -> bool:
    envelopes = await queued()
    return bool(envelopes) and all(verify(envelope) for envelope in envelopes)


async def test_planned_rollover(build: Build, clock: Clock, tmp_path: Path) -> None:
    await build(FEATURES, mail_mailer="memory")
    (tmp_path / "files").mkdir()
    (tmp_path / "files" / "a.txt").write_text("hello")
    root = tmp_path / "files"

    # 1. Everything is running on A: a token, a job, a delayed job, a mail and a download link.
    use_keys(A)
    token_a = issue_access_token(USER)
    await shop().RecordRun.dispatch(label="job-a")
    await shop().RecordRun.dispatch(label="job-a-delayed", delay=3600)
    await send("a@example.com", "mail-a", "Body")
    link_a = await signed_link(root, "a.txt")
    assert (await key_report(runtime().driver)).old_key_only == 0

    # 2. Stage N on every process (old and new alike): nothing changes for anyone, N is only known.
    use_keys(A, next_key=N)
    assert token_is_accepted(token_a) and link_opens(root, link_a) == "a.txt" and await all_verify()
    assert (await key_report(runtime().driver)).staged is True

    # 3. Promote, one process at a time. The new process signs with N, and keeps A to read what exists.
    use_keys(N, previous=A)
    token_n = issue_access_token(USER)
    await shop().RecordRun.dispatch(label="job-n")
    await send("a@example.com", "mail-n", "Body")
    link_n = await signed_link(root, "a.txt")
    assert (await key_report(runtime().driver)).old_key_only == 3  # job-a, delayed, mail-a

    # ... while an old process (still on A, with N staged) reads everything the new one wrote.
    use_keys(A, next_key=N)
    assert token_is_accepted(token_a) and token_is_accepted(token_n)
    assert link_opens(root, link_a) == "a.txt" and link_opens(root, link_n) == "a.txt"
    assert await all_verify()
    # The old process also opens the mail the new one sealed with N (its staged key), and its own.
    assert await run_pending(queues=("mail",)) == 2
    assert sent_subjects() == ["mail-a", "mail-n"]

    # 4. The whole fleet is on N with A as the previous key: both phases' artifacts still work.
    use_keys(N, previous=A)
    assert token_is_accepted(token_a) and token_is_accepted(token_n)
    assert link_opens(root, link_a) == "a.txt" and link_opens(root, link_n) == "a.txt"
    assert await work() == 2  # both jobs (the mails went out above; the delayed job is not due)
    assert labels_run() == ["job-a", "job-n"]

    # 5. Reseal what is left on A (the delayed job); the report then says nothing needs A.
    driver = runtime().driver
    assert (await key_report(driver)).old_key_only == 1
    assert await reseal_all(driver) == ResealResult(resealed=1, skipped=0, unopenable=0, unverifiable=0)
    report = await key_report(driver)
    assert (report.old_key_only, report.in_flight_old, report.unverifiable) == (0, 0, 0)
    [delayed] = await queued()
    assert signed_with_current(delayed)

    # 6. Drop A. What was resealed still runs; what only A vouched for is refused, as documented.
    use_keys(N)
    assert await all_verify()
    assert not token_is_accepted(token_a) and link_opens(root, link_a) is None
    assert token_is_accepted(token_n) and link_opens(root, link_n) == "a.txt"
    clock.advance(3601)
    assert await work() == 1
    assert labels_run() == ["job-a", "job-a-delayed", "job-n"]
    status = await driver.get_status(delayed.job_id)
    assert status is not None and status.state == "succeeded"


async def test_leaked_key(build: Build, tmp_path: Path) -> None:
    await build(FEATURES, mail_mailer="memory")
    root = tmp_path
    (root / "a.txt").write_text("hello")

    # Under A (which leaks): a token, a job, a mail and a link.
    use_keys(A)
    token = issue_access_token(USER)
    job_id = await shop().RecordRun.dispatch(label="job-a")
    await send("a@example.com", "mail-a", "Body")
    link = await signed_link(root, "a.txt")

    # The fix is a replacement key and nothing else: no PREVIOUS, since A is not to be trusted any more.
    use_keys(B)
    assert not token_is_accepted(token)
    assert link_opens(root, link) is None
    assert await work() == 2
    assert labels_run() == [] and sent_subjects() == []
    driver = runtime().driver
    parked = {status.id: status for status in await driver.parked()}
    assert len(parked) == 2 and {status.error for status in parked.values()} == {REJECTED}

    # The operator reviews each parked job and re-signs it. The mail needs the old key to open it.
    found = await driver.parked_envelope(job_id)
    assert found is not None
    assert await reseal_one(driver, found[0]) is True
    [mail_id] = [job for job in parked if job != job_id]
    found_mail = await driver.parked_envelope(mail_id)
    assert found_mail is not None
    with pytest.raises(ValueError, match="does not open"):  # without A's mail key it cannot be opened
        await reseal_one(driver, found_mail[0])
    assert mail_id in {status.id for status in await driver.parked()}
    assert await reseal_one(driver, found_mail[0], mail_keys=[mail_key_from(A)]) is True

    assert await work() == 2
    assert labels_run() == ["job-a"] and sent_subjects() == ["mail-a"]
    assert await driver.parked() == []


async def test_scheduler_ids_use_current_key_only(build: Build) -> None:
    await build(FEATURES)
    use_keys(B)
    alone = job_id_for("k")
    use_keys(B, previous=A)
    assert job_id_for("k") == alone
    use_keys(B, next_key=N, previous=A)
    assert job_id_for("k") == alone
    use_keys(A)
    assert job_id_for("k") != alone
