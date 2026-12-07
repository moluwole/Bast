"""Jobs and the actions that queue them (tests/jobs/): what each run saw, kept in `runs`.

Its one model, `PinPad`, is there for a job that takes a hidden field (`SetsPin`); `TouchUser` takes the
framework's `User`. The app is built with the `fresh_process` fixture, so a test can evict this module from
`sys.modules` and build a fresh app: importing it again registers its model, policies, actions, jobs and
queued event handlers, with empty `runs` and `controls`.
"""

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, SecretBytes, SecretStr

from bast import Action, Context, Job, Model, policy
from bast import field as model_field
from bast._context import Actor, Via
from bast.auth import User
from bast.errors import InvalidInput, NotFound, NotRetryable, PolicyDenied
from bast.events import on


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
