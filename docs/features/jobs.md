# Jobs

The `jobs` feature gives you **background work**. A `Job` is an action that is queued instead of run,
and a worker runs it later, outside the request. You get `Job.dispatch`, retries with backoff, a time
limit, progress reporting, a job status you can read over REST and GraphQL, and the `panther worker`,
`panther jobs:failed` and `panther jobs:retry` commands. Recurring jobs (`config/schedule.py` and
`panther scheduler`) have their own page: [Scheduling](scheduling.md).

Use a job for anything slow or fragile that a request should not wait for: importing a file, sending
many messages, calling a provider that may be down. A job is stored, retried and delivered at least
once; an [event handler](events.md) is not.

## Turning it on

```python
# config/app.py
features = ["database", "auth", "jobs"]
```

Needs: nothing in `features` (add `database` if a job takes a record, and `auth` if jobs are
queued by signed-in users). With `QUEUE_DRIVER=redis` (the default) it needs `REDIS_URL` and
`pip install "Bast[jobs]"`. With `QUEUE_DRIVER=memory` it needs neither: the queue lives in one
process, which suits tests and scripts ([below](#tests-and-scripts)).

```sh
export QUEUE_DRIVER=redis
export REDIS_URL=redis://localhost:6379/0
```

Redis 7 (or Valkey 7 or 8), a single server: not a cluster. Without `REDIS_URL`, start-up stops with
`'jobs' needs REDIS_URL (or QUEUE_DRIVER=memory): set it in the environment or .env`.

## A basic example

The shop imports customers in the background. The job:

```python title="examples/shop/actions.py"
--8<-- "examples/shop/actions.py:jobs-import-customers"
```

and an ordinary action that checks the input and the policy, queues the job and answers at once with
its id:

```python title="examples/shop/actions.py"
--8<-- "examples/shop/actions.py:jobs-queue-import"
```

Start the app and a worker, queue an import, then ask for its status:

=== "REST"

    ```sh
    panther run                 # the app
    panther worker              # in a second terminal, same environment

    curl -s localhost:8000/api/customers/import -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
      -H 'content-type: application/json' \
      -d '{"customers": [{"name": "Ada", "email": "ada@example.com"}]}'
    # {"job_id": "jgV5kzFGRye3akBMyVMy7w"}

    curl -s localhost:8000/api/jobs/status -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
      -H 'content-type: application/json' -d '{"job_id": "jgV5kzFGRye3akBMyVMy7w"}'
    ```

=== "GraphQL"

    ```graphql
    mutation { queueCustomerImport(customers: [{name: "Ada", email: "ada@example.com"}]) }
    ```

    ```graphql
    { jobStatus(jobId: "jgV5kzFGRye3akBMyVMy7w") { id name state attempts done total note error createdAt finishedAt } }
    ```

The worker prints one line when the job finishes: `import_customers jgV5kzFGRye3akBMyVMy7w succeeded attempts=1`.
With `QUEUE_DRIVER=memory` and no worker, the status of a queued job comes back as
`{"id": "...", "name": "import_customers", "state": "queued", "attempts": 0, "done": null, "total": null, "note": null, "error": null, "created_at": "...", "finished_at": null}`,
over REST. Over GraphQL it is the same values under camelCase names (`createdAt`, `finishedAt`). The `succeeded` line above
is the one the shop's README shows for a worker on Redis.

## A job

A job is written like any other action: a docstring, a `policy`, and `handle(self, ctx, ...)` with
typed inputs (see the example above). Its policy applies and every attempt writes an audit entry
(the door is `job`). No door serves it: the only way in is `dispatch`.

| Attribute | Default | Meaning |
|---|---|---|
| `queue` | `"default"` | the queue it waits in |
| `retries` | `3` | how many times a failed run is tried again |
| `backoff` | `5.0` | seconds before the first retry; retry *n* waits `backoff * 2**(n-1)`, at most an hour |
| `timeout` | `300.0` | seconds a run may take; then it is cancelled and counts as failed (`TimeoutError`) |
| `payload_max_bytes` | `None` | the largest its inputs may be, for this job only; `None` uses `JOB_PAYLOAD_MAX_BYTES` (see [the size cap](#the-size-cap-on-inputs)) |

`delay` and `actor` are `dispatch`'s own arguments, so a job cannot take inputs with those names
(Bast refuses the class with `ImportCustomers.handle cannot take delay: dispatch() uses those
names`).

## Queueing a job

```python
job_id = await ImportCustomers.dispatch(customers=rows)            # as soon as a worker is free
job_id = await ImportCustomers.dispatch(customers=rows, delay=60)  # not before 60 seconds from now
```

`dispatch` returns the job's id. What happens depends on where you call it:

- **Inside an action** (or `bast.context()`): the inputs are checked now (`InvalidInput`, nothing
  queued) and so is the job's policy, for the caller (`PolicyDenied`, nothing queued). The job
  runs as that same actor, in that same organization, and is queued only after the action
  commits: if the action rolls back, the job never existed. A read-only action (`mutates = False`)
  cannot queue a job that writes: `dispatch` raises `ConfigurationError: lookup_customer is
  read-only: it cannot queue import_customers, which mutates`, nothing is queued, and the action
  is audited `failed` like any refused write. It may queue a job that is itself `mutates = False`.
- **Outside any context** (a script): the job is queued at once and runs as a system actor named
  `dispatch`, in no organization, or as the `actor=` you pass. Its policy is checked when it runs.
- **From an event**: a handler registered with `@on(name, queued=True)` is queued as its own job,
  as the user who raised the event. See [durable handlers](events.md#durable-handlers).
- **In an event handler**: handlers run with no context, so a job dispatched there is "outside any
  context": it runs as the system actor `dispatch`, which holds every role, in no organization,
  not as the user whose action raised the event. If the job should act for that user, wrap the
  dispatch in `bast.context(actor=...)` in the handler, or pass `actor=`.

`delay` must be a finite number of seconds, 0 or more (anything else is `InvalidInput`).
`dispatch(actor=...)` inside a context is a `ConfigurationError` (`dispatch(actor=...) is only for
dispatching outside a context`).

### The size cap on inputs

A job's inputs are stored whole in the queue while it waits, and every attempt reads them again to audit them (the audit
log keeps only [a limited part](audit.md#large-values) of a large one).
So `dispatch` and `queue_as` refuse inputs larger than `JOB_PAYLOAD_MAX_BYTES`, **1 MiB (1,048,576
bytes) by default**. Inputs are measured once, after validation, as compact JSON in UTF-8 bytes (so
`"é"` counts as two). Past the cap, `dispatch` raises
`ConfigurationError: import_customers cannot be queued: its inputs are 2097164 bytes as JSON, over JOB_PAYLOAD_MAX_BYTES (1048576). Store large data elsewhere (a record, a file) and pass its id`.
The message gives the sizes, never the inputs. Nothing is queued, and inside an action the action
fails and rolls back like on any other error. Exactly at the cap is fine.

A job with [secret inputs](#secret-inputs) is measured with its secrets revealed, as the job receives
them. Its envelope holds the public copy and an encrypted copy of the full inputs, so it takes about
twice the measured size or more in the queue.

Pass an id instead of the data: save the rows (a record, or a file on a [storage](storage.md) disk)
and give the job its id. To let one job take more (or less) without changing the setting for every
job, set `payload_max_bytes` on that job:

```python
class ImportCustomers(Job):
    """Import customers from a pasted list."""

    policy = "customers.import"
    payload_max_bytes = 8 * 1024 * 1024  # this job only
```

Queued [mail](mail.md) has its own cap (32 MiB), not this setting: its attachments are already capped
at 10 MiB when you call `send`. A [queued event handler](events.md#the-payload)'s payload is held to
this setting when `ctx.emit` runs, so an event too large fails the emitting action, which rolls back;
its job, queued after the commit, is not checked again.

If Redis cannot be reached at the moment a committed action tries to queue its job, the failure is
logged (`Could not queue job NAME (id ID) on queue 'default': ConnectionError`) and the job is
lost. The action has already committed.

## Running jobs

```sh
panther worker                          # serves the "default" and "mail" queues, 4 jobs at once
panther worker --queue emails --queue default --concurrency 8
```

With no `--queue` a worker serves `default` and `mail` (the queue of the [`mail`](mail.md) feature); `--queue`
can be repeated (earlier queues are served first) and replaces both; `--concurrency` is 1 to 256 (default
4). The worker prints `Worker serving default, mail (concurrency 4)` to stderr, then one line per
finished job on stdout:

```text
import_customers 7rQ2xk0V3m9uYb1HcPzE_A succeeded attempts=1
```

`SIGTERM` or `SIGINT` stops it: it stops taking jobs and waits for the running ones. A second
signal quits at once. If Redis cannot be reached at start, it stops with `Could not reach Redis:
ConnectionError (details withheld: they may contain the Redis URL)`. If Redis goes away while it
is running, it logs the error by class name and keeps trying.

Run as many workers as you like, on as many hosts as you like: a job is handed to one worker at a
time. A job handed to a worker that dies or hangs is handed out again once its `timeout` plus
`JOB_VISIBILITY_MARGIN` has passed.

<a id="slow-event-handlers"></a>
**Slow event handlers need a larger margin.** A job's time limit covers its `handle`, not the event handlers that run after
it, and Bast puts no limit on those when nobody cancels the job. If the handlers are still running once the margin has
passed, another worker runs the job again. Set `JOB_VISIBILITY_MARGIN` above the time your slowest handlers take together,
or let the handler queue a job of its own.

On SQL Server, when the time limit cuts off the rollback of an error that has
[work for after it](database.md#refusals-that-leave-work-behind), Bast does not wait for that rollback to end. The work
may then wait a moment for a row that is still locked, and is audited as failed when its own 5 seconds end first.

Before each run, the worker looks the actor up again. If the user was deleted, deactivated or has
left the organization, the job does not run.

## What becomes of a job

| Outcome | State | Retried? |
|---|---|---|
| it returns | `succeeded` | |
| it raises an error (a timeout too) | `retrying`, then `failed` once the retries are used | yes, with backoff |
| its policy refuses the actor, or the actor is gone | `denied` | no |
| its inputs no longer validate, or a record it names is gone | `failed` | no |
| it catches a [database refusal](../reference/errors.md#after-a-refusal-the-context-is-finished) and goes on | `retrying`, then `failed` (`TransactionRolledBack`); nothing since its last committed chunk is stored | yes, with backoff |
| it hits a configuration error (for example a job that is `mutates = False` writes), or the actor cannot be looked up in this app | `failed` (`ConfigurationError`) | no: retrying cannot fix configuration |
| a feature it `requires` is off in the worker's app | `failed` (`ConfigurationError`), never run; audited as the system actor `jobs` | no: retrying cannot fix configuration |
| its signature is missing or wrong | `failed` (`EnvelopeRejected`) | no, and it is never run |

A job that is `failed` or `denied` is **parked**: set aside, not run again. List the parked jobs
and queue one again once the cause is fixed:

```sh
panther jobs:failed [--limit N]     # ID NAME STATE ERROR ATTEMPTS FINISHED, or "No parked jobs"
panther jobs:retry JOB_ID           # "Queued JOB_ID again with its attempts reset"
```

`jobs:retry` of an id that is not parked says `No parked job with that id`. An id that starts with `-`
(about 1 in 64 do) is passed as it is, with no `--` needed. Both commands read the
Redis queue, so they refuse `QUEUE_DRIVER=memory`.

The `ERROR` is always the class name (`TimeoutError`, `PolicyDenied`), never the message, since a
message can hold anything the job saw.

## Progress and status

Inside a job, `await ctx.progress(done, total=None, note=None)` records how far it has got.
Anywhere else it raises `ConfigurationError: progress is only available inside a running job`.

Anyone who may read a job can ask for its status with its id:

=== "REST"

    ```sh
    curl -s localhost:8000/api/jobs/status -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
      -H 'content-type: application/json' -d '{"job_id": "7rQ2xk0V3m9uYb1HcPzE_A"}'
    ```

=== "GraphQL"

    ```graphql
    { jobStatus(jobId: "7rQ2xk0V3m9uYb1HcPzE_A") { id name state attempts done total note error createdAt finishedAt } }
    ```

```json
{"id": "7rQ2xk0V3m9uYb1HcPzE_A", "name": "import_customers", "state": "running", "attempts": 1,
 "done": 40, "total": 100, "note": "imported Grace", "error": null,
 "created_at": "2026-12-03T10:00:00Z", "finished_at": null}
```

`state` is `queued`, `running`, `retrying`, `succeeded`, `failed` or `denied`. The status never
shows the job's inputs, its queue or who queued it. Over GraphQL `jobStatus` is the object type
`JobStatusOut`: select the fields you want (`createdAt` for `created_at`).

Who may read it:

- **without `auth`**: anyone who holds the job id;
- **with `auth`**: the actor that queued it (same type, id and organization), unless a system or
  anonymous actor queued it;
- **with `organizations`**: also an owner or admin of the job's organization (policy `jobs.view`).
  `jobs.view` is built in and cannot be overridden by your own policies.

Every refusal, an unknown id and an expired status all answer the same `not_found` (`{"error":
{"code":"not_found","message":"Not found",...}}`), so nobody learns which ids exist. A finished
status can be read for `JOB_STATUS_RETENTION` seconds.

## Chunked commits

A job runs in one transaction, like any action. For a long job that is a problem: an import that fails
at row 19,000 of 20,000 rolls all of it back, and the retry starts again from row 1. `ctx.chunks`
commits the job's work a chunk at a time instead, and a retry resumes after the last chunk that
committed:

```python title="actions.py"
from bast import Context, Job

from models import Customer, PendingCustomer  # PendingCustomer: your own model of uploaded rows


class ImportPendingCustomers(Job):
    """Create a customer for each pending row of an upload, committing every 500."""

    policy = "customers.import"
    timeout = 3600  # the whole attempt, every chunk of it

    async def handle(self, ctx: Context, upload_id: int) -> None:
        rows = await PendingCustomer.where(upload_id=upload_id).order_by("id").get()
        async for batch in ctx.chunks(rows, size=500):
            for row in batch:
                await Customer(name=row.name, email=row.email).save()
```

`ctx.chunks(rows, size=500)` hands the job `rows` in lists of `size` (500 by default). `rows` can be a
list or any other iterable, a generator, or an async iterable. When the loop asks for the next batch,
or ends, the batch the job just handled is **committed as a chunk**, in this order:

1. The job's transaction commits: everything the job wrote so far stays written if the job fails later.
   Work done before the loop commits with the first chunk.
2. The events the job emitted so far are dispatched, outside the job's context, exactly as after the
   job's own commit. A job queued inside the chunk is queued now, not when the job ends, and a handler
   that sends mail sends it now.
3. The job's status records the chunk: `done` is the number of rows committed, and `total` is
   `len(rows)` when `rows` has a size (a list does; a generator does not). Without a size, `total`
   stays whatever the status already had, such as a total you reported with `ctx.progress` before the
   loop, or `null`.

With the [`search`](search.md) feature on a backend that keeps its own index (`memory`), each chunk's search
changes reach that index as the chunk commits; a chunk that rolls back sends none.

An error in the loop body rolls back only the chunk not yet committed, and the job is retried as
usual. The retry **resumes**: the loop skips the rows already committed, so the job must give the
**same rows in the same order** on every attempt. A list (any sequence) resumes at once, by index,
without copying it; a generator or an async iterable reads the skipped rows again to get past them.
For a very large source, pass a sequence (a list of ids, say) or read it in keyset pages, rather than a
generator over every row. Read them in a fixed order, as `order_by("id")` does above, and do not read rows that the job
itself changes (such as "customers not yet imported"), or the retry skips the wrong ones.
`panther jobs:retry` of a parked job resumes too.

**Rows that resume themselves.** Rows that know where they stand can keep their own checkpoint instead of a
count of rows: implement `bast.jobs.Resumable`, with a `position` (a whole number of 0 or more, such as the last
id handed out), a `total` (or `None`), and `resume(checkpoint)`, which gives the rows after a checkpoint. Iterating
them is `resume(0)`. The loop then stores `position` as each chunk commits, and a retry starts at
`resume(checkpoint)`: it neither reads the committed rows again nor counts them, so rows deleted between attempts
shift nothing. A keyset read over ids is the usual case: [search's reindex](search.md) reads its records this way.
`done` still counts the rows committed, over every attempt, and `total` is the rows' own.

```python
import asyncio
from collections.abc import AsyncIterator

from bast.jobs import Resumable


class EvenIds:
    """The ids 2, 4, ... up to `last`, resuming after the last one handed out."""

    def __init__(self, last: int) -> None:
        self.last = last
        self.position = 0
        self.total: int | None = last // 2

    def __aiter__(self) -> AsyncIterator[int]:
        return self.resume(0)

    async def resume(self, checkpoint: int) -> AsyncIterator[int]:
        for record_id in range(checkpoint + 1, self.last + 1):
            if record_id % 2 == 0:
                self.position = record_id
                yield record_id


async def main() -> None:
    rows = EvenIds(10)
    assert isinstance(rows, Resumable)
    assert [record_id async for record_id in rows.resume(6)] == [8, 10]  # what a retry after 6 reads


asyncio.run(main())
```

The loop writes `done` itself, and its `done` counts committed rows only, so you do not need
`ctx.progress` inside it. If you call it there, that is your own report: it holds until the next chunk
commits, it stays in the status after a failed attempt until the retry's first chunk commits, and its
`total` and the loop's overwrite each other.

**Sizing chunks.** Each chunk costs one database commit and two round trips to the queue (reading and
writing the status), plus dispatching its events. Make a chunk at least about 100 ms of work, or a few
hundred cheap rows; the default of 500 suits most imports.

The checkpoint is kept in the job's status beside the queue, sealed with a key derived from `APP_KEY`.
The seal covers the job's id and the time it was queued, both taken from its signed envelope, so it
holds for that one job only: a checkpoint someone wrote to the queue without the key, or copied from
another job or from an earlier job with the same id, is not used. The loop then starts from the first
row and logs a warning with the job's name and id. Without `APP_KEY` the checkpoint is used as stored.

Leaving the loop with `break` leaves the batch in hand to the job's own commit at the end: it is not
counted as a chunk, and a retry does not skip it. The job's audit entry (one per attempt, as for any
job) has the number of chunks committed in that attempt in its `chunks` column ([audit](audit.md#how-it-works)).

What a chunk does not change:

- **A chunk is at least once.** Events are dispatched before the checkpoint (where a retry resumes)
  is written, so a worker that dies between a chunk's commit and its checkpoint does that chunk again
  on the retry, and queues that chunk's jobs again. Write the loop body so a repeated chunk is safe, as
  for any job.
- **A cancelled chunk waits 5 seconds for its events.** When the job is cancelled or reaches its time limit, handlers that
  take longer finish on their own, and the retry goes on after that chunk. If the process stops before they finish, those
  events are lost: see [cancelled during the commit](database.md#cancelled-during-the-commit).
- **The time limit covers the whole attempt.** Set `timeout` long enough for every chunk: resuming is
  for failures, not a way to split a job across time limits.
- **One loop per attempt, in the job itself.** `ctx.chunks` works only in the running job's own
  context, only while that context is the current one, and only once per attempt. Anywhere else it
  raises `ConfigurationError`: called on a `bast.context()` the job opens itself (whatever its `via`),
  and asked for a batch while such a context is open, around the loop or around one step of it, since
  the rows saved there would not be the ones the loop commits.
- **Another worker took the job.** If the job ran past its time limit plus `JOB_VISIBILITY_MARGIN`,
  another worker may already hold it. The loop finds that out when it records a chunk, and raises
  `bast.jobs.DeliveryLost` rather than race the other worker. The chunk it had committed stays
  committed, the attempt is audited `failed` with the error `DeliveryLost`, and nothing else changes:
  the other worker carries on with the job.

## Tests and scripts

With `QUEUE_DRIVER=memory` the queue lives in the process that dispatches, and nothing runs until
you say so:

```python
from bast.jobs import run_pending

await ImportCustomers.dispatch(customers=rows)
ran = await run_pending()          # runs every due job of the "default" queue, returns how many
```

`run_pending` runs only the queues you give it, and by default that is `("default",)`. It does **not**
run the `mail` queue, so with `mail` and `jobs` both on, a message queued by `bast.mail.send` waits
until you ask for it:

```python
ran = await run_pending(queues=("default", "mail"))
```

For example, with one job on `default` and one message queued by `send`, `run_pending()` returned
`1` (the job) and a second `run_pending(queues=("default", "mail"))` returned `1` (the mail). A job
queued with a `delay`, or waiting out a retry's backoff, is not due until its time comes, so
`run_pending` leaves it. `run_pending` raises `QueueUnavailable` when the queue keeps failing,
rather than answering "0 jobs" for a queue it could not reach. It needs the `jobs` feature and the
app built; with `QUEUE_DRIVER=redis` it works too, but a worker is the usual way.

In a pytest suite, use `bast.testing`'s `JobsFake` instead: it runs every queue, the jobs those jobs
queue too, and fails the test when a job ends failed or denied. See
[Testing jobs, mail and storage](../testing/jobs-mail-storage.md#jobs).

## Secret inputs

A job can take a secret: a password to set, a token to pass on. Bast keeps it out of the queue in clear.

A job input is a secret when it is:

- a hidden field of the job's own models (`field(hidden=True)`, see [models](../models.md)), or
- a `SecretStr`, `SecretBytes` or `Secret[...]` from `pydantic`, wherever it sits: a parameter or
  field typed that way (directly, in a list or dict, or through a `type` alias), or a secret object
  passed in an untyped place such as a `dict[str, Any]`.

A plain `str` is stored in clear, whatever it is called. Type a secret parameter as `SecretStr`.
A secret whose value is `None` (an optional secret left out) is no secret: nothing is redacted or
encrypted, and no `APP_KEY` is needed for it.

```python
from bast import Context, Job
from pydantic import SecretStr


class SetApiToken(Job):
    """Store a customer's API token."""

    policy = "customers.update"  # your own policy: register one that fits your app

    async def handle(self, ctx: Context, customer_id: int, token: SecretStr) -> None:
        value = token.get_secret_value()  # the real token, not "**********"
        ...
```

`handle` receives the real value. (Before this was fixed, a `SecretStr` input reached the job as
`"**********"`.)

What is stored:

- `inputs` holds `"[redacted]"` in place of each secret, where it sits: a list of two `SecretStr`
  shows as `["[redacted]", "[redacted]"]`, and a plain field never shows as `"[redacted]"` because a
  secret elsewhere shares its name. A hidden field is redacted where its model sits, under whatever
  dict key or list it is passed in. A plain field that shares a hidden field's name (a `pin` in
  another model, or a key of a `dict[str, str]`) is stored as it is, with one exception: a job's own
  parameter named like a hidden field of its resource or record model is redacted. A model's fields
  passed as a plain dict in an untyped field (`Any`, `dict[str, Any]`) are not that model, so they are
  stored as given: type the field with the model.
- The full inputs are encrypted with AES-256-GCM into the envelope's `sealed` field, with a key
  derived from `APP_KEY`. The ciphertext is tied to the job's name and id, so it does not open in
  another job. `sealed` is signed with the rest of the envelope.
- Only the worker runs a job with it. `panther jobs:reseal`, `key:reseal` and `key:status` open it too, to
  check or re-encrypt it, and never print it.
- A job with no secret is stored exactly as before, with no `sealed` field.

Rules to know:

- **`APP_KEY` is required.** Without a usable one, queuing a job with a secret input raises
  `ConfigurationError` and nothing is queued. A schedule entry whose inputs carry a secret is
  refused when the app starts.
- **Some shapes cannot be queued.** `dispatch` refuses them with `InvalidInput`, for example a set
  of secrets, a secret used as a dict key, or `SecretBytes` that are not UTF-8 text. A dict with
  integer, `bool`, `datetime` or `bytes` keys works; one with tuple keys does not, because a tuple
  key does not read back from JSON. A secret (a hidden field's value included) whose text is also
  the value of a plain input is refused too: the stored copy would show it in clear.
  In an untyped place, a container Bast cannot walk item by item (a generator, an enum member whose
  value is or holds a model or a secret) is refused whatever it holds; pass a list, dict or tuple, or
  type the field. A set or enum member of plain values (text, numbers, UTF-8 bytes, dates and
  times, `Decimal`, `UUID`, `Path`, IP addresses) is not refused for that. A value JSON cannot hold
  in an untyped place (a `PurePath` that is not a `Path`, bytes that are not UTF-8 text) is refused
  (`InvalidInput`: "an input in this shape cannot be queued"). But in an untyped place beside a
  secret, a set or an enum member is refused anyway, because it reads back from JSON as a list or its
  value, not as itself; type the field (`set[str]`, `Colour`).
- **A secret below a serializer of your own is refused.** A `SecretStr`, `SecretBytes` or
  `Secret[...]`, or a model with a hidden field, under a `field_serializer`, a `PlainSerializer`, a
  `WrapSerializer` or a `model_serializer` (on the field, or on a model or container around it) may
  be dumped as plain text, reordered or renamed, where Bast can no longer tell where the secret
  is. `dispatch` refuses such a job with `InvalidInput` naming the field, even when the serializer
  only applies to JSON; so do the schedule check at start-up and `panther jobs:reseal`. Take the
  secret in a field without one, and reveal it in `handle`. A secret or a hidden-field model passed
  in an untyped place below such a serializer is refused too (`InvalidInput`: "a secret input in
  this shape cannot be queued", without naming the field).
- **If the worker cannot open the sealed inputs**, the job is parked `failed` with the error
  `InvalidInput`, and never runs. This happens when the signature is valid but no configured key
  opens the text, for example after the key that sealed it was dropped. Fix the key, then run
  `panther jobs:retry`. Changing `sealed` in the queue breaks the signature instead: the job is
  parked as `EnvelopeRejected`.
- **Audit entries** show `"[redacted]"` for a secret input, `SecretStr` included
  ([audit](audit.md)).
- **Status** (REST and GraphQL), `panther jobs:failed` and the logs never show inputs.
- **In tests**, `JobsFake.queued()` returns the stored envelopes, with `"[redacted]"` in place of
  each secret. `JobsFake.assert_queued` matches on the inputs the job will run with, so you can
  assert on a secret's real value, as JSON (a `SecretStr` as its text). See
  [testing jobs](../testing/jobs-mail-storage.md).
- **A secret passed in an untyped place** (a `SecretStr` in a `dict[str, Any]`) is protected at
  rest, but once the worker opens it, it is plain text there. `panther jobs:reseal` cannot show that
  such a job's inputs match its review, so it refuses it. Type secrets as `SecretStr` instead.
- **Rotating `APP_KEY`.** `panther key:status` counts sealed inputs that need an old key, and
  `panther key:reseal` encrypts them again with the current one. After a leak,
  `panther jobs:reseal` asks once for the old key. See
  [the commands](../cli/commands.md#jobsreseal).

A secret that a job writes to its own logs, or that appears in a traceback, is not hidden by this.

## Signed jobs, and rotating `APP_KEY`

With `APP_KEY` set, every queued job is signed (HMAC-SHA256, with a key derived from `APP_KEY`), and
the worker refuses a job whose signature is missing or wrong. Someone who can write to your Redis
but does not hold `APP_KEY` cannot change who a job runs as or what it is given. They can still
copy a job they have seen and queue it again (there is no nonce or expiry), and it runs again as
the same actor, as long as that actor is still valid.

**Rotating `APP_KEY` does not have to touch the jobs in the queue.** Only `APP_KEY` signs a job. The
worker also accepts a signature from `APP_KEY_NEXT` or from a key in `APP_KEY_PREVIOUS`, so a planned
rotation leaves every waiting job running. A job that is retried or queued again is signed with the
current key. `panther key:reseal` does the same for every waiting or parked job at once, so you can
remove the old key without waiting for delayed jobs. `panther key:status` counts what still needs it.
See [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).

A job signed with a key that is not listed is refused and parked as `EnvelopeRejected`. That is what
happens after a leak, where the leaked key is deliberately not kept. `jobs:retry` will not queue such
a job, because anyone who held the leaked key could have written it. Review it with
`panther jobs:reseal JOB_ID`, which shows what the job claims and re-signs it only when you confirm.

Without `APP_KEY` (no `auth`), jobs are not signed and only system and anonymous actors exist.
**Anyone who can write to your Redis can then queue any job by hand and have it run as a system
actor, which holds every role** (the worker rebuilds a stored `system` actor without any check).
Keep that Redis private, or set `APP_KEY`. Job statuses are never signed, with or without it: they
tell `job_status` who may read a status, so write access to Redis already means reading every job
and its inputs.

## Retries, redelivery and time limits

A job is run at most `retries` + 1 times. A run that raises an ordinary error or times out is retried with backoff (a refused policy, a
missing record, invalid input or a configuration error parks it at once, as the table above says);
a worker that dies or hangs without settling the job gets it delivered again after its time limit
plus `JOB_VISIBILITY_MARGIN`, and that counts too: past the limit the job is parked as `failed`
with the error `AttemptsExhausted`, without running (see `panther jobs:failed`), and audited once:
a worker that hung on it and wakes after another worker parked it writes nothing. A failing run is
logged with its traceback at ERROR on the `bast.jobs` logger (the traceback can hold values, as
in the REST log; the job's inputs are never logged by Bast itself). A job parked as `failed` without a retry has an ERROR
line too, with the class of its error alone. With [error reporting](../deployment/error-reporting.md) on, a job
sends one event, when it is parked as `failed`; an attempt that will be retried sends none.

Delivery is at least once, so write jobs that can safely run twice. In particular, when a job
reaches its time limit while its transaction is committing, and the database does not say within 5 seconds how the commit
ended, the attempt is audited as `unknown` and the job is retried. The retry may repeat work that was saved. When
the database confirms the commit that ends the job, the job succeeded and is not run again. A limit that ends during a
chunk's commit still ends the attempt: the chunk is counted, and the retry goes on after it. See
[cancelled during the commit](database.md#cancelled-during-the-commit).

To fail a job at once instead of retrying (a file that will never be there, a format you cannot
read), raise an error that is `NotRetryable`: `class Unreadable(Exception, NotRetryable)` from
`bast.errors`. The job is parked as `failed` with no retries. The same holds for `NotFound` and
`InvalidInput`.

## Advanced use

- **Several queues.** Set `queue = "emails"` on a job and run `panther worker --queue emails`. Serve
  `default` and `mail` too if you pass `--queue`, since it replaces the defaults.
- **Delay.** `dispatch(delay=60)` holds the job back for 60 seconds.
- **Run as someone.** Outside a context, `dispatch(actor=bast.system("importer"))` runs the job as that
  actor; a system actor holds every role.
- **Several workers and hosts.** Start more `panther worker` processes; each job goes to one worker.
  Each process has its own database pool ([database](database.md#connection-settings)).
- **Parked jobs.** `panther jobs:failed` then `panther jobs:retry ID` once the cause is fixed. How
  delivery works inside Redis is on [How jobs are delivered](../architecture/jobs.md).

## Security considerations

- **Inputs are capped** at `JOB_PAYLOAD_MAX_BYTES` (1 MiB by default), and so are queued event
  payloads (when they are emitted), so one call cannot make the queue store an
  unbounded value ([the size cap](#the-size-cap-on-inputs)). Queued mail has its own
  32 MiB cap.
- **Keep Redis private**, and set `APP_KEY` so jobs are signed (see above). Anyone who can write to
  an unsigned queue can run any job as a system actor.
- **A job runs with its caller's rights.** The policy is checked when you dispatch and again when the
  worker runs it, and the actor is looked up again, so a deleted or deactivated user's jobs stop.
- **`panther jobs:failed` and the status never show inputs**, only class names and counters. The job's
  inputs do sit in Redis (signed, not encrypted) while the job waits and, parked, until it is retried
  or expires. The exceptions are a secret input, which is encrypted ([secret inputs](#secret-inputs)),
  and queued mail ([mail](mail.md)). Type a secret parameter as `SecretStr`: a plain `str` is stored
  in clear.
- **Status ids are secrets-ish.** Without `auth` anyone holding the id may read a status; with `auth`
  only the queuer and an organization's owners and admins may.
- **A job queued from a request with no organization runs unscoped** for [storage](storage.md#organization-scoping).

## Limitations

- At least once, never exactly once: write jobs that tolerate a repeat.
- If Redis is down when a committed action queues its job, the job is lost (logged, not retried).
- Redis only (one server, not a cluster) for real work; `memory` is in one process and nothing runs
  it but `run_pending`.
- A parked job is retried by hand (`jobs:retry`); nothing retries it after the automatic attempts.
- The status is kept for `JOB_STATUS_RETENTION` seconds after a job finishes.
- After a leaked key is replaced, the jobs it signed park as `EnvelopeRejected` until you review each with `jobs:reseal`. A planned rotation parks nothing: see [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).
- No job priorities, no unique jobs, no job chains or batches, no web dashboard.
- [Chunked commits](#chunked-commits) are at least once, not exactly once: a worker that dies between
  a chunk's commit and its checkpoint does that chunk again on the retry. A job has one chunked loop per
  attempt, its rows must be the same, in the same order, on every attempt, and the time limit still
  covers the whole attempt.

## Common errors

| Message | Where | Cause and fix |
|---|---|---|
| `'jobs' needs REDIS_URL (or QUEUE_DRIVER=memory): set it in the environment or .env` | start-up | set `REDIS_URL`, or use the memory driver |
| `'jobs' needs: pip install 'Bast[jobs]' (QUEUE_DRIVER=redis uses redis)` | start-up | install the extra |
| `ImportCustomers.handle cannot take delay: dispatch() uses those names` | class definition | rename the input |
| `ConfigurationError: lookup_customer is read-only: it cannot queue import_customers, which mutates` | `dispatch` | the calling action is `mutates = False`; make it mutating or the job read-only |
| `ConfigurationError: progress is only available inside a running job` | `ctx.progress` | call it only from a job's `handle` |
| `ConfigurationError: chunks is only available inside a running job` (or `..., in the job's own context`) | `ctx.chunks` | call it only from a job's `handle`, in the job's own context, not inside a `bast.context()` it opens |
| `ConfigurationError: chunks runs only while the job's own context is current: ...` | `ctx.chunks`, `anext` | a `bast.context()` the job opened is open around the loop; save the rows in the job's own context, outside it |
| `ConfigurationError: a job runs one chunks loop per attempt: ...` | `ctx.chunks` | use one loop per job; split the work into two jobs if it needs two |
| `ConfigurationError: chunks needs a size that is a positive whole number, not 0` | `ctx.chunks` | pass an `int` of 1 or more (not `True`, not `1.5`) |
| `DeliveryLost` in the audit log | a chunked job | the worker ran past its time limit plus margin (blocking synchronous work, a hang, clock skew) and another worker took the job: find what blocked, and keep `timeout` above the real run time (see [where the time limit is enforced](../architecture/jobs.md#where-the-time-limit-is-enforced)) |
| `InvalidInput`: "delay must be a finite number of seconds, 0 or more, not ..." | `dispatch` | pass a finite number, 0 or more |
| `Could not reach Redis: ConnectionError (details withheld: they may contain the Redis URL)` | `panther worker` | start Redis, check `REDIS_URL` |
| `Could not queue job NAME (id ID) on queue 'default': ConnectionError` (log) | a committed action | Redis was down; the job is lost, queue it again |
| `QueueUnavailable` | `run_pending` | the queue kept failing |
| a parked job with `EnvelopeRejected` | `panther jobs:failed` | `APP_KEY` changed, or the job was written without the key; review it with `panther jobs:reseal` |
| `ConfigurationError: NAME takes a secret input: set APP_KEY (panther generate:key) to queue it encrypted` | `dispatch`, start-up (schedule) | set `APP_KEY`; see [secret inputs](#secret-inputs) |
| `InvalidInput`: "NAME: a secret input in this shape cannot be queued" | `dispatch` | a set of secrets, a secret as a dict key, `SecretBytes` that are not UTF-8 text, a generator or an enum member whose value is or holds a model or secret in an untyped place, or a set or enum member in an untyped place beside a secret, or a secret or hidden-field model in an untyped place below a serializer of your own; change the shape |
| `InvalidInput`: "NAME: an input in this shape cannot be queued" | `dispatch` | a value JSON cannot hold, in an untyped place: a `PurePath` that is not a `Path`, bytes that are not UTF-8 text; pass a `Path` or text, or type the field |
| `InvalidInput`: "NAME: the secret input 'FIELD' has a serializer of its own, which could store it in clear, so it cannot be queued" | `dispatch`, start-up (schedule) | a secret or a model with a hidden field below a serializer of your own; remove the serializer from the job's input type, reveal the secret in `handle` |
| `InvalidInput`: "NAME: a secret input has the same value as a plain input, so it cannot be queued" | `dispatch` | a secret (or a hidden field's value) is also passed as a plain value; do not repeat it |
| a parked job with `InvalidInput` and sealed inputs | `panther jobs:failed` | no configured key opens its sealed inputs; fix `APP_KEY`, then `panther jobs:retry` |
| a parked job with `AttemptsExhausted` | `panther jobs:failed` | a worker died or hung on it too often; fix the cause, `jobs:retry` |
| `No parked job with that id` | `panther jobs:retry` | the id is not parked |
| `Job ID is parked, but its entry is not a job envelope: it cannot be retried ...` | `panther jobs:retry` | the stored entry is unreadable; there is no job to run |
| `Job ID is no longer parked: someone else already queued it again ...` | `panther jobs:retry` | another command queued it first; check `panther jobs:failed` |
| `JOB_STATUS_RETENTION must be at least 3600 seconds ...` | start-up | only with a schedule; raise it ([scheduling](scheduling.md)) |
| `JOB_VISIBILITY_MARGIN` below 20 | start-up | it must be at least 20 |
| `NAME cannot be queued: its inputs are N bytes as JSON, over JOB_PAYLOAD_MAX_BYTES (LIMIT) ...` | `dispatch`, `queue_as` | pass an id instead of the data, or raise the cap ([the size cap](#the-size-cap-on-inputs)) |
| `JOB_PAYLOAD_MAX_BYTES` below 1024 | start-up | it must be at least 1024 |
| `NAME.payload_max_bytes must be a positive whole number of bytes or None` | import | fix the attribute |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `QUEUE_DRIVER` | `redis` | `redis` (shared by the app and its workers) or `memory` (this process only; nothing runs the jobs except `run_pending`) |
| `REDIS_URL` | none | for example `redis://localhost:6379/0`; kept secret in logs and errors |
| `JOB_STATUS_RETENTION` | `604800` | seconds a finished job's status can be read (seven days); at least `3600` when `config/schedule.py` has entries (startup refuses less) |
| `JOB_VISIBILITY_MARGIN` | `30` | seconds added to a job's time limit before a job nobody settled is handed out again. At least 20; more for jobs with slow event handlers ([why](#slow-event-handlers)) |
| `JOB_PAYLOAD_MAX_BYTES` | `1048576` | the largest a job's inputs may be, as compact UTF-8 JSON (1 MiB); larger is refused at `dispatch`. At least 1024. A job's own `payload_max_bytes` replaces it |

## Related

- Reference: [`bast.jobs`](../reference/jobs.md), [settings](../reference/settings.md),
  [errors](../reference/errors.md).
- Guides: [run a background job](../how-to/background-job.md),
  [schedule a recurring job](../how-to/recurring-job.md),
  [the background-work tutorial](../tutorial/background-work.md),
  [test jobs, mail and storage](../testing/jobs-mail-storage.md).
- Concepts: [how jobs are delivered](../architecture/jobs.md),
  [transactions and events](../architecture/transactions-and-events.md), [scheduling](scheduling.md),
  [mail](mail.md), [events](events.md).
