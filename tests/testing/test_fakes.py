"""The mail, jobs and storage fakes: assertions over Bast's own memory mail transport, memory queue
and local disk. The job shop (tests/apps/jobshop.py) is built with `jobs`, `mail` and `storage`."""

import sys
from collections.abc import AsyncIterator, Callable
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from bast import Bast, Settings
from bast.errors import ConfigurationError
from bast.mail import send
from bast.mail import job as _mail_job  # noqa: F401  registers `mail.send` at collection, as the per-test registry snapshots expect
from bast.storage.disks import build_disks
from bast.storage.local import LocalDisk
from bast.testing import fakes
from bast.testing.fakes import JobsFake, MailFake, StorageFake
from tests.testing.conftest import built_app

FEATURES = ("database", "auth", "audit", "jobs", "mail", "storage")


def shop() -> Any:
    return sys.modules["tests.apps.jobshop"]


@pytest.fixture
async def fake_app(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    settings = settings.model_copy(update={"queue_driver": "memory", "storage_root": str(tmp_path / "storage" / "local")})
    async with built_app("tests.apps.jobshop", FEATURES, tmp_path, settings) as built:
        yield built


@pytest.fixture
def mail(fake_app: Bast) -> MailFake:
    return MailFake.for_app(fake_app)


@pytest.fixture
def jobs(fake_app: Bast) -> JobsFake:
    return JobsFake.for_app(fake_app)


@pytest.fixture
def storage(fake_app: Bast) -> StorageFake:
    return StorageFake.for_app(fake_app)


async def mail_two(jobs: JobsFake) -> None:
    await send("ada@example.com", "Welcome", "Hello Ada", sender="app@example.com")
    await send("bob@example.com", "Receipt", "Thanks Bob", sender="app@example.com")
    await jobs.run_all()


async def test_mail_assert_sent_matches_to_and_subject(mail: MailFake, jobs: JobsFake) -> None:
    await mail_two(jobs)
    assert [m.subject for m in mail.sent] == ["Welcome", "Receipt"]
    assert mail.assert_sent(to="ada@example.com").subject == "Welcome"
    assert mail.assert_sent(subject="Receipt").to == ("bob@example.com",)
    assert mail.assert_sent(to="bob@example.com", subject="Receipt", count=1).subject == "Receipt"
    assert mail.assert_sent(count=2).subject == "Receipt"  # the last match
    assert mail.last().subject == "Receipt"
    assert mail.last(to="ada@example.com").subject == "Welcome"
    with pytest.raises(AssertionError):
        mail.assert_sent(to="ada@example.com", subject="Receipt")
    with pytest.raises(AssertionError):
        mail.assert_sent(to="ada@example.com", count=2)
    with pytest.raises(AssertionError):
        mail.assert_nothing_sent()


async def test_mail_assert_sent_failure_lists_sent_messages(mail: MailFake, jobs: JobsFake) -> None:
    with pytest.raises(AssertionError, match="nothing was sent"):
        mail.assert_sent(to="zed@example.com")
    await mail_two(jobs)
    with pytest.raises(AssertionError) as raised:
        mail.assert_sent(to="zed@example.com")
    text = str(raised.value)
    assert "zed@example.com" in text
    assert "ada@example.com" in text and "Welcome" in text
    assert "bob@example.com" in text and "Receipt" in text
    assert "Hello Ada" not in text  # bodies are not printed
    with pytest.raises(AssertionError, match="zed@example.com"):
        mail.last(to="zed@example.com")


async def test_mail_with_jobs_on_is_sent_after_run_all(mail: MailFake, jobs: JobsFake) -> None:
    await send("ada@example.com", "Welcome", "SECRET-BODY-9", sender="app@example.com")
    mail.assert_nothing_sent()
    [queued] = jobs.queued("mail.send")
    assert queued.queue == "mail"
    assert await jobs.run_all() == 1
    mail.assert_sent(to="ada@example.com", subject="Welcome")
    jobs.assert_nothing_queued()


async def test_jobs_assert_queued_with_payload_subset(jobs: JobsFake) -> None:
    jobs.assert_nothing_queued()
    await shop().ScheduledTick.dispatch(label="one")
    await shop().StoreNote.dispatch(label="two")
    assert len(jobs.queued()) == 2
    assert len(jobs.queued(shop().StoreNote)) == 1
    envelope = jobs.assert_queued(shop().ScheduledTick, label="one")
    assert envelope.inputs == {"label": "one"}
    assert jobs.assert_queued(shop().StoreNote).inputs == {"label": "two"}
    assert jobs.assert_queued(jobs.queued(shop().StoreNote)[0].name, label="two")  # by name too
    with pytest.raises(AssertionError) as raised:
        jobs.assert_queued(shop().ScheduledTick, label="other")
    assert "'one'" in str(raised.value)  # what is queued is listed
    with pytest.raises(AssertionError):
        jobs.assert_queued(shop().Flaky)
    with pytest.raises(AssertionError):
        jobs.assert_nothing_queued()


async def test_queued_failure_never_prints_a_mail_payload(jobs: JobsFake) -> None:
    await send("ada@example.com", "Welcome", "SECRET-BODY-9", sender="app@example.com")
    with pytest.raises(AssertionError) as raised:
        jobs.assert_queued(shop().Flaky)
    text = str(raised.value)
    assert "mail.send" in text
    assert "SECRET-BODY-9" not in text and "ada@example.com" not in text
    with pytest.raises(AssertionError) as raised:
        jobs.assert_nothing_queued()
    assert "ada@example.com" not in str(raised.value)


async def test_run_all_runs_jobs_queued_by_jobs(jobs: JobsFake, storage: StorageFake) -> None:
    await shop().StoreNote.dispatch(label="a")
    await shop().RecordElsewhere.dispatch(label="b")  # another queue
    shop().runs.clear()
    assert await jobs.run_all() == 2
    assert [run.job for run in shop().runs] == ["record_elsewhere"]
    jobs.assert_nothing_queued()
    await storage.assert_stored("notes/a.txt", content=b"a")
    assert await jobs.run_all() == 0


async def test_run_all_limit_raises(jobs: JobsFake) -> None:
    for n in range(3):
        await shop().ScheduledTick.dispatch(label=str(n))
    with pytest.raises(AssertionError, match="limit"):
        await jobs.run_all(limit=2)
    assert await jobs.run_all(limit=2) == 1  # the third is left
    await shop().ScheduledTick.dispatch(label="x")
    await shop().ScheduledTick.dispatch(label="y")
    assert await jobs.run_all(limit=2) == 2  # exactly the limit is fine


async def test_storage_assert_stored_and_missing(fake_app: Bast, storage: StorageFake) -> None:
    from bast.storage import disk

    await disk("local", unscoped=True).put("a/one.txt", b"one")
    await disk("local", unscoped=True).for_organization(7).put("two.txt", b"two")
    await storage.assert_stored("a/one.txt")
    await storage.assert_stored("a/one.txt", disk="local", content=b"one")
    await storage.assert_stored("two.txt", org=7, content=b"two")
    await storage.assert_missing("two.txt")
    await storage.assert_missing("two.txt", org=8)
    await storage.assert_missing("nope.txt")
    assert await storage.files() == ["a/one.txt", "org-7/two.txt"]
    assert await storage.files(org=7) == ["two.txt"]
    assert await storage.files(org=8) == []
    with pytest.raises(AssertionError) as raised:
        await storage.assert_stored("nope.txt")
    assert "a/one.txt" in str(raised.value)  # what is stored is listed
    with pytest.raises(AssertionError, match="content"):
        await storage.assert_stored("a/one.txt", content=b"different")
    with pytest.raises(AssertionError):
        await storage.assert_missing("a/one.txt")
    with pytest.raises(ConfigurationError):
        await storage.assert_stored("a/one.txt", disk="unknown")


async def test_for_app_refuses_an_app_without_the_feature(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    async with built_app("tests.apps.testing_app", ("database",), tmp_path, settings) as bare:
        for fake in (MailFake, JobsFake, StorageFake):
            with pytest.raises(ConfigurationError):
                fake.for_app(bare)  # type: ignore[attr-defined]


def test_s3_disk_is_replaced_by_local_in_tests(tmp_path: Path) -> None:
    configured: dict[str, dict[str, Any]] = {
        "media": {"driver": "s3", "bucket": "media", "region": "nyc3"},
        "local": {"driver": "local", "root": "storage"},
    }
    config = fakes.test_storage_config(tmp_path, configured)
    assert config == {
        "media": {"driver": "local", "root": str(tmp_path / "storage" / "media")},
        "local": {"driver": "local", "root": str(tmp_path / "storage" / "local")},
    }
    assert configured["media"]["driver"] == "s3"  # not changed
    disks = build_disks(Settings(storage_disk="media"), config, key=b"k" * 32)
    assert all(isinstance(built, LocalDisk) for built in disks.local_disks().values())
    assert set(disks.local_disks()) == {"media", "local"}
    assert fakes.test_storage_config(tmp_path, None) == {"local": {"driver": "local", "root": str(tmp_path / "storage" / "local")}}


def test_test_storage_config_is_not_collected_as_a_test() -> None:
    assert getattr(fakes.test_storage_config, "__test__") is False


def test_fakes_are_exported_lazily() -> None:
    import bast.testing as testing

    assert testing.MailFake is MailFake
    assert testing.JobsFake is JobsFake
    assert testing.StorageFake is StorageFake
    assert testing.test_storage_config is fakes.test_storage_config


async def test_run_all_reports_failed_jobs(jobs: JobsFake) -> None:
    await shop().AlwaysFails.dispatch()
    await shop().RecordElsewhere.dispatch(label="fine")
    with pytest.raises(AssertionError) as raised:
        await jobs.run_all()
    text = str(raised.value)
    assert "AlwaysFails" in text or "always_fails" in text
    assert "RuntimeError" in text
    assert "the secret detail" not in text
    assert len([run for run in shop().runs if run.job == "record_elsewhere"]) == 1  # the other job still ran


async def test_run_all_can_leave_failures_to_the_test(jobs: JobsFake) -> None:
    await shop().AlwaysFails.dispatch()
    assert await jobs.run_all(raise_failures=False) == 3  # the first run and its two retries


async def test_mail_to_matches_case_insensitively(mail: MailFake, jobs: JobsFake) -> None:
    await mail_two(jobs)
    assert mail.assert_sent(to="ADA@Example.com").subject == "Welcome"
    assert mail.last(to="Bob@EXAMPLE.com").subject == "Receipt"


def stepping_clock(jobs: JobsFake) -> None:
    """A clock that moves 10 seconds at every reading, so a retry backoff is over by the next look."""
    ticks = count()

    def clock() -> float:
        return next(ticks) * 10.0

    jobs._runtime.clock = clock  # pyright: ignore[reportPrivateUsage]
    jobs._driver.clock = clock  # pyright: ignore[reportPrivateUsage]


async def test_run_all_does_not_report_a_job_that_recovers(jobs: JobsFake) -> None:
    stepping_clock(jobs)
    shop().controls.failures = 1
    await shop().Flaky.dispatch()
    assert await jobs.run_all() == 2  # failed once, then succeeded: no raise
    assert len([run for run in shop().runs if run.job == "flaky"]) == 2


async def test_run_all_reports_a_job_that_keeps_failing_and_the_limit_note(jobs: JobsFake) -> None:
    stepping_clock(jobs)
    shop().controls.failures = 10
    await shop().Flaky.dispatch()
    with pytest.raises(AssertionError, match="RuntimeError") as raised:
        await jobs.run_all()
    assert "flaky" in str(raised.value)
    shop().controls.failures = 10
    await shop().Flaky.dispatch()
    await shop().ScheduledTick.dispatch(label="a")
    await shop().ScheduledTick.dispatch(label="b")
    with pytest.raises(AssertionError, match="limit") as limited:
        await jobs.run_all(limit=1)
    assert "failed so far" in str(limited.value) and "RuntimeError" in str(limited.value)
