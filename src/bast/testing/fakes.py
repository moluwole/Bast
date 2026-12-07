"""Fakes for what an app sends out: mail, queued jobs and stored files.

They read Bast's own in-process stand-ins (the memory mail transport, the memory queue and the local
disk), so what a test asserts on is what the app really did:

    mail = MailFake.for_app(app)
    jobs = JobsFake.for_app(app)
    await SignUp.dispatch(...)
    await jobs.run_all()                  # with `jobs` on, mail is queued: run it
    mail.assert_sent(to="ada@example.com", subject="Welcome")

A failed assertion is an `AssertionError` that lists what was actually sent, queued or stored, so the
failure explains itself. It never prints a message body, or the payload of a queued mail job: both
hold what the message says (a reset token, say).

`test_storage_config(tmp_path, configured)` builds the `disks` an app under test should use in place of
`config/storage.py`: every disk, an S3 one included, becomes a local disk under `tmp_path`.
"""

import asyncio
import os
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.envelope import Envelope
from bast.jobs.runner import run_one
from bast.jobs.runtime import JobsRuntime
from bast.jobs.worker import QueueUnavailable, reserve
from bast.mail.message import Message
from bast.mail.transports.memory import MemoryTransport
from bast.storage.disks import Disks
from bast.storage.local import FILES_DIR, LocalDisk
from bast.storage.paths import RESERVED_SUFFIX

if TYPE_CHECKING:
    from bast.app import Bast
    from bast.jobs.job import Job

__all__ = ["JobsFake", "MailFake", "StorageFake", "test_storage_config"]

_MAIL_JOB: Final = "mail.send"
_SHOWN: Final = 20
"""How many items a failure message lists before saying how many more there are."""


def _listing(lines: Sequence[str]) -> str:
    shown = [f"  {line}" for line in lines[:_SHOWN]]
    if len(lines) > _SHOWN:
        shown.append(f"  ... and {len(lines) - _SHOWN} more")
    return "\n".join(shown)


# --- mail ------------------------------------------------------------------------------------------


class MailFake:
    """The messages the app sent, read from its memory transport (`MAIL_MAILER=memory`). With the `jobs`
    feature on, mail is queued first and is sent only when its job has run: `await jobs.run_all()`."""

    def __init__(self, transport: MemoryTransport) -> None:
        self._transport = transport

    @classmethod
    def for_app(cls, app: "Bast") -> "MailFake":
        """The fake over `app`'s default mailer; ConfigurationError unless the app has `mail` with the memory transport."""
        mailers = get_hooks().mail
        if "mail" not in app.features or mailers is None:
            raise ConfigurationError("This app has no mail: add 'mail' to features in config/app.py")
        transport = mailers.get().transport
        if not isinstance(transport, MemoryTransport):
            raise ConfigurationError(
                f"MailFake needs the memory mail transport, but this app's mailer uses {type(transport).__name__}: "
                "set MAIL_MAILER=memory in tests"
            )
        return cls(transport)

    @property
    def sent(self) -> list[Message]:
        """Every message sent so far, oldest first."""
        return [message for message, _ in self._transport.sent]

    def _matching(self, to: str | None, subject: str | None) -> list[Message]:
        return [
            message
            for message in self.sent
            if (to is None or to.lower() in (a.lower() for a in message.to)) and (subject is None or message.subject == subject)
        ]

    def _sent_listing(self) -> str:
        sent = self.sent
        if not sent:
            return "nothing was sent"
        lines = [f"{n}. to={', '.join(m.to)} subject={m.subject!r}" for n, m in enumerate(sent, 1)]
        return f"{len(sent)} sent:\n{_listing(lines)}"

    def assert_sent(self, *, to: str | None = None, subject: str | None = None, count: int | None = None) -> Message:
        """The last message sent to `to` (one of its recipients) with `subject`, when there is one
        (and exactly `count` of them, when `count` is given); AssertionError listing what was sent otherwise."""
        given = (("to", to), ("subject", subject))
        wanted = ", ".join(f"{name}={value!r}" for name, value in given if value is not None)
        found = self._matching(to, subject)
        if (count is None and not found) or (count is not None and len(found) != count):
            expected = f"exactly {count}" if count is not None else "at least one"
            raise AssertionError(
                f"Expected {expected} message(s) sent ({wanted or 'any'}), found {len(found)}; {self._sent_listing()}"
            )
        return found[-1]

    def assert_nothing_sent(self) -> None:
        """AssertionError, listing the messages, unless nothing was sent."""
        if self.sent:
            raise AssertionError(f"Expected nothing to be sent, but {self._sent_listing()}")

    def last(self, to: str | None = None) -> Message:
        """The last message sent (to `to`, when given); AssertionError listing what was sent when there is none."""
        found = self._matching(to, None)
        if not found:
            who = f" to {to!r}" if to is not None else ""
            raise AssertionError(f"No message was sent{who}; {self._sent_listing()}")
        return found[-1]


# --- jobs ------------------------------------------------------------------------------------------


def _job_name(job: "type[Job] | str") -> str:
    if isinstance(job, str):
        return job
    from bast.actions import spec_for

    return spec_for(job).name


