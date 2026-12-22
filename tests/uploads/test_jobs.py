"""Uploads and jobs: `Job.dispatch` stores where the file is (never a token), the worker rebuilds the
`Upload` in the job's organization, and an unsaved spool or a raw reference cannot be queued."""

import dataclasses
from collections.abc import Iterator
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any

from pydantic import SecretStr

import pytest

from bast import Action, Context, hooks
from bast._context import context, system
from bast.actions import spec_for
from bast.actors import ref_of
from bast.errors import ConfigurationError, InvalidInput
from bast.jobs import Job, run_pending
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.job import _envelope, envelope_inputs, queue_as  # pyright: ignore[reportPrivateUsage]
from bast.jobs.reseal import _checked_inputs  # pyright: ignore[reportPrivateUsage]
from bast.jobs.runtime import JobsRuntime, register_handler, runtime
from bast.pipeline import run_action
from bast.storage.disks import Disks
from bast.uploads import Upload
from bast.uploads.upload import SpooledPart
from tests.uploads.support import Sink, install, reference

SYSTEM = system("importer")
DATA = b"name\nAda\n"
FEATURES = frozenset({"organizations", "storage", "jobs"})


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Disks, Sink, MemoryDriver]:
    disks, sink = install(tmp_path, features=FEATURES)
    driver = MemoryDriver(status_retention=3600, visibility_margin=30)
    hooks.install(dataclasses.replace(hooks.get_hooks(), jobs=JobsRuntime(driver)))
    register_handler()
    return disks, sink, driver


@pytest.fixture
def jobs(setup: tuple[Disks, Sink, MemoryDriver]) -> dict[str, Any]:
    """A job that reads its file, and an action that queues it with whatever it is given."""
    read: list[bytes] = []

    class ProcessCsv(Job):
        """Process a CSV file."""

        policy = "public"
        retries = 0

        async def handle(self, ctx: Context, file: Upload) -> None:
            read.append(await file.read())

    class ImportLater(Action):
        """Queue the file for processing."""

        policy = "public"

        async def handle(self, ctx: Context, file: Upload, save: bool = False) -> str:
            if save:
                await file.save("kept/people.csv")
            return await ProcessCsv.dispatch(file=file)

    return {"job": ProcessCsv, "action": spec_for(ImportLater), "read": read}


def system_reference(path: str = "org-1/uploads/a.csv") -> str:
    return reference(path, actor_type="system", actor_id="importer")


async def put(disks: Disks, path: str = "org-1/uploads/a.csv") -> None:
    await disks.get().put(path, DATA, content_type="text/csv")


async def test_job_dispatch_stores_path_not_token(setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any]) -> None:
    disks, _, driver = setup
    await put(disks)
    token = system_reference()
    await run_action(jobs["action"], {"file": token}, actor=SYSTEM, organization_id=1, via="rest")
    [envelope] = driver.queued()
    assert envelope.inputs["file"] == {"disk": "local", "path": "org-1/uploads/a.csv", "organization_id": 1}
    assert token not in envelope.to_json()


async def test_job_runs_with_upload(setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any]) -> None:
    disks, sink, _ = setup
    await put(disks)
    job_id = await run_action(jobs["action"], {"file": system_reference()}, actor=SYSTEM, organization_id=1, via="rest")
    assert await run_pending() == 1
    assert jobs["read"] == [DATA]
    status = await runtime().driver.get_status(job_id)
    assert status is not None and status.state == "succeeded"
    job_entry = next(entry for entry in sink.entries if entry.via == "job")
    assert job_entry.outcome == "succeeded"
    assert job_entry.inputs["file"]["upload"]["path"] == "org-1/uploads/a.csv"


