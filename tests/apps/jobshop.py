"""Jobs and the actions that queue them (tests/jobs/): what each run saw, kept in `runs`.

Its one model, `PinPad`, is there for a job that takes a hidden field (`SetsPin`); `TouchUser` takes the
framework's `User`. The app is built with the `fresh_process` fixture, so a test can evict this module from
`sys.modules` and build a fresh app: importing it again registers its model, policies, actions, jobs and
queued event handlers, with empty `runs` and `controls`.
"""

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, SecretBytes, SecretStr

from bast import Action, Context, Job, Model, policy
from bast import field as model_field
from bast._context import Actor, Via, context
from bast.auth import User
from bast.errors import ConfigurationError, InvalidInput, NotFound, NotRetryable, PolicyDenied
from bast.events import on
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.runtime import runtime


@dataclass(frozen=True)
class Run:
    job: str
    actor: Actor
    organization_id: int | None
    via: Via
    inputs: dict[str, Any]


@dataclass
class Controls:
    failures: int = 0
    """How many more runs of `Flaky` (or `FlakySecret`) fail."""
    reached: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    fail_at_row: int | None = None
    """The row the next `ChunkedImport` run fails on (once: cleared as it fails)."""
    source_fails_at: int | None = None
    """The row a `ChunkedImport` generator of rows raises on instead of giving it (once: cleared as it raises)."""
    sleep_at_row: int | None = None
    """The row a `ChunkedImport` run stops at for a minute (once: cleared as it sleeps), past its time limit."""
    resumed_from: list[int] = field(default_factory=lambda: list[int]())
    """The checkpoint each `ChunkedImport` run of resumable rows ("odd") started from."""


runs: list[Run] = []
controls = Controls()


@policy("jobs.record")
def _editors(actor: Actor, record: Any | None) -> bool:
    return actor.has_role("editor")


@policy("jobs.anyone")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True



class RecordRun(Job):
    """Record who ran it."""

    policy = "jobs.record"

    async def handle(self, ctx: Context, label: str) -> None:
        runs.append(Run("record_run", ctx.actor, ctx.organization_id, ctx.via, {"label": label}))


class SlowOk(Job):
    """Run for about a second, then succeed."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context) -> None:
        await asyncio.sleep(1)


class Hang(Job):
    """Run far longer than any test waits."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context) -> None:
        await asyncio.sleep(120)


class RecordElsewhere(Job):
    """Record who ran it, from another queue."""

    policy = "jobs.anyone"
    queue = "other"

    async def handle(self, ctx: Context, label: str) -> None:
        runs.append(Run("record_elsewhere", ctx.actor, ctx.organization_id, ctx.via, {"label": label}))


class TouchUser(Job):
    """Record the user it was given."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context, user: User) -> None:
        runs.append(Run("touch_user", ctx.actor, ctx.organization_id, ctx.via, {"user": user.id}))


class Flaky(Job):
    """Fail while `controls.failures` is above zero."""

    policy = "jobs.anyone"
    retries = 3
    backoff = 5.0

    async def handle(self, ctx: Context) -> None:
        runs.append(Run("flaky", ctx.actor, ctx.organization_id, ctx.via, {}))
        if controls.failures > 0:
            controls.failures -= 1
            raise RuntimeError("the secret detail of a failure")


class AlwaysFails(Job):
    """Always fail."""

    policy = "jobs.anyone"
    retries = 2
    backoff = 0

    async def handle(self, ctx: Context) -> None:
        runs.append(Run("always_fails", ctx.actor, ctx.organization_id, ctx.via, {}))
        raise RuntimeError("the secret detail of a failure")


class RefusesInAGroup(Job):
    """A TaskGroup child refuses, so an exception group leaves the job: with NotFound (`not_found`),
    InvalidInput (`invalid`), InvalidInput inside nested groups (`nested`), PolicyDenied (`denied`), two
    refusals (`several`), or an error that is not a refusal (`plain`)."""

    policy = "jobs.anyone"
    retries = 2
    backoff = 0

    async def handle(self, ctx: Context, shape: str) -> None:
        runs.append(Run("refuses_in_a_group", ctx.actor, ctx.organization_id, ctx.via, {"shape": shape}))

        async def child() -> None:
            if shape == "not_found":
                raise NotFound("gone")
            if shape == "invalid":
                raise InvalidInput("wrong")
            if shape == "nested":
                raise ExceptionGroup("inner", [ExceptionGroup("innermost", [InvalidInput("wrong")])])
            if shape == "plain":
                raise RuntimeError("not a refusal")
            if shape == "denied":
                raise PolicyDenied("not allowed")
            raise ExceptionGroup("several", [NotFound("gone"), InvalidInput("wrong")])

        async with asyncio.TaskGroup() as group:
            group.create_task(child())


class Refused(Exception, NotRetryable):
    """An error that retrying cannot fix."""


class RefusedForGood(Job):
    """Fail with an error that is `NotRetryable`, though retries are allowed."""

    policy = "jobs.anyone"
    retries = 5
    backoff = 0

    async def handle(self, ctx: Context) -> None:
        runs.append(Run("refused_for_good", ctx.actor, ctx.organization_id, ctx.via, {}))
        raise Refused("the secret detail of a refusal")


class Slow(Job):
    """Take longer than its time limit."""

    policy = "jobs.anyone"
    retries = 1
    backoff = 0
    timeout = 0.05

    async def handle(self, ctx: Context) -> None:
        runs.append(Run("slow", ctx.actor, ctx.organization_id, ctx.via, {}))
        await asyncio.sleep(5)


class ImportRows(Job):
    """Report progress, then wait to be released."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context) -> None:
        await ctx.progress(4000, 20000, "rows")
        controls.reached.set()
        await controls.release.wait()


