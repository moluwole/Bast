"""A job's chunked commits (`Context.chunks`, through `JobsRuntime.chunks`).

`async for batch in ctx.chunks(rows, size=500)` hands the job `rows` in lists of `size`. When the
loop asks for the next batch (or ends) after the job handled one, that chunk is committed:

1. the job's transaction is committed (`SessionProvider.commit`; nothing to commit without a
   session provider): everything the job wrote so far, work before the loop included, stays
   committed if the job later fails;
2. the events emitted so far are dispatched and cleared, outside the job's context, exactly as after
   the job's own commit: a job queued inside the chunk is queued now, and a handler that dispatches
   a job, sends mail or writes does so on its own, never inside the job's next chunk;
3. the context's `chunks_committed` goes up by one (the attempt's audit entry carries it);
4. the job's status is written, fenced on the delivery: `checkpoint` and `done` = the rows committed
   in total, `total` = `len(rows)` when `rows` is sized, else the total the status already has (one
   the job reported with `ctx.progress`, or None). If the write is refused, another worker now holds
   the job: the loop raises `DeliveryLost` rather than race it.

Events go before the checkpoint: a worker that dies between them runs the chunk again on the retry
(its queued jobs twice) rather than losing them. A job left with `break` leaves that batch to the
job's own final commit, and does not count it as a chunk; an error in the body rolls back only the
chunk not yet committed.

A retry (and `jobs:retry` of a parked job) resumes: the loop skips the `checkpoint` rows already
committed, slicing a sequence and advancing any other iterable. So the job must give the same rows
in the same order on every attempt.

Refused (ConfigurationError): a `size` that is not a positive int (a bool included), a loop
anywhere but a running job's own context (the one the pipeline opened for it: not a `bast.context()`
opened inside the job, whatever its `via`), and a second loop in one attempt (a checkpoint is one
offset into one sequence of rows).
"""

from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator, Sequence, Sized
from dataclasses import replace
from itertools import islice

from bast._context import Context, outside_context
from bast.errors import ConfigurationError
from bast.events import dispatch
from bast.hooks import get_hooks
from bast.jobs.drivers import QueueDriver
from bast.jobs.envelope import Envelope
from bast.jobs.runtime import status_of


class DeliveryLost(Exception):
    """The running job was delivered again to another worker while this one ran it (it ran past its
    time limit plus the visibility margin), found when its chunked loop could not write its
    checkpoint. The run stops here; its attempt is audited "failed" with this error, and the settle
    that follows changes nothing (it is fenced on the delivery too)."""


def open_loop[T](
    ctx: Context, driver: QueueDriver, envelope: Envelope, rows: Iterable[T] | AsyncIterable[T], size: int
) -> AsyncIterator[list[T]]:
    """The chunked loop over `rows` for the running job `envelope` (taken from `driver`), in `ctx`;
    `ctx.chunks_committed` becomes 0. ConfigurationError, and no loop, if `size` is not a positive
    int, `ctx` is not the job's own context, or a loop has already started in this attempt."""
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError(f"chunks needs a size that is a positive whole number, not {size!r}")
    if not ctx.job_run:
        raise ConfigurationError("chunks is only available inside a running job, in the job's own context")
    if ctx.chunks_committed is not None:
        raise ConfigurationError(
            "a job runs one chunks loop per attempt: its checkpoint is one offset into one set of rows"
        )
    ctx.chunks_committed = 0
    return _Loop(ctx, driver, envelope, rows, size)


class _Loop[T]:
    """One chunked loop over `rows` for the job `envelope`, running in `ctx`."""

    def __init__(
        self,
        ctx: Context,
        driver: QueueDriver,
        envelope: Envelope,
        rows: Iterable[T] | AsyncIterable[T],
        size: int,
    ) -> None:
        self._ctx = ctx
        self._driver = driver
        self._envelope = envelope
        self._rows = rows
        self._size = size
        self._total = len(rows) if isinstance(rows, Sized) else None
        self._sync: Iterator[T] | None = None
        self._async: AsyncIterator[T] | None = None
        self._started = False
        self._committed_rows = 0
        self._handed = 0
        """Rows of the batch the job holds, not committed yet."""

    def __aiter__(self) -> AsyncIterator[list[T]]:
        return self

    async def __anext__(self) -> list[T]:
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
        status = await status_of(self._driver, self._envelope)
        skip = status.checkpoint or 0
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
            self._sync = iter(rows[skip:])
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
        if provider is not None and ctx.has_session:
            await provider.commit(ctx)
        events = list(ctx.pending_events)
        with outside_context():  # as after the job's own commit: a handler never runs in the job's context
            await dispatch(events)
        # In place: the pipeline holds this list for the job's final dispatch.
        del ctx.pending_events[: len(events)]
        ctx.chunks_committed = (ctx.chunks_committed or 0) + 1
        self._committed_rows += self._handed
        self._handed = 0
        status = await status_of(self._driver, self._envelope)
        total = status.total if self._total is None else self._total
        written = replace(status, state="running", done=self._committed_rows, total=total, checkpoint=self._committed_rows)
        if not await self._driver.update_status(self._envelope, written):
            raise DeliveryLost(f"job {self._envelope.name} (id {self._envelope.job_id}) is now run by another worker")

