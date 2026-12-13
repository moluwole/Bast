"""Queued event handlers with the `jobs` feature on: each one queued as its own job once the emitting
transaction commits, run as the emitter in the emitter's organization, with a model payload stored as
its key and id only (Review Focus 1), a deleted record parked "failed" (3), a deactivated emitter
parked "denied" (5)."""

import logging
import sys
import types

import pytest

from bast._context import Actor, context
from bast.actions import registry
from bast.actors import ActorRef
from bast.auth import User, hash_password
from bast.errors import ConfigurationError
from bast.events import on, queued_handlers
from bast.jobs import run_pending
from bast.jobs.envelope import JobStatus, verify
from bast.jobs.runtime import runtime
from bast.organizations import Membership, Organization
from bast.pipeline import run_action
from tests.jobs.conftest import (
    SYSTEM, Build, Clock, audit_entries, both_drivers, make_user, nothing_stored, queued, shop,
)  # fmt: skip

EVENTS = ("events",)
NOTED = "event.shop.noted.remember_note"
TOUCHED = "event.shop.user_touched.remember_user"
TENANTS = "tests.apps.jobtenants"


async def status_of(job_id: str) -> JobStatus:
    status = await runtime().driver.get_status(job_id)
    assert status is not None
    return status


async def announce(
    actor: Actor, label: str = "hello", *, organization_id: int | None = None, **inputs: object
) -> object:
    values = {"label": label, **inputs}
    return await run_action(registry["announce"], values, actor=actor, organization_id=organization_id, via="internal")


async def announce_user(actor: Actor, user_id: int) -> object:
    spec = registry["announce_user"]
    return await run_action(spec, {"user_id": user_id}, actor=actor, organization_id=None, via="internal")