class JobsFake:
    """The jobs waiting in the memory queue (`QUEUE_DRIVER=memory`), and a way to run them."""

    def __init__(self, runtime: JobsRuntime) -> None:
        self._runtime = runtime
        if not isinstance(runtime.driver, MemoryDriver):
            raise ConfigurationError(
                f"JobsFake needs the memory queue, but this app's queue is {type(runtime.driver).__name__}: "
                "set QUEUE_DRIVER=memory in tests"
            )

    @classmethod
    def for_app(cls, app: "Bast") -> "JobsFake":
        """The fake over `app`'s queue; ConfigurationError unless the app has `jobs` on the memory queue."""
        runtime = get_hooks().jobs
        if "jobs" not in app.features or not isinstance(runtime, JobsRuntime):
            raise ConfigurationError("This app has no jobs: add 'jobs' to features in config/app.py")
        return cls(runtime)

    @property
    def _driver(self) -> MemoryDriver:
        driver = self._runtime.driver
        assert isinstance(driver, MemoryDriver)
        return driver

    def queued(self, job: "type[Job] | str | None" = None) -> list[Envelope]:
        """The jobs waiting to run (due or not), oldest first; only `job` (its class or its name) when given."""
        waiting = self._driver.queued()
        if job is None:
            return waiting
        name = _job_name(job)
        return [envelope for envelope in waiting if envelope.name == name]

    @staticmethod
    def _describe(envelope: Envelope) -> str:
        if envelope.name == _MAIL_JOB:  # its inputs are the sealed message
            return f"{envelope.name} on {envelope.queue!r} (payload not shown)"
        shown = repr(envelope.inputs)
        if len(shown) > 80:
            shown = shown[:77] + "..."
        return f"{envelope.name} on {envelope.queue!r} with {shown}"

    def _queue_listing(self) -> str:
        waiting = self.queued()
        if not waiting:
            return "nothing is queued"
        return f"{len(waiting)} queued:\n{_listing([self._describe(e) for e in waiting])}"

    def assert_queued(self, job: "type[Job] | str", **payload_subset: Any) -> Envelope:
        """The last queued run of `job` whose inputs include every `payload_subset` item;
        AssertionError listing what is queued otherwise. A job's payload is shown (except a mail job's).

        A job with secret inputs is matched on the inputs it will run with (its sealed inputs, opened
        with APP_KEY), so a test can assert on the real value of a secret, as JSON (a `SecretStr` as its
        text); the listing shows only the public copy, with "[redacted]" in place of each secret."""
        name = _job_name(job)
        if name == _MAIL_JOB and payload_subset:
            raise ValueError("a mail job's payload is sealed: assert on what was sent (MailFake) instead")

        def matches(envelope: Envelope) -> bool:
            if not payload_subset:
                return True
            inputs = _run_inputs(envelope)
            return all(key in inputs and inputs[key] == value for key, value in payload_subset.items())

        found = [envelope for envelope in self.queued(name) if matches(envelope)]
        if not found:
            wanted = f" with {payload_subset!r}" if payload_subset else ""
            raise AssertionError(f"Expected {name} to be queued{wanted}; {self._queue_listing()}")
        return found[-1]

    def assert_nothing_queued(self) -> None:
        """AssertionError, listing the jobs, unless nothing waits."""
        if self.queued():
            raise AssertionError(f"Expected nothing to be queued, but {self._queue_listing()}")

    async def run_all(self, *, limit: int = 100, raise_failures: bool = True) -> int:
        """Run every due job, those they queue too, on every queue that has one (and `default` and `mail`);
        return how many ran. A job waiting for a delay or a retry backoff is not due and stays queued.
        AssertionError when `limit` jobs have run and another is still due: a job that queues itself
        for ever would otherwise never end.

        A job that fails is never silent: when the queue is drained (or `limit` is hit), AssertionError
        names each job whose last run ended failed or denied, or that is still waiting to be retried,
        with its error class. A job that failed and then succeeded on a retry is not reported.
        `raise_failures=False` leaves them to the test (read them from the job's status)."""
        driver, ran = self._driver, 0
        unsettled: dict[str, str] = {}  # job id -> what its last run ended in, until it succeeds
        while True:
            now = self._runtime.clock()
            queues = sorted({"default", "mail", *(envelope.queue for envelope in driver.queued())})
            if ran >= limit and any(e.queue in queues and e.not_before <= now for e in driver.queued()):
                raise AssertionError(
                    f"run_all reached its limit of {limit} jobs and more are still due: does a job queue itself "
                    f"for ever? (pass a higher limit if not); {self._queue_listing()}"
                    f"{self._failure_note(unsettled, raise_failures)}"
                )
            envelope, unreachable = await reserve(driver, queues, wait=0, failures=0)
            if envelope is None:
                if unreachable:
                    raise QueueUnavailable(f"the queue could not be reached ({ran} jobs ran first)") from None
                if unsettled and raise_failures:
                    raise AssertionError(
                        f"{len(unsettled)} job(s) failed ({ran} ran):\n{_listing(list(unsettled.values()))}\n"
                        "(pass raise_failures=False to run_all to allow this)"
                    )
                return ran
            await run_one(driver, envelope, clock=self._runtime.clock)
            ran += 1
            status = await driver.get_status(envelope.job_id)
            if status is not None and status.state in ("retrying", "failed", "denied"):
                unsettled[envelope.job_id] = (
                    f"{envelope.name} (attempt {envelope.attempt + 1}) {status.state}: {status.error}"
                )
            else:
                unsettled.pop(envelope.job_id, None)

    @staticmethod
    def _failure_note(unsettled: dict[str, str], raise_failures: bool) -> str:
        if not unsettled or not raise_failures:
            return ""
        return f"\nfailed so far:\n{_listing(list(unsettled.values()))}"