async def test_job_with_an_upload_and_a_secret_seals_the_secret_and_keeps_the_file(
    setup: tuple[Disks, Sink, MemoryDriver],
) -> None:
    disks, _, driver = setup
    await put(disks)
    seen: list[tuple[bytes, str]] = []

    class SignAndStore(Job):
        """Read a file and use a secret with it."""

        policy = "public"
        retries = 0

        async def handle(self, ctx: Context, file: Upload, token: SecretStr) -> None:
            seen.append((await file.read(), token.get_secret_value()))

    class SignLater(Action):
        """Queue the file with a secret."""

        policy = "public"

        async def handle(self, ctx: Context, file: Upload, token: SecretStr) -> str:
            return await SignAndStore.dispatch(file=file, token=token)

    await run_action(
        spec_for(SignLater), {"file": system_reference(), "token": "s3cr3t-value"}, actor=SYSTEM, organization_id=1, via="rest"
    )
    [envelope] = driver.queued()
    stored = {"disk": "local", "path": "org-1/uploads/a.csv", "organization_id": 1}
    assert envelope.inputs == {"file": stored, "token": "[redacted]"}
    assert envelope.sealed is not None and "s3cr3t-value" not in envelope.to_json()
    assert _checked_inputs(envelope, ())["file"] == stored  # jobs:reseal accepts it as not forged
    assert await run_pending() == 1
    assert seen == [(DATA, "s3cr3t-value")]


async def test_saved_spool_dispatches_its_saved_copy(
    setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any], spools: list[SpooledTemporaryFile[bytes]]
) -> None:
    _, _, driver = setup
    await run_action(
        jobs["action"], {"file": part(spools), "save": True}, actor=SYSTEM, organization_id=1, via="rest"
    )
    [envelope] = driver.queued()
    assert envelope.inputs["file"] == {"disk": "local", "path": "org-1/kept/people.csv", "organization_id": 1}
    assert await run_pending() == 1
    assert jobs["read"] == [DATA]


async def _queue_stored(job: type[Job], stored: dict[str, Any], org: int | None) -> str:
    spec = spec_for(job)
    validated = spec.input_model.model_validate({"file": stored}, context={"bast_job": True})
    full, public = envelope_inputs(spec, validated)
    envelope = _envelope(job, spec, full, public, ref_of(SYSTEM, org), 0)
    await runtime().enqueue(envelope)
    return envelope.job_id


@pytest.mark.parametrize(
    "stored",
    [
        {"disk": "local", "path": "org-2/uploads/a.csv", "organization_id": 1},
        {"disk": "local", "path": "org-2/uploads/a.csv", "organization_id": 2},
        {"disk": "local", "path": "uploads/a.csv", "organization_id": 1},
        {"disk": "local", "path": "org-1/../org-2/uploads/a.csv", "organization_id": 1},
        {"disk": "elsewhere", "path": "org-1/uploads/a.csv", "organization_id": 1},
    ],
)
async def test_job_path_outside_org_refused(
    setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any], stored: dict[str, Any]
) -> None:
    disks, sink, _ = setup
    await put(disks, "org-2/uploads/a.csv")
    await put(disks, "uploads/a.csv")
    job_id = await _queue_stored(jobs["job"], stored, 1)
    assert await run_pending() == 1
    assert jobs["read"] == []
    status = await runtime().driver.get_status(job_id)
    assert status is not None and (status.state, status.error) == ("failed", "InvalidInput")
    [entry] = sink.entries
    # Where the job's file was meant to be, so an operator can tell which file it was: never a token.
    shown = {"file": {"upload": {"disk": stored["disk"], "path": stored["path"]}}}
    assert (entry.via, entry.outcome, entry.inputs) == ("job", "failed", shown)


async def test_job_whose_file_is_gone_audits_where_it_was(
    setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any]
) -> None:
    disks, sink, _ = setup
    await put(disks)
    await run_action(jobs["action"], {"file": system_reference()}, actor=SYSTEM, organization_id=1, via="rest")
    await disks.get().delete("org-1/uploads/a.csv")
    assert await run_pending() == 1
    assert jobs["read"] == []
    entry = next(entry for entry in sink.entries if entry.via == "job")
    assert (entry.outcome, entry.error) == ("failed", "InvalidInput")
    assert entry.inputs == {"file": {"upload": {"disk": "local", "path": "org-1/uploads/a.csv"}}}


async def test_job_without_organization_needs_organizations_off(
    setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any]
) -> None:
    disks, _, _ = setup
    await put(disks, "uploads/a.csv")
    job_id = await _queue_stored(jobs["job"], {"disk": "local", "path": "uploads/a.csv", "organization_id": None}, None)
    assert await run_pending() == 1
    status = await runtime().driver.get_status(job_id)
    assert status is not None and status.state == "failed"  # organizations on: no organization, no file
    assert jobs["read"] == []

    hooks.install(dataclasses.replace(hooks.get_hooks(), features=frozenset({"storage", "jobs"})))
    await _queue_stored(jobs["job"], {"disk": "local", "path": "uploads/a.csv", "organization_id": None}, None)
    assert await run_pending() == 1
    assert jobs["read"] == [DATA]


