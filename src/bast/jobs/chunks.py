"""A job's chunked commits (`Context.chunks`, through `JobsRuntime.chunks`).

`async for batch in ctx.chunks(rows, size=500)` hands the job `rows` in lists of `size`. When the
loop asks for the next batch (or ends) after the job handled one, that chunk is committed:

1. the job's transaction is committed (`SessionProvider.commit`; nothing to commit without a
   session provider): everything the job wrote so far, work before the loop included, stays
   committed if the job later fails;
2. the context's `chunks_committed` goes up by one (the attempt's audit entry carries it), at once,
   so a time limit while the events are dispatched still counts the committed chunk; with the
   `cache` feature, the tags its writes touched and its action declares are then invalidated, as
   after the job's own commit (an error or a slow store never fails the chunk; a time limit or a
   shutdown arriving meanwhile is raised once steps 3 and 4 are done, so no later chunk runs);
3. the events emitted so far are dispatched and cleared, outside the job's context, exactly as after
   the job's own commit: a job queued inside the chunk is queued now, and a handler that dispatches
   a job, sends mail or writes does so on its own, never inside the job's next chunk;
4. the job's status is written, fenced on the delivery: `checkpoint` and `done` = the rows committed
   in total, with the checkpoint's seal (`seal_checkpoint`), `total` = `len(rows)` when `rows` is
   sized, else the total the status already has (one the job reported with `ctx.progress`, or None).
   If the write is refused, another worker now holds the job: the loop raises `DeliveryLost` rather
   than race it.

Events go before the checkpoint: a worker that dies between them runs the chunk again on the retry
(its queued jobs twice) rather than losing them. The one exception: a job cancelled, or past its time limit, waits for
a chunk's events `AFTER_COMMIT_GRACE` seconds at most, then writes the checkpoint while they finish on their own; a
process that stops before they do loses them, as it would after the job's own commit. A job left with `break` leaves that batch to the
job's own final commit, and does not count it as a chunk; an error in the body rolls back only the
chunk not yet committed.

A retry (and `jobs:retry` of a parked job) resumes: the loop skips the `checkpoint` rows already
committed, by index for a sequence (no copy, no walk over the skipped rows) and by advancing any other
iterable (which reads the skipped rows again). So the job must give the same rows in the same order
on every attempt.

Rows that keep a checkpoint of their own (`Resumable`: a keyset over ids, which rows deleted between
attempts cannot shift) are not counted: the checkpoint stored is their `position` after the last batch
committed, a retry reads them from `resume(checkpoint)`, `done` counts the rows committed over every
attempt, and `total` is theirs.

The checkpoint lives in the job's status, beside the queue, unsigned like the rest of it; so it is
sealed (`seal_checkpoint`: HMAC with a key derived from APP_KEY for it alone, over the job id, its
enqueue time and the checkpoint, all taken from the job's signed envelope, so a seal cannot be moved to
another job or to a later enqueue of the same id). A status whose `id` is not the job's has no checkpoint. With APP_KEY set, a checkpoint whose seal is missing or made with no configured key
(APP_KEY, APP_KEY_NEXT, APP_KEY_PREVIOUS) is not used: the loop starts from the first row, and logs a
warning naming the job only. Without APP_KEY nothing is sealed, and the checkpoint is used as stored,
the same trust as unsigned envelopes. Either way only a whole number (not a bool) of 0 or more is used,
capped at `len(rows)` when the rows are sized; anything else starts from the first row.

Refused (ConfigurationError): a `size` that is not a positive int (a bool included); a loop
anywhere but a running job's own context (the very context the pipeline opened for it, held for the
run in a private ContextVar: not a `bast.context()` opened inside the job, whatever its `via` or any
attribute set on it); asking for a batch while another context is current (a
`bast.context()` the job opened around the loop, or around one `anext`: the rows saved would go to
that context, not the one the loop commits, and a retry would skip them); and a second loop in one
attempt (a checkpoint is one offset into one sequence of rows).
"""

import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator, Sequence, Sized
from dataclasses import replace
from itertools import islice
from typing import Final, Protocol, runtime_checkable

from bast._context import (
    Context,
    Held,
    apply_search_changes,
    current_context,
    finish,
    invalidate_committed,
    job_context,
    outside_context,
)
from bast.errors import ConfigurationError, MissingContextError
from bast.events import dispatch
from bast.hooks import get_hooks
from bast.jobs.envelope import Envelope, JobStatus
from bast.jobs.runtime import _Running  # pyright: ignore[reportPrivateUsage]
from bast.keys import candidate_keys, derived_key
from bast.subscriptions import committed

logger = logging.getLogger("bast.jobs")

_SEAL_LABEL: Final = b"bast.jobs.checkpoint"