def _numbers(count: int) -> Iterator[int]:
    for row in range(1, count + 1):
        if row == controls.source_fails_at:
            controls.source_fails_at = None
            raise RuntimeError(f"row {row} could not be read")
        yield row


async def _numbers_async(count: int) -> AsyncIterator[int]:
    for row in range(1, count + 1):
        yield row


class _OddRows:
    """The rows 1, 3, 5, ... (`count` of them), resuming from a checkpoint of their own: the last row handed out
    (`position`), not how many rows were handed out."""

    def __init__(self, count: int) -> None:
        self.total: int | None = count
        self.position = 0
        self._count = count

    def __aiter__(self) -> AsyncIterator[int]:
        return self.resume(0)

    async def resume(self, checkpoint: int) -> AsyncIterator[int]:
        controls.resumed_from.append(checkpoint)
        for row in range(1, 2 * self._count, 2):
            if row > checkpoint:
                self.position = row
                yield row


class ChunkedImport(Job):
    """Save a user for each of rows 1..`count` in a `ctx.chunks` loop of `size` rows a chunk, the rows
    given as a list (`source` "list"), a generator ("generator"), an async generator ("async"), or resumable
rows of their own checkpoint ("odd": the rows 1, 3, 5, ... resuming after the last one committed).

    Each batch is recorded in `runs` with the labels of the `RecordRun` jobs waiting in the in-process
    queue as it starts; with `queue_jobs`, each batch then queues a `RecordRun` labelled "chunk N";
    with `announce`, each batch emits "shop.chunk_started" (`chunk_started` dispatches a `RecordRun`
    for it); with `total`, it reports progress 0 of `count` before the loop. It fails (RuntimeError) on
    row `controls.fail_at_row`, once, and stops for a minute at `controls.sleep_at_row`, once (its
    time limit is 2 s); with `stop_after`, it leaves the loop (`break`) after that many batches; with
    `save` False, it saves nothing (for an app without a database); with `token` (a secret input, sealed
    in the queue), each batch records the value it reached `handle` with."""

    policy = "jobs.anyone"
    retries = 2
    backoff = 5.0
    timeout = 2.0

    async def handle(
        self,
        ctx: Context,
        count: int = 5,
        size: int = 2,
        source: str = "list",
        queue_jobs: bool = False,
        stop_after: int | None = None,
        announce: bool = False,
        total: bool = False,
        save: bool = True,
        token: SecretStr | None = None,
    ) -> None:
        if total:
            await ctx.progress(0, count)
        rows: Iterable[int] | AsyncIterable[int]
        if source == "generator":
            rows = _numbers(count)
        elif source == "async":
            rows = _numbers_async(count)
        elif source == "odd":
            rows = _OddRows(count)
        else:
            rows = list(range(1, count + 1))
        batches = 0
        async for batch in ctx.chunks(rows, size=size):
            batches += 1
            driver = runtime().driver
            waiting = driver.queued() if isinstance(driver, MemoryDriver) else []
            seen = [e.inputs["label"] for e in waiting if e.name == "record_run"]
            seen_by: dict[str, Any] = {"batch": batch, "queued": seen}
            if token is not None:
                seen_by["token"] = token.get_secret_value()
            runs.append(Run("chunked_import", ctx.actor, ctx.organization_id, ctx.via, seen_by))
            if queue_jobs:
                await RecordRun.dispatch(label=f"chunk {batches}")
            if announce:
                ctx.emit("shop.chunk_started", {"chunk": batches})
            for row in batch:
                if row == controls.fail_at_row:
                    controls.fail_at_row = None
                    raise RuntimeError(f"row {row} could not be imported")
                if row == controls.sleep_at_row:
                    controls.sleep_at_row = None
                    await asyncio.sleep(60)
                if not save:
                    continue
                await User(email=f"row{row}@example.com", password_hash="x", name=f"Row {row}", is_active=True).save()
            if batches == stop_after:
                break


