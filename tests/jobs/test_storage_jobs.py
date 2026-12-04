"""Jobs and the storage feature: a job runs in the organization it was queued in, so `disk()` inside
it is that organization's view; a job queued with no organization (system code) is unscoped; a
scheduled `per_organization` entry writes under each organization."""

from datetime import UTC, datetime
from pathlib import Path

from bast._context import ANONYMOUS, context
from bast.jobs import run_pending
from bast.jobs.scheduler import run_due
from bast.jobs.schedule import Schedule
from bast.organizations import Organization
from tests.jobs.conftest import SYSTEM, Build, shop

STORAGE_ORGS = ("database", "auth", "organizations", "audit", "jobs", "storage")


def _stored(root: Path) -> list[str]:
    return sorted(p.relative_to(root / "files").as_posix() for p in (root / "files").rglob("*") if p.is_file())


async def _organizations(*names: str) -> list[int]:
    ids: list[int] = []
    async with context(actor=SYSTEM, org=None):
        for name in names:
            organization = Organization(name=name, slug=name.lower())
            await organization.save()
            ids.append(organization.id)
    return ids


async def test_a_job_queued_in_an_organization_writes_under_it(build: Build, tmp_path: Path) -> None:
    root = tmp_path / "store"
    await build(STORAGE_ORGS, storage_root=str(root))
    [org] = await _organizations("Acme")
    async with context(actor=SYSTEM, org=org):
        await shop().StoreNote.dispatch(label="scoped")
    await shop().StoreNote.dispatch(label="system")  # outside any context: no organization
    assert await run_pending() == 2
    assert _stored(root) == sorted([f"org-{org}/notes/scoped.txt", "notes/system.txt"])


async def test_a_per_organization_schedule_writes_under_each_organization(build: Build, tmp_path: Path) -> None:
    root = tmp_path / "store"
    await build(STORAGE_ORGS, storage_root=str(root))
    a, b = await _organizations("A", "B")
    entry = Schedule("notes", shop().StoreNote, "0 3 * * *", per_organization=True, inputs={"label": "nightly"})  # pyright: ignore[reportArgumentType]
    since = datetime(2026, 12, 7, 2, 59, tzinfo=UTC).timestamp()
    until = datetime(2026, 12, 7, 3, 0, tzinfo=UTC).timestamp()
    assert len(await run_due([entry], since=since, until=until)) == 2
    assert await run_pending() == 2
    assert _stored(root) == [f"org-{a}/notes/nightly.txt", f"org-{b}/notes/nightly.txt"]


async def test_a_job_queued_anonymously_without_an_organization_writes_nothing(build: Build, tmp_path: Path) -> None:
    from bast.jobs.runtime import runtime

    root = tmp_path / "store"
    await build(STORAGE_ORGS, storage_root=str(root))
    job_id = await shop().StoreNote.dispatch(label="anon", actor=ANONYMOUS)
    assert await run_pending() == 1
    status = await runtime().driver.get_status(job_id)
    assert status is not None and status.state == "denied"
    assert not (root / "files").exists() or _stored(root) == []