def seal_checkpoint(envelope: Envelope, checkpoint: object) -> str | None:
    """The seal stored beside the job's `checkpoint`: HMAC-SHA256, with a key derived from APP_KEY for
    this purpose alone, over `[job_id, enqueued_at, checkpoint]` (canonical JSON) taken from the job's
    signed envelope, never from its stored status. So a seal holds for this enqueue of this job only:
    not for another job, nor for a later enqueue reusing the id. None without APP_KEY."""
    key = derived_key(_SEAL_LABEL)
    return None if key is None else _seal(envelope, checkpoint, key)


def _seal(envelope: Envelope, checkpoint: object, key: bytes) -> str:
    message = json.dumps([envelope.job_id, envelope.enqueued_at, checkpoint], separators=(",", ":")).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _sealed(envelope: Envelope, status: JobStatus) -> bool:
    """Whether the status's checkpoint carries `envelope`'s seal made with any configured key (APP_KEY,
    APP_KEY_NEXT, an APP_KEY_PREVIOUS entry); always true without APP_KEY (nothing is sealed then)."""
    candidates = candidate_keys(_SEAL_LABEL)
    if not candidates:
        return True
    seal = status.checkpoint_seal
    if not isinstance(seal, str):
        return False
    try:
        return any(hmac.compare_digest(seal, _seal(envelope, status.checkpoint, key)) for key in candidates)
    except (TypeError, ValueError):  # a value JSON cannot encode, or a seal that is not ASCII
        return False


def resume_at(envelope: Envelope, status: JobStatus, total: int | None) -> int:
    """Where the loop of the job `envelope` resumes, from its stored `status`: the `checkpoint` when the
    status is this job's (its `id` is the envelope's), the checkpoint carries this enqueue's seal (see
    `seal_checkpoint`), and it is a whole number, not a bool, of 0 or more, at most `total` when the rows
    are sized. Else 0, logged as a warning that names the job from its envelope only (never a value read
    from the queue's status)."""
    checkpoint = status.checkpoint
    if checkpoint is None:
        return 0
    usable = isinstance(checkpoint, int) and not isinstance(checkpoint, bool) and checkpoint >= 0  # pyright: ignore[reportUnnecessaryIsInstance]
    if status.id != envelope.job_id or not usable or not _sealed(envelope, status):
        logger.warning(
            "Job %s (id %s): its stored checkpoint is not one this app wrote; the loop starts from the first row",
            envelope.name, envelope.job_id,
        )  # fmt: skip
        return 0
    return checkpoint if total is None else min(checkpoint, total)


@runtime_checkable
class Resumable[T](Protocol):
    """Rows that resume from a checkpoint of their own, a whole number of 0 or more they define (the last id
    handed out, say), rather than from a count of rows: `ctx.chunks` stores `position` once a batch commits, and
    a retry reads the rows from `resume(checkpoint)` (0 on a first attempt, or when no checkpoint is usable).
    Iterating them is `resume(0)`."""

    @property
    def position(self) -> int:
        """Where the rows stand: after the last row handed out."""
        ...

    @property
    def total(self) -> int | None:
        """How many rows there are in all, if known (the status's `total`)."""
        ...

    def resume(self, checkpoint: int) -> AsyncIterator[T]:
        """The rows after `checkpoint`."""
        ...

    def __aiter__(self) -> AsyncIterator[T]: ...


class DeliveryLost(Exception):
    """The running job was delivered again to another worker while this one ran it (it ran past its
    time limit plus the visibility margin), found when its chunked loop could not write its
    checkpoint. The run stops here; its attempt is audited "failed" with this error, and the settle
    that follows changes nothing (it is fenced on the delivery too)."""


def open_loop[T](
    ctx: Context, running: _Running, rows: Iterable[T] | AsyncIterable[T], size: int
) -> AsyncIterator[list[T]]:
    """The chunked loop over `rows` for the running job `running`, in `ctx`;
    `ctx.chunks_committed` becomes 0. ConfigurationError, and no loop, if `size` is not a positive
    int, `ctx` is not the job's own context, or a loop has already started in this attempt."""
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(f"chunks needs a size that is a positive whole number, not {size!r}")
    if job_context() is not ctx:
        raise ConfigurationError("chunks is only available inside a running job, in the job's own context")
    _check_current(ctx)
    if ctx.chunks_committed is not None:
        raise ConfigurationError(
            "a job runs one chunks loop per attempt: its checkpoint is one offset into one set of rows"
        )
    ctx.chunks_committed = 0
    return _Loop(ctx, running, rows, size)


def _check_current(ctx: Context) -> None:
    """ConfigurationError unless `ctx` is the current context: with a context the job opened current,
    the rows it saves would not be the ones the loop commits, and a retry would skip them."""
    try:
        current = current_context()
    except MissingContextError:
        current = None
    if current is not ctx:
        raise ConfigurationError(
            "chunks runs only while the job's own context is current: a context the job opened is current here"
        )