@on("shop.chunk_started")
async def chunk_started(payload: Any) -> None:
    """Queue a `RecordRun` labelled "handler, chunk N" (a plain after-commit handler)."""
    await RecordRun.dispatch(label=f"handler, chunk {payload['chunk']}")


class ChunkedReader(Job):
    """Read the users once per batch of rows 1..`count`, in a job declared read-only."""

    policy = "jobs.anyone"
    mutates = False

    async def handle(self, ctx: Context, count: int = 5) -> None:
        async for batch in ctx.chunks(list(range(1, count + 1)), size=2):
            users = await User.query().get()
            runs.append(Run("chunked_reader", ctx.actor, ctx.organization_id, ctx.via, {"batch": batch, "users": len(users)}))


class ChunkedProgress(Job):
    """Loop over rows 1..5 in batches of 2 while reporting progress of its own: before the loop, in a
    task it starts in each batch (racing that batch's commit), and after the loop."""

    policy = "jobs.anyone"
    mutates = False

    async def handle(self, ctx: Context) -> None:
        await ctx.progress(0, 10, "starting")
        tasks: list[asyncio.Task[None]] = []
        async for batch in ctx.chunks([1, 2, 3, 4, 5], size=2):
            tasks.append(asyncio.create_task(ctx.progress(batch[-1], 10, f"batch {batch[0]}")))
        await asyncio.gather(*tasks)
        await ctx.progress(7, 10, "finished")


class ChunksInAnotherContext(Job):
    """Save rows 1..5 while a context the job opened is current: around the whole loop (`where`
    "around"), or only while asking for the second batch ("between")."""

    policy = "jobs.anyone"
    retries = 0

    async def handle(self, ctx: Context, where: str) -> None:
        async def save(batch: list[int]) -> None:
            for row in batch:
                await User(email=f"row{row}@example.com", password_hash="x", name=f"Row {row}", is_active=True).save()

        if where == "around":
            async with context(actor=ctx.actor, org=None):
                async for batch in ctx.chunks([1, 2, 3, 4, 5], size=2):
                    await save(batch)
            return
        loop = aiter(ctx.chunks([1, 2, 3, 4, 5], size=2))
        await save(await anext(loop))
        async with context(actor=ctx.actor, org=None):
            await save(await anext(loop))


class ChunkRefusals(Job):
    """Ask `ctx.chunks` for what it refuses: sizes 0, -1, True and 1.5, a loop in a context opened
    inside the job (as "internal", as "job", and as "job" with marker attributes set on it), and a
    second loop after a first; record each refusal in `runs`."""

    policy = "jobs.anyone"
    retries = 0

    async def handle(self, ctx: Context) -> None:
        refused: list[str] = []
        sizes: tuple[Any, ...] = (0, -1, True, 1.5)
        for size in sizes:
            try:
                ctx.chunks([1], size=size)
            except ConfigurationError:
                refused.append(repr(size))
        async with context(actor=ctx.actor, org=None) as inner:
            try:
                inner.chunks([1])
            except ConfigurationError:
                refused.append("nested context")
        async with context(actor=ctx.actor, org=None, via="job") as inner:
            try:
                inner.chunks([1])
            except ConfigurationError:
                refused.append("nested job context")
        async with context(actor=ctx.actor, org=None, via="job") as inner:
            for name in ("job_run", "own_job", "is_job"):  # whatever marker app code might set
                setattr(inner, name, True)
            try:
                inner.chunks([1])
            except ConfigurationError:
                refused.append("marked nested context")
        async for _ in ctx.chunks([1, 2], size=1):
            pass
        try:
            ctx.chunks([3])
        except ConfigurationError:
            refused.append("second loop")
        runs.append(Run("chunk_refusals", ctx.actor, ctx.organization_id, ctx.via, {"refused": refused}))