@both_drivers
async def test_queued_handler_is_queued_only_after_commit_and_runs_as_the_emitter(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    assert await announce(ada) == "hello"

    [envelope] = await queued()
    assert (envelope.name, envelope.queue) == (NOTED, "events")
    assert envelope.actor == ActorRef(type="user", id=ada.id, organization_id=None)
    assert (envelope.max_retries, envelope.timeout) == (3, 300.0)
    assert envelope.inputs == {"payload": {"json": {"label": "hello"}}}
    assert verify(envelope)
    assert shop().runs == []  # queued, not run

    assert await run_pending(queues=EVENTS) == 1
    [ran] = shop().runs
    assert (ran.job, ran.actor, ran.organization_id, ran.via) == ("remember_note", ada, None, "job")
    assert ran.inputs == {"payload": {"label": "hello"}}
    entries = await audit_entries(via="job")
    assert [(e.action, e.actor_id, e.outcome) for e in entries] == [(NOTED, ada.id, "succeeded")]
    assert (await status_of(envelope.job_id)).state == "succeeded"


@both_drivers
async def test_rolled_back_action_queues_nothing(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    with pytest.raises(RuntimeError):
        await announce(ada, fail=True)
    assert await nothing_stored()
    assert await run_pending(queues=EVENTS) == 0
    assert shop().runs == []


async def test_model_payload_envelope_holds_only_model_and_id(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    ada_id = int(ada.id or 0)
    async with context(actor=SYSTEM, org=None):
        password_hash = (await User.find(ada_id)).password_hash
    await announce_user(ada, ada_id)

    [envelope] = await queued()
    assert envelope.name == TOUCHED
    assert envelope.inputs == {"payload": {"model": "User", "id": ada_id}}
    stored = envelope.to_json()
    assert "password" not in stored and password_hash not in stored and "ada@x.io" not in stored

    assert await run_pending(queues=EVENTS) == 1
    [ran] = shop().runs
    assert ran.inputs == {"user": ada_id}  # the handler got the reloaded User
    status = await status_of(envelope.job_id)
    assert status.state == "succeeded"
    assert password_hash not in repr(status) and "ada@x.io" not in repr(status)
    [entry] = await audit_entries(via="job")
    assert entry.inputs == {"payload": {"model": "User", "id": ada_id}}
    assert password_hash not in repr(entry.inputs)


async def test_deleted_record_parks_not_found_without_calling_handler(build: Build, clock: Clock) -> None:
    await build()
    ada = await make_user("ada@x.io")
    bob = await make_user("bob@x.io", roles=())
    bob_id = int(bob.id or 0)
    await announce_user(ada, bob_id)
    async with context(actor=SYSTEM, org=None):
        await (await User.find(bob_id)).delete()
    [envelope] = await queued()

    assert await run_pending(queues=EVENTS) == 1
    clock.advance(3600)
    assert await run_pending(queues=EVENTS) == 0  # not retried
    status = await status_of(envelope.job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 1, "NotFound")
    assert [s.id for s in await runtime().driver.parked()] == [envelope.job_id]
    assert shop().runs == []
    [entry] = await audit_entries(via="job")
    assert (entry.action, entry.outcome, entry.error) == (TOUCHED, "failed", "NotFound")
    assert entry.inputs == {"payload": {"model": "User", "id": bob_id}}


async def test_record_of_another_organization_parks_not_found_without_calling_handler(build: Build) -> None:
    """The reload runs in the job's organization (the emitter's): a record outside it is NotFound."""
    await build(["database", "auth", "organizations", "audit", "jobs"], modules=[TENANTS])
    tenants = sys.modules[TENANTS]
    async with context(actor=SYSTEM, org=None):
        acme, globex = Organization(name="Acme", slug="acme"), Organization(name="Globex", slug="globex")
        await acme.save()
        await globex.save()
        user = User(email="ada@x.io", password_hash=hash_password("correct horse"), name="Ada", is_active=True)
        await user.save()
        for org in (acme, globex):
            await Membership(user_id=user.id, organization_id=org.id, role="editor").save()
    async with context(actor=SYSTEM, org=acme.id):
        parcel = tenants.Parcel(label="acme's")
        await parcel.save()
    ada = Actor(type="user", id=str(user.id), roles=frozenset({"editor"}))

    async with context(actor=ada, org=acme.id) as ctx:  # control: in its own organization it reloads
        ctx.emit("parcel.sent", parcel)
    async with context(actor=ada, org=globex.id) as ctx:  # emitted in Globex with Acme's record
        ctx.emit("parcel.sent", parcel)
    in_acme, in_globex = sorted(await queued(), key=lambda e: e.organization_id == globex.id)
    assert in_globex.inputs == {"payload": {"model": "Parcel", "id": parcel.id}}

    assert await run_pending(queues=EVENTS) == 2
    assert tenants.seen == [(acme.id, parcel.id)]  # only the Acme run reached the handler
    assert (await status_of(in_acme.job_id)).state == "succeeded"
    status = await status_of(in_globex.job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 1, "NotFound")
    assert [s.id for s in await runtime().driver.parked()] == [in_globex.job_id]


async def test_jobs_side_import_failure_is_logged_and_other_handlers_still_run(
    build: Build, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If `_deliver` cannot even import the jobs side, dispatch logs and swallows it, like any handler error."""
    await build()
    ada = await make_user("ada@x.io")
    seen: list[object] = []

    @on("shop.noted")
    async def plain(payload: object) -> None:
        seen.append(payload)

    monkeypatch.setitem(sys.modules, "bast.jobs.events", None)  # the lazy import raises ImportError
    with caplog.at_level(logging.ERROR, logger="bast"):
        assert await announce(ada, "the-secret-label") == "the-secret-label"
    assert seen == [{"label": "the-secret-label"}]
    assert await queued() == []
    assert "Event handler _deliver failed for 'bast.events.queued'" in caplog.text
    assert "the-secret-label" not in caplog.text


async def test_worker_without_the_handler_module_parks_configuration_error(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that never imported the handler's module has no such job: parked "failed", not run."""
    await build()
    ada = await make_user("ada@x.io")
    await announce(ada)
    [envelope] = await queued()
    monkeypatch.delitem(registry, NOTED)

    assert await run_pending(queues=EVENTS) == 1
    assert await audit_entries(via="job") == []
    status = await status_of(envelope.job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 0, "ConfigurationError")  # parked unrun
    assert [s.id for s in await runtime().driver.parked()] == [envelope.job_id]
    assert shop().runs == []


async def test_failing_handler_retries_alone(build: Build, clock: Clock) -> None:
    await build()
    ada = await make_user("ada@x.io")
    shop().controls.failures = 1
    await announce(ada, "pair", event="shop.paired")
    assert sorted(e.name for e in await queued()) == ["event.shop.paired.steady", "event.shop.paired.wobbly"]

    assert await run_pending(queues=EVENTS) == 3  # both, then wobbly's retry (backoff 0: due at once)
    assert [r.job for r in shop().runs] == ["steady", "wobbly", "wobbly"]
    entries = await audit_entries(via="job")
    assert [(e.action, e.outcome) for e in entries] == [
        ("event.shop.paired.steady", "succeeded"),
        ("event.shop.paired.wobbly", "failed"),
        ("event.shop.paired.wobbly", "succeeded"),
    ]


async def test_deactivated_emitter_parks_denied(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    await announce(ada)
    [envelope] = await queued()
    async with context(actor=SYSTEM, org=None):
        user = await User.find(int(ada.id or 0))
        user.is_active = False
        await user.save()

    assert await run_pending(queues=EVENTS) == 1
    status = await status_of(envelope.job_id)
    assert (status.state, status.attempts, status.error) == ("denied", 1, "Unauthenticated")
    assert shop().runs == []
    assert await queued() == []


async def test_handler_in_organization_runs_in_that_organization(build: Build) -> None:
    await build(["database", "auth", "organizations", "audit", "jobs"])
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
        user = User(email="ada@x.io", password_hash=hash_password("correct horse"), name="Ada", is_active=True)
        await user.save()
        await Membership(user_id=user.id, organization_id=org.id, role="editor").save()
    ada = Actor(type="user", id=str(user.id), roles=frozenset({"editor"}))
    await announce(ada, organization_id=org.id)

    [envelope] = await queued()
    assert envelope.organization_id == org.id
    assert envelope.actor == ActorRef(type="user", id=ada.id, organization_id=org.id)
    assert await run_pending(queues=EVENTS) == 1
    [ran] = shop().runs
    assert (ran.actor, ran.organization_id) == (ada, org.id)


async def test_push_failure_is_logged_without_payload(
    build: Build, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build()
    ada = await make_user("ada@x.io")

    async def unreachable(envelope: object) -> bool:
        raise ConnectionError("redis://user:secret@host is down")

    monkeypatch.setattr(runtime(), "enqueue", unreachable)
    with caplog.at_level(logging.DEBUG):
        assert await announce(ada, "the-secret-label") == "the-secret-label"  # the action is unaffected

    # Bast's own records (aiosqlite's DEBUG lines echo the audit row's SQL, which holds the action's inputs).
    logged = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records if r.name.startswith("bast"))
    assert f"Could not queue event handler job {NOTED} (id " in logged
    assert "on queue 'events': ConnectionError" in logged
    assert "the-secret-label" not in logged and "secret@host" not in logged
    [entry] = await audit_entries(action="announce")
    assert entry.outcome == "succeeded"


async def test_event_raised_inside_a_job_is_queued_after_that_job_commits(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    await shop().AnnounceFromJob.dispatch(label="failed run", fail=True, actor=ada)
    assert await run_pending() == 1  # the job fails (no retries) and rolls back: nothing queued
    assert [e.name for e in await queued()] == []

    await shop().AnnounceFromJob.dispatch(label="from a job", actor=ada)
    [job] = await queued()
    assert await run_pending() == 1
    [envelope] = await queued()
    assert envelope.job_id != job.job_id
    assert (envelope.name, envelope.actor) == (NOTED, ActorRef(type="user", id=ada.id, organization_id=None))
    assert await run_pending(queues=EVENTS) == 1
    [ran] = shop().runs
    assert (ran.job, ran.actor, ran.inputs) == ("remember_note", ada, {"payload": {"label": "from a job"}})


async def unencodable(actor: Actor, email: str, depth: int) -> None:
    spec = registry["announce_unencodable"]
    await run_action(spec, {"email": email, "depth": depth}, actor=actor, organization_id=None, via="internal")


async def user_exists(email: str) -> bool:
    async with context(actor=SYSTEM, org=None):
        return await User.where(email=email).first() is not None


@pytest.mark.parametrize("depth", [pytest.param(300, id="300 levels deep"), pytest.param(0, id="infinity")])
async def test_unencodable_payload_fails_the_action_and_queues_nothing(build: Build, depth: int) -> None:
    """Review Focus 2, with jobs: refused at emit, so the action fails and rolls back. 300 levels is past
    MAX_PAYLOAD_DEPTH but within what `json` can encode, and beyond what the job envelope could store."""
    await build()
    ada = await make_user("ada@x.io")
    seen: list[object] = []

    @on("shop.noted")
    async def plain(payload: object) -> None:
        seen.append(payload)

    with pytest.raises(ConfigurationError, match="shop.noted"):
        await unencodable(ada, "kept@x.io", depth)
    assert not await user_exists("kept@x.io")
    assert await queued() == []
    assert seen == []
    [entry] = await audit_entries(action="announce_unencodable")
    assert (entry.outcome, entry.error) == ("failed", "ConfigurationError")


async def test_queued_handler_that_emits_runs_plain_handlers_in_its_job_and_queues_the_next(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    seen: list[object] = []

    @on("shop.noted")
    async def plain(payload: object) -> None:
        seen.append(payload)

    await announce(ada, "passed on", event="shop.relayed")
    [first] = await queued()
    assert first.name == "event.shop.relayed.relay"
    assert seen == []

    assert await run_pending(queues=("relay",)) == 1  # the relay job only: it raises "shop.noted"
    assert seen == [{"label": "passed on"}]  # the plain handler ran after the relay job committed
    [second] = await queued()
    assert (second.name, second.actor) == (NOTED, ActorRef(type="user", id=ada.id, organization_id=None))
    assert second.inputs == {"payload": {"json": {"label": "passed on"}}}

    assert await run_pending(queues=EVENTS) == 1
    assert [(r.job, r.actor) for r in shop().runs] == [("relay", ada), ("remember_note", ada)]
    entries = await audit_entries(via="job")
    assert [(e.action, e.outcome) for e in entries] == [
        ("event.shop.relayed.relay", "succeeded"),
        (NOTED, "succeeded"),
    ]


def _handler_module(module_name: str) -> types.ModuleType:
    """A module defining `async def same(ctx, payload)`, queued on "shop.clash"."""
    module = types.ModuleType(module_name)
    source = "from bast.events import on\n\n@on('shop.clash', queued=True)\nasync def same(ctx, payload):\n    pass\n"
    exec(compile(source, f"<{module_name}>", "exec"), module.__dict__)
    return module


def test_default_job_names_colliding_across_modules_name_the_fix() -> None:
    _handler_module("tests.generated.first")
    with pytest.raises(ConfigurationError, match="job_name=") as refused:
        _handler_module("tests.generated.second")
    assert "event.shop.clash.same" in str(refused.value)
    assert len(queued_handlers("shop.clash")) == 1


async def test_read_only_action_may_raise_an_event_whose_queued_handler_writes(build: Build) -> None:
    """Unlike `Job.dispatch` of a writing job, which a read-only action may not do: the handler's job is
    queued after the commit and writes in its own context."""
    await build()
    ada = await make_user("ada@x.io")
    with pytest.raises(ConfigurationError, match="is read-only: it cannot queue record_run"):
        await run_action(registry["look_up_then_queue"], {"label": "x"}, actor=ada, organization_id=None, via="rest")

    spec = registry["look_up_then_announce"]
    assert not spec.mutates
    await run_action(spec, {"email": "found@x.io"}, actor=ada, organization_id=None, via="rest")
    [envelope] = await queued()
    assert envelope.name == "event.shop.looked_up.save_looked_up"
    assert not await user_exists("found@x.io")

    assert await run_pending(queues=EVENTS) == 1
    assert [(r.job, r.actor) for r in shop().runs] == [("save_looked_up", ada)]
    assert await user_exists("found@x.io")
    [entry] = await audit_entries(via="job")
    assert (entry.action, entry.outcome) == ("event.shop.looked_up.save_looked_up", "succeeded")



# The handler job's inputs are {"payload":{"json":{"label":"..."}}}: 33 bytes plus the label.
_EVENT_WRAPPING = len('{"payload":{"json":{"label":""}}}')


@both_drivers
async def test_an_event_payload_exactly_at_the_cap_is_queued_whole(build: Build) -> None:
    await build(job_payload_max_bytes=1024)
    ada = await make_user("ada@x.io")
    label = "x" * (1024 - _EVENT_WRAPPING)
    assert await announce(ada, label) == label
    [envelope] = await queued()
    assert envelope.inputs == {"payload": {"json": {"label": label}}}


@both_drivers
async def test_an_event_payload_over_the_cap_fails_the_emitting_action(build: Build) -> None:
    await build(job_payload_max_bytes=1024)
    ada = await make_user("ada@x.io")
    label = "x" * (1025 - _EVENT_WRAPPING)
    with pytest.raises(ConfigurationError) as raised:
        await announce(ada, label)
    message = str(raised.value)
    assert "1025 bytes" in message and "JOB_PAYLOAD_MAX_BYTES (1024)" in message and label not in message
    assert await nothing_stored()
    assert await run_pending(queues=EVENTS) == 0
    assert shop().runs == []
    assert [e.outcome for e in await audit_entries(action="announce")] == ["failed"]
    assert await audit_entries(via="job") == []