@pytest.fixture
def spools() -> Iterator[list[SpooledTemporaryFile[bytes]]]:
    made: list[SpooledTemporaryFile[bytes]] = []
    yield made
    for spool in made:
        spool.close()


def part(spools: list[SpooledTemporaryFile[bytes]]) -> SpooledPart:
    spool: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(max_size=1024)
    spool.write(DATA)
    spool.seek(0)
    spools.append(spool)
    return SpooledPart(filename="people.csv", content_type="text/csv", size=len(DATA), file=spool)


async def test_unsaved_spool_dispatch_raises(
    setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any], spools: list[SpooledTemporaryFile[bytes]]
) -> None:
    _, _, driver = setup
    with pytest.raises(ConfigurationError, match="save the upload before queueing a job with it"):
        await run_action(jobs["action"], {"file": part(spools)}, actor=SYSTEM, organization_id=1, via="rest")
    assert driver.queued() == []


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(lambda: system_reference(), id="reference string"),
        pytest.param(lambda: {"disk": "local", "path": "org-1/uploads/a.csv", "organization_id": 1}, id="stored form"),
    ],
)
async def test_dispatch_takes_only_an_upload(
    setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any], value: Any
) -> None:
    _, _, driver = setup
    with pytest.raises(ConfigurationError):
        await jobs["job"].dispatch(file=value())
    assert driver.queued() == []


STORED_REFUSED = "The upload is not available to this job"


@pytest.mark.parametrize(
    "stored",
    [
        {"disk": "local", "path": "org-2/uploads/a.csv", "organization_id": 1},
        {"disk": "local", "path": "org-1/uploads/a.csv", "organization_id": 2},
        {"disk": "local", "path": "org-1/../org-2/uploads/a.csv", "organization_id": 1},
        {"disk": "elsewhere", "path": "org-1/uploads/a.csv", "organization_id": 1},
        {"disk": "local", "path": "org-1/uploads/missing.csv", "organization_id": 1},
    ],
)
async def test_every_stored_form_failure_has_one_message(
    setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any], stored: dict[str, Any]
) -> None:
    disks, _, _ = setup
    await put(disks)
    await put(disks, "org-2/uploads/a.csv")
    with pytest.raises(InvalidInput) as caught:
        await run_action(spec_for(jobs["job"]), {"file": stored}, actor=SYSTEM, organization_id=1, via="job")
    assert (str(caught.value), caught.value.details) == (STORED_REFUSED, {"file": [{"code": "not_available", "message": STORED_REFUSED}]})


def org_upload(disks: Disks, organization_id: int) -> Upload:
    raw = disks.get()
    return Upload._from_disk(  # pyright: ignore[reportPrivateUsage]
        raw,
        f"org-{organization_id}/uploads/a.csv",
        view=raw.for_organization(organization_id),
        content_type="text/csv",
        size=len(DATA),
    )


async def test_dispatch_without_context_refuses_an_organization_upload(
    setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any]
) -> None:
    disks, _, driver = setup
    with pytest.raises(ConfigurationError, match="organization"):
        await jobs["job"].dispatch(file=org_upload(disks, 1))
    assert driver.queued() == []


async def test_dispatch_in_another_organization_refused(
    setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any]
) -> None:
    disks, _, driver = setup
    with pytest.raises(ConfigurationError, match="organization"):
        async with context(actor=SYSTEM, org=2):
            await jobs["job"].dispatch(file=org_upload(disks, 1))
    assert driver.queued() == []


async def test_queue_as_in_another_organization_refused(
    setup: tuple[Disks, Sink, MemoryDriver], jobs: dict[str, Any]
) -> None:
    disks, _, driver = setup
    with pytest.raises(ConfigurationError, match="organization"):
        await queue_as(jobs["job"], {"file": org_upload(disks, 1)}, ref_of(SYSTEM, 2))
    assert driver.queued() == []
    queued = await queue_as(jobs["job"], {"file": org_upload(disks, 1)}, ref_of(SYSTEM, 1))
    assert queued.queued


def test_job_form_is_private() -> None:
    assert not hasattr(Upload, "job_form")