class ReadOnlyWriter(Job):
    """Declare that it only reads, then try to write."""

    policy = "jobs.anyone"
    mutates = False

    async def handle(self, ctx: Context, email: str) -> None:
        runs.append(Run("read_only_writer", ctx.actor, ctx.organization_id, ctx.via, {"email": email}))
        await User(email=email, password_hash="x", name="Nobody", is_active=True).save()


class NeedsOrganizations(Job):
    """Record who ran it, in an app with organizations only."""

    policy = "jobs.anyone"
    requires = ("organizations",)

    async def handle(self, ctx: Context, label: str) -> None:
        runs.append(Run("needs_organizations", ctx.actor, ctx.organization_id, ctx.via, {"label": label}))


class LookUpThenQueue(Action):
    """Only read, then queue `RecordRun` (which writes) or `ReadOnlyWriter` (declared read-only)."""

    policy = "authenticated"
    mutates = False

    async def handle(self, ctx: Context, label: str, read_only_job: bool = False) -> str:
        if read_only_job:
            return await ReadOnlyWriter.dispatch(email=label)
        return await RecordRun.dispatch(label=label)


class PlaceOrder(Action):
    """Queue a `RecordRun`, then fail if asked to."""

    policy = "authenticated"

    async def handle(self, ctx: Context, label: str, fail: bool = False) -> str:
        job_id = await RecordRun.dispatch(label=label)
        if fail:
            raise RuntimeError("the order could not be placed")
        return job_id


class ScheduledTick(Job):
    """Record a scheduled run."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context, label: str = "tick") -> None:
        runs.append(Run("scheduled_tick", ctx.actor, ctx.organization_id, ctx.via, {"label": label}))


class StoreNote(Job):
    """Write a note to the default disk (with the `storage` feature): where it lands shows the scoping."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context, label: str = "note") -> None:
        from bast.storage import disk

        await disk().put(f"notes/{label}.txt", label.encode())


class PinPad(Model):
    """A model with a write-only hidden field, for `SetsPin`."""

    label: str
    pin: str = model_field(hidden=True, read_only=False)

    class Meta:
        global_model = True


if TYPE_CHECKING:  # generated at runtime: the type checker sees a plain pydantic model
    PinPadInput = BaseModel
else:
    PinPadInput = PinPad.input_model()


class UsesApiKey(Job):
    """Record the API key it was given (a SecretStr input)."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context, api_key: SecretStr, label: str) -> None:
        runs.append(
            Run("uses_api_key", ctx.actor, ctx.organization_id, ctx.via, {"api_key": api_key.get_secret_value(), "label": label})
        )


class UsesToken(Job):
    """Record the token it was given (a SecretBytes input)."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context, token: SecretBytes) -> None:
        runs.append(Run("uses_token", ctx.actor, ctx.organization_id, ctx.via, {"token": token.get_secret_value()}))


class UsesKeyMap(Job):
    """Record the keys it was given by id (SecretStr values under int keys)."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context, by_id: dict[int, SecretStr]) -> None:
        keys = {number: key.get_secret_value() for number, key in by_id.items()}
        runs.append(Run("uses_key_map", ctx.actor, ctx.organization_id, ctx.via, {"by_id": keys}))


class UsesKeySet(Job):
    """Record the keys it was given as a set (SecretStr in a frozenset)."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context, group: frozenset[SecretStr]) -> None:
        keys = sorted(key.get_secret_value() for key in group)
        runs.append(Run("uses_key_set", ctx.actor, ctx.organization_id, ctx.via, {"group": keys}))