class _Loop[T]:
    """One chunked loop over `rows` for the running job `running`, in `ctx`."""

    def __init__(
        self,
        ctx: Context,
        running: _Running,
        rows: Iterable[T] | AsyncIterable[T],
        size: int,
    ) -> None:
        self._ctx = ctx
        self._running = running
        self._envelope = running.envelope
        self._rows = rows
        self._size = size
        self._total = len(rows) if isinstance(rows, Sized) else None
        self._resumable: Resumable[T] | None = rows if isinstance(rows, Resumable) else None
        self._sync: Iterator[T] | None = None
        self._async: AsyncIterator[T] | None = None
        self._started = False
        self._committed_rows = 0
        self._handed = 0
        """Rows of the batch the job holds, not committed yet."""

    def __aiter__(self) -> AsyncIterator[list[T]]:
        return self

    async def __anext__(self) -> list[T]:
        _check_current(self._ctx)
        if self._handed:
            await self._commit()
        if not self._started:
            await self._start()
        batch = await self._take(self._size)
        if not batch:
            raise StopAsyncIteration
        self._handed = len(batch)
        return batch

    async def _start(self) -> None:
        """Skip the rows an earlier attempt committed (the stored status's `checkpoint`)."""
        self._started = True
        # The status the worker stored for this delivery as the run began: it carries any checkpoint.
        status = self._running.status
        skip = resume_at(self._envelope, status, self._total)
        if self._resumable is not None:  # its own checkpoint: no rows to skip
            done = status.done if skip and isinstance(status.done, int) else 0
            self._committed_rows = done
            self._async = aiter(self._resumable.resume(skip))
            return
        self._committed_rows = skip
        rows = self._rows
        if isinstance(rows, AsyncIterable):
            self._async = aiter(rows)
            for _ in range(skip):  # advanced, not kept
                try:
                    await anext(self._async)
                except StopAsyncIteration:
                    break
        elif isinstance(rows, Sequence):
            # An index walk: no copy of the rows, and no walk over the ones skipped.
            self._sync = iter(rows) if skip == 0 else (rows[i] for i in range(skip, len(rows)))
        else:
            self._sync = iter(rows)
            for _ in islice(self._sync, skip):
                pass

    async def _take(self, count: int) -> list[T]:
        if self._sync is not None:
            return list(islice(self._sync, count))
        assert self._async is not None
        taken: list[T] = []
        while len(taken) < count:
            try:
                taken.append(await anext(self._async))
            except StopAsyncIteration:
                break
        return taken

    async def _commit(self) -> None:
        """Commit the batch the job handled, dispatch its events, count it, and record the checkpoint."""
        ctx = self._ctx
        provider = get_hooks().session
        held: Held | None = None
        if provider is not None and ctx.has_session:
            held = await provider.commit(ctx)
        # Counted as soon as it is committed: a time limit while its events are dispatched still counts it.
        ctx.chunks_committed = (ctx.chunks_committed or 0) + 1
        # Never fails: the chunk is committed whatever the search backend does.
        held = await finish(apply_search_changes(ctx), held, what="A search index update")
        # Never raises: the chunk is committed whatever the cache does. A time limit or a shutdown arriving
        # meanwhile is held until the chunk's events and checkpoint are out, then raised (see the end).
        held = await invalidate_committed(ctx, held)
        events = list(ctx.pending_events)
        with outside_context():  # as after the job's own commit: a handler never runs in the job's context
            held = await finish(dispatch(events), held, what=f"Dispatching the events of a chunk of {ctx.label}")
        # In place: the pipeline holds this list for the job's final dispatch.
        del ctx.pending_events[: len(events)]
        committed(ctx)  # this chunk's changes went out: the next chunk may publish the same record, in a new batch
        self._committed_rows += self._handed
        self._handed = 0
        running = self._running
        # Written from the status this worker last stored, under the lock progress writes take, and
        # kept on the running job once stored: the worker settles the job from it.
        async with running.lock:
            total = running.status.total if self._total is None else self._total
            checkpoint = self._committed_rows
            if self._resumable is not None:
                checkpoint = self._resumable.position
                total = self._resumable.total if self._resumable.total is not None else total
            written = replace(
                running.status,
                state="running",
                done=self._committed_rows,
                total=total,
                checkpoint=checkpoint,
                checkpoint_seal=seal_checkpoint(self._envelope, checkpoint),
            )
            if not await running.driver.update_status(self._envelope, written):
                raise DeliveryLost(
                    f"job {self._envelope.name} (id {self._envelope.job_id}) is now run by another worker"
                )
            running.status = written
        if held is not None:  # the job's time limit (asyncio.timeout makes it its TimeoutError) or a shutdown
            raise held.error