def _run_inputs(envelope: Envelope) -> dict[str, Any]:
    """The inputs a queued job runs with: its sealed inputs opened when it has some (its public copy
    when they do not open: the run would park it), else its inputs."""
    if envelope.sealed is None:
        return envelope.inputs
    from bast.jobs.sealed import unseal

    try:
        return unseal(envelope.sealed, name=envelope.name, job_id=envelope.job_id)
    except (ValueError, ConfigurationError):
        return envelope.inputs


# --- storage ---------------------------------------------------------------------------------------


class StorageFake:
    """The files the app stored, on its disks (local disks: see `test_storage_config`). `org` names an
    organization's view of a disk (paths as that organization sees them); without it, the whole disk,
    paths as stored (`org-<id>/...` for an organization's files)."""

    def __init__(self, disks: Disks) -> None:
        self._disks = disks

    @classmethod
    def for_app(cls, app: "Bast") -> "StorageFake":
        """The fake over `app`'s disks; ConfigurationError unless the app has `storage`."""
        disks = get_hooks().storage
        if "storage" not in app.features or disks is None:
            raise ConfigurationError("This app has no storage: add 'storage' to features in config/app.py")
        return cls(disks)

    def _view(self, disk: str | None, org: int | None):  # noqa: ANN202
        view = self._disks.get(disk)
        return view if org is None else view.for_organization(org)

    async def assert_stored(
        self, path: str, *, disk: str | None = None, org: int | None = None, content: bytes | None = None
    ) -> None:
        """A file is stored at `path` (with exactly `content`, when given); AssertionError listing the
        stored files otherwise."""
        view = self._view(disk, org)
        if not await view.exists(path):
            raise AssertionError(f"Expected {path!r} to be stored on {await self._where(disk, org)}")
        if content is not None and (actual := await view.read(path)) != content:
            raise AssertionError(
                f"{path!r} is stored, but its content differs: expected {len(content)} bytes, found {len(actual)} bytes"
            )

    async def assert_missing(self, path: str, *, disk: str | None = None, org: int | None = None) -> None:
        """Nothing is stored at `path`; AssertionError otherwise."""
        if await self._view(disk, org).exists(path):
            raise AssertionError(f"Expected {path!r} not to be stored on {await self._where(disk, org)}")

    async def files(self, *, disk: str | None = None, org: int | None = None) -> list[str]:
        """The paths of every file on the disk (or in the organization's view of it), sorted. Local
        disks only: ConfigurationError for another driver."""
        name = self._disks.get(disk).name
        local: LocalDisk | None = self._disks.local_disks().get(name)
        if local is None:
            raise ConfigurationError(f"Cannot list the files of disk {name!r}: only local disks can be listed (see test_storage_config)")
        root = local._root / FILES_DIR  # pyright: ignore[reportPrivateUsage]
        prefix = "" if org is None else f"org-{self._view(disk, org).organization_id}/"
        return await asyncio.to_thread(_walk, root, prefix)

    async def _where(self, disk: str | None, org: int | None) -> str:
        name = self._disks.get(disk).name
        where = f"disk {name!r}" + ("" if org is None else f", organization {org}")
        try:
            stored = await self.files(disk=disk, org=org)
        except ConfigurationError:
            return f"{where}"
        if not stored:
            return f"{where}, which holds no files"
        return f"{where}, which holds {len(stored)}:\n{_listing(stored)}"


def _walk(root: Path, prefix: str) -> list[str]:
    start = root / prefix.rstrip("/") if prefix else root
    found: list[str] = []
    for directory, _, names in os.walk(start):
        for name in names:
            if name.endswith(RESERVED_SUFFIX):  # a write still in flight
                continue
            found.append((Path(directory) / name).relative_to(start).as_posix())
    return sorted(found)


# --- config ----------------------------------------------------------------------------------------


def test_storage_config(tmp_path: Path, configured: dict[str, dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """The `disks` for an app under test: each disk in `configured` (S3 ones too) is a local disk under
    `tmp_path/storage/<name>`, so tests never reach a bucket. `None` (an app with no
    `config/storage.py`) gives the one disk it would have, `local`. `configured` is not changed."""
    names = list(configured) if configured else ["local"]
    return {name: {"driver": "local", "root": str(tmp_path / "storage" / name)} for name in names}


setattr(test_storage_config, "__test__", False)  # a function named test_*: pytest must not collect it