class SetsPin(Job):
    """Record the pin it was given (a hidden field of a model input)."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context, pad: PinPadInput) -> None:
        pin: str = getattr(pad, "pin")
        runs.append(Run("sets_pin", ctx.actor, ctx.organization_id, ctx.via, {"pin": pin}))


class FlakySecret(Job):
    """Fail while `controls.failures` is above zero, then record the SecretStr it was given."""

    policy = "jobs.anyone"
    retries = 3
    backoff = 5.0

    async def handle(self, ctx: Context, api_key: SecretStr) -> None:
        if controls.failures > 0:
            controls.failures -= 1
            raise RuntimeError("a failure before the key is used")
        runs.append(Run("flaky_secret", ctx.actor, ctx.organization_id, ctx.via, {"api_key": api_key.get_secret_value()}))


class AlwaysFailsWithSecret(Job):
    """Always fail, holding a SecretStr input."""

    policy = "jobs.anyone"
    retries = 0
    backoff = 0

    async def handle(self, ctx: Context, api_key: SecretStr) -> None:
        raise RuntimeError("failed")


# --- queued event handlers (tests/jobs/test_durable_events.py) ----------------------------------


@on("shop.noted", queued=True)
async def remember_note(ctx: Context, payload: Any) -> None:
    runs.append(Run("remember_note", ctx.actor, ctx.organization_id, ctx.via, {"payload": payload}))


@on("shop.user_touched", queued=True)
async def remember_user(ctx: Context, payload: User) -> None:
    runs.append(Run("remember_user", ctx.actor, ctx.organization_id, ctx.via, {"user": payload.id}))


@on("shop.paired", queued=True, backoff=0)
async def steady(ctx: Context, payload: Any) -> None:
    runs.append(Run("steady", ctx.actor, ctx.organization_id, ctx.via, {"payload": payload}))


@on("shop.paired", queued=True, backoff=0)
async def wobbly(ctx: Context, payload: Any) -> None:
    """Fail while `controls.failures` is above zero."""
    runs.append(Run("wobbly", ctx.actor, ctx.organization_id, ctx.via, {"payload": payload}))
    if controls.failures > 0:
        controls.failures -= 1
        raise RuntimeError("the secret detail of a failure")


class Announce(Action):
    """Raise `event` (one of the shop's queued events) with `{"label": label}`, then fail if asked to."""

    policy = "authenticated"

    async def handle(self, ctx: Context, label: str, event: str = "shop.noted", fail: bool = False) -> str:
        ctx.emit(event, {"label": label})
        if fail:
            raise RuntimeError("the announcement could not be made")
        return label


class AnnounceUser(Action):
    """Raise "shop.user_touched" with the user `user_id`."""

    policy = "authenticated"

    async def handle(self, ctx: Context, user_id: int) -> int:
        ctx.emit("shop.user_touched", await User.find_or_fail(user_id))
        return user_id


class AnnounceFromJob(Job):
    """Raise "shop.noted" from inside a job, then fail if asked to."""

    policy = "jobs.anyone"
    retries = 0

    async def handle(self, ctx: Context, label: str, fail: bool = False) -> None:
        ctx.emit("shop.noted", {"label": label})
        if fail:
            raise RuntimeError("the job could not finish")


@on("shop.relayed", queued=True, queue="relay")
async def relay(ctx: Context, payload: Any) -> None:
    """Raise "shop.noted" with the same payload, from inside this handler's own job."""
    runs.append(Run("relay", ctx.actor, ctx.organization_id, ctx.via, {"payload": payload}))
    ctx.emit("shop.noted", payload)


class AnnounceUnencodable(Action):
    """Save the user `email`, then raise "shop.noted" with a payload a queued handler cannot carry:
    nested `depth` lists deep, or infinity when `depth` is 0."""

    policy = "authenticated"

    async def handle(self, ctx: Context, email: str, depth: int = 0) -> None:
        await User(email=email, password_hash="x", name="Kept?", is_active=True).save()
        payload: Any = float("inf") if depth == 0 else 1
        for _ in range(depth):
            payload = [payload]
        ctx.emit("shop.noted", payload)


@on("shop.looked_up", queued=True)
async def save_looked_up(ctx: Context, payload: Any) -> None:
    """Write: save a user with the payload's email."""
    runs.append(Run("save_looked_up", ctx.actor, ctx.organization_id, ctx.via, {"payload": payload}))
    await User(email=payload["email"], password_hash="x", name="Looked up", is_active=True).save()


class LookUpThenAnnounce(Action):
    """Only read, then raise "shop.looked_up" (whose queued handler writes) with `{"email": email}`."""

    policy = "authenticated"
    mutates = False

    async def handle(self, ctx: Context, email: str) -> str:
        ctx.emit("shop.looked_up", {"email": email})
        return email


class Tally(Model):
    """A model that opted into every change, for the capture tests that need a job (tests/jobs/test_chunks.py)."""

    note: str = model_field(max_length=40)

    class Meta:
        expose = ["list", "get"]
        subscriptions = True


@policy("tallies.list")
@policy("tallies.get")
def _tally_access(actor: Actor, record: Any | None) -> bool:
    return True


class TouchTally(Job):
    """Save a `Tally`, then change and save it once in each of the `count` chunks of a `ctx.chunks` loop."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context, count: int = 4) -> None:
        tally = Tally(note="new")
        await tally.save()
        async for batch in ctx.chunks(list(range(count)), size=2):
            tally.note = f"batch {batch[0]}"
            await tally.save()
