# How jobs are delivered

A job is an action that runs later, in a worker process, as whoever queued it. This page follows a job
from `dispatch` to its end state, and says what Bast promises at each step and where the promise stops.
It is for people deciding whether to depend on the queue. The task-level guide is the
[jobs feature page](../features/jobs.md).

Source: [`jobs/`](https://github.com/moluwole/Bast/tree/main/src/bast/jobs),
[`mail/`](https://github.com/moluwole/Bast/tree/main/src/bast/mail).

```mermaid
stateDiagram-v2
    [*] --> queued: dispatch (after commit)
    queued --> running: worker reserves
    running --> succeeded: handle returns
    running --> retrying: error, retries left
    retrying --> queued: after backoff
    running --> failed: error, no retries left,<br/>or not retryable
    running --> denied: actor gone, or policy refuses
    running --> queued: worker died or hung,<br/>delivered again after the deadline
    failed --> queued: panther jobs:retry
    denied --> queued: panther jobs:retry
    succeeded --> [*]
```

`failed` and `denied` are the **parked** states: the job is set aside and not run again until a person
queues it.

## 1. Dispatch

`MyJob.dispatch(**inputs)` validates the inputs now, checks the job's policy for the current actor,
builds a signed envelope and queues it. A job is an ordinary action: the same policy and the same
input validation. No door serves it.

**Inside a context** (an action, `bast.context()`), the envelope is emitted as an event and queued only
after the context commits. If the action rolls back, the job never existed. The job will run as the
actor of that context, in its organization.

**Outside any context**, it is queued at once, as a system actor named `dispatch` (or the `actor` you
pass), in no organization. Its policy is checked when it runs, not at dispatch.

A read-only action cannot dispatch a job that mutates.

## 2. The signed envelope

The queue holds an **envelope**: job id, action name, queue, the validated inputs, the actor reference
(type, id, organization), retries, timeout, and delivery state.

- **Signed, not encrypted.** With `APP_KEY` set, the envelope carries an HMAC-SHA256 signature over its
  canonical JSON, keyed from `APP_KEY`. The worker verifies it before it looks the actor up or runs
  anything. Someone who can write to Redis but does not hold `APP_KEY` cannot change who a job runs as
  or what it is given. **They can still read the inputs**, except the secret ones (next point). A
  plain `str` input is in clear: type a secret parameter `SecretStr`.
- **Secret inputs are sealed.** When the inputs hold a secret (a hidden field of the job's models, or
  a `SecretStr`, `SecretBytes` or `Secret[...]` wherever it sits, not `None`), `inputs` carries
  `"[redacted]"` in its place (where each secret object sits, and where each hidden field's model
  sits; `bast.jobs.job.split_inputs`, which `jobs:reseal`'s match check uses too; a schema that
  provably holds no secret skips the walk, and a secret or a hidden-field model under a serializer
  of the developer's own is refused)
  and the full inputs sit encrypted in the envelope's `sealed` field: AES-256-GCM, a key derived from
  `APP_KEY`, bound to the job's name and id. `sealed` is part of the signed JSON. An envelope with no
  secret has no `sealed` key, so it serializes and signs exactly as before. The envelope is built in one
  place (`bast.jobs.job._envelope`), for `dispatch`, `queue_as` and the scheduler. Without a usable
  `APP_KEY` it is refused with `ConfigurationError`, and nothing is queued. The worker opens `sealed`
  after it checks the signature and before it validates the inputs. If it cannot (no key opens it, or
  it was sealed for another job), the job is parked `failed`, `InvalidInput`, and never runs. An older
  worker does not know the `sealed` field: it parks the envelope as `EnvelopeRejected`, so a job never
  runs with `"[redacted]"`. After the upgrade, review it with `panther jobs:reseal JOB_ID`
  (`jobs:retry` refuses an `EnvelopeRejected` job). Rotation (`key:status`, `key:reseal`, `jobs:reseal`) handles `sealed` like a
  mail message: see [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).
- **The signature does not cover delivery state:** `attempt`, `not_before` and `delivery`. Changing them
  changes only when, and how many more times, the same job runs.
- **Without `APP_KEY`** (an app without `auth`, or one shorter than 32 bytes), envelopes are unsigned and
  unchecked, and only system and anonymous actors can be stored.
- **Rotating `APP_KEY`.** An envelope is signed with the current key and checked against the current
  key, then `APP_KEY_NEXT`, then each `APP_KEY_PREVIOUS` in order. A planned rotation therefore leaves
  every queued envelope valid, and a retry or `panther key:reseal` moves it to the current key. An
  envelope no listed key verifies (after a leak) is parked as `EnvelopeRejected`, not run, and comes
  back only through `panther jobs:reseal`, one reviewed job at a time. See
  [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).

The actor reference holds no roles. The worker looks the actor up again, so a user deactivated or
removed from the organization in the meantime is refused ([tenant isolation](tenant-isolation.md#jobs)).

## 3. The Redis driver

`QUEUE_DRIVER=redis` is the default and the only driver that works across processes. It needs Redis 7
or Valkey 7 or 8, and a single server, not a cluster (the Lua scripts build key names themselves).
`QUEUE_DRIVER=memory` keeps everything in one process, for tests and scripts: nothing survives the
process.

| Key (under `bast:jobs:`) | Holds |
|---|---|
| `q:{queue}` | A list of ids of due jobs |
| `delayed` | A sorted set of jobs not yet due, scored by `not_before` |
| `inflight` | A sorted set of reserved jobs, scored by the deadline after which they are delivered again |
| `job:{id}` | A hash: the envelope as pushed, its delivery state, its status |
| `parked` | A sorted set of parked jobs |
| `claim:{key}` | A scheduler claim (`SET NX PX`) |

**Every change across keys is one Lua script, so it is atomic.** The reserve step moves due delayed
jobs and expired in-flight jobs back to their queues, takes the next job and marks it in flight, all in
one script. Two workers never take the same job. The worker polls this script rather than using a
blocking pop, because a blocking pop could not mark the job in flight in the same step: a worker
that died between the two would lose it.

Pushing a job id that already exists changes nothing.

## 4. The worker

`panther worker` runs `concurrency` loops. Each reserves a job and runs it with `run_action`, `via="job"`.
The loops stop reserving when asked to stop, and the jobs already running finish first.

A reserve that raises (Redis restarting, a network blip) never stops a worker: the error is logged by
class name only, because its message can hold the Redis URL. The loop waits longer after each consecutive
failure, then tries again.

What becomes of one run:

| Outcome | State | Retried? |
|---|---|---|
| Signature missing or wrong | `failed`, `EnvelopeRejected` | No, never run |
| Delivered more than `retries` + 1 times without being settled | `failed`, `AttemptsExhausted` | No, never run |
| A feature it requires is off in this worker | `failed`, `ConfigurationError` | No |
| The actor is gone, inactive, or left the organization | `denied` | No |
| The job's policy refuses the actor | `denied` | No |
| Inputs no longer validate, a record they name is gone, or the sealed inputs do not open | `failed` (`InvalidInput`, whether the sealed inputs do not open or the inputs no longer validate) | No: the same inputs would fail the same way |
| A `ConfigurationError` in the run | `failed` | No: retrying cannot fix configuration |
| A `NotRetryable` error (a mail the provider refused for good) | `failed` | No |
| Any other error, including `TimeoutError` | `retrying`, then `failed` | Yes, while retries are left |
| `handle` returns | `succeeded` | |

**Every attempt is audited** (with the `audit` feature), once. The audit entry names the action,
the actor and the outcome, `via` is `job`, and `chunks` is the number of chunks a
[chunked loop](#chunked-commits) committed in the attempt (`NULL` for a job without one).

### Retries, backoff and timeout

The defaults of a `Job` are `retries = 3`, `backoff = 5.0` seconds and `timeout = 300.0` seconds. Retry
number *n* waits `backoff * 2**(n-1)` seconds, at most an hour. `timeout` cancels the run, rolls its
transaction back (for a [chunked](#chunked-commits) job, only the chunk not yet committed) and counts it
as a failure with `TimeoutError`. The limit covers the whole attempt, however many chunks it commits.

### Where the time limit is enforced

The timeout is `asyncio.timeout` around the action's context. It works on the awaits of your code. A
handler that blocks the event loop with synchronous work (a CPU loop, a blocking library call) cannot be
interrupted by it. For such work the **visibility deadline** is the backstop: see the next section.

## 5. At-least-once delivery

A reserved job is in flight until it is acknowledged, retried or parked. A job that is not settled within
its `timeout` plus `JOB_VISIBILITY_MARGIN` (30 seconds by default, at least 10) is delivered again, with
`attempt` one higher. So if a worker dies, hangs or loses its Redis connection, the job runs again on
another worker.

That is the definition of **at least once**: a job can run more than once. Write jobs to be safe to run
twice (a unique key, an `if already done` check, an idempotent write).

**Fencing.** Every take counts a `delivery` number up. Acknowledging, retrying and parking apply only
while the caller holds the current delivery. A worker that ran past the deadline, whose job was meanwhile
delivered to another, changes nothing and logs "stale delivery". The status it writes is fenced the same
way. Fencing protects the queue's state. It does not undo what the slow worker's handler did: if the
handler had side effects outside the database, they happened.

**Clocks.** Deadlines come from each worker's own clock. Keep the clock skew between worker hosts well
under the margin, or a job may be delivered again while it is still running.

**A Redis outage at the start of a run** can use up a retry: a job whose worker cannot reach Redis before
it starts is delivered again after its deadline with `attempt` one higher.

### Chunked commits

A job that loops with [`ctx.chunks`](../features/jobs.md#chunked-commits) commits its work a chunk at a
time, inside one attempt and one context. Source:
[`jobs/chunks.py`](https://github.com/moluwole/Bast/blob/main/src/bast/jobs/chunks.py).

When the loop asks for the next batch (or ends) after the job handled one, the chunk is committed in
this order:

1. **Commit.** The session provider's `commit(ctx)` commits the context's transaction, and the next
   statement begins the next one. The session stays the same, so records loaded before the loop are
   still attached. Without the `database` feature there is nothing to commit, and the rest still
   happens.
2. **Events.** The events emitted so far are dispatched, with no context current, as the pipeline does
   after an action's commit, then cleared. A job queued in the chunk is queued here, and a handler that
   writes, sends mail or queues a job does so on its own, never inside the job's next chunk.
3. **Count.** The context's chunk count goes up by one. The pipeline puts it in the attempt's audit
   entry (the `chunks` column) when the attempt ends.
4. **Checkpoint.** The job's status is written with `checkpoint` and `done` set to the rows committed in
   total, and `total` set to `len(rows)` when the rows have a size (otherwise the total already
   reported is kept). The write is fenced on the delivery, like every status write. It starts from the
   status this worker last stored, under the lock `ctx.progress` writes take, and once it goes through
   it becomes that status: the worker settles the job from it, so the final status keeps the count.

Events go before the checkpoint on purpose. A commit and a status write are two systems (the database
and Redis), and there is no transaction across them. A worker that dies after step 1 has committed rows
that no checkpoint records, so the retry does that chunk again: its rows are written again and its
queued jobs are queued again. The other order would lose the chunk's queued jobs instead. So a chunk
is **at least once**, like the job.

**Resume.** On its first batch the loop takes the status the worker stored as the run began and
skips `checkpoint` rows: it slices a sequence, and advances any other iterable or async iterable. The
checkpoint survives a retry, and `panther jobs:retry` of a parked job keeps it. The public status does
not show `checkpoint` (`done` has the same number). Nothing checks that the rows are the same as last time: that is the job's promise.

**A lost delivery.** If the fenced status write is refused, another worker holds the job now (this one
ran past its deadline). The loop raises `DeliveryLost` instead of committing more chunks alongside the
new holder. The attempt is audited `failed` with that error, and its settle is fenced too, so it changes
nothing in the queue. The chunk committed in step 1 stays committed and is not in any checkpoint.

**Refused** with `ConfigurationError`: a `size` that is not a positive `int` (`0`, `True`, `1.5`), a loop
in any context but the one the pipeline opened for the job (a `bast.context()` the job opens is not it,
whatever its `via`), and a second loop in the same attempt, because a checkpoint is one offset into one
sequence of rows.

A checkpoint written inside the chunk's own transaction (a database table) would make a chunk exactly
once. Bast does not do that: it would need a table and the `database` feature for every job, and a
second place where a job's state lives.

## 6. Parked jobs and status

A parked job's hash does not expire, so it can always be queued again. `panther jobs:failed` lists parked
jobs and `panther jobs:retry JOB_ID` queues one again; the attempt count resets, and counts again
against `retries`.

A finished job's status is readable for `JOB_STATUS_RETENTION` seconds (seven days by default). The
parked job stays; its status stops being readable after that.

## 7. The scheduler

`panther scheduler` queues the jobs of the entries in `config/schedule.py`. With several schedulers
running, a fire is claimed first, under a key made of the entry and the UTC minute (and the organization
for a `per_organization` entry). The scheduler that wins the claim queues the job.

- **At most once per fire**, not exactly once: a scheduler that dies between the claim and the queue write
  loses that fire. A failed queue write releases the claim and the next pass tries again.
- The job id of a fire is derived from its claim key with `APP_KEY`, so a queue write that failed
  after the job was in fact stored does not queue it twice.
- **No backfill.** Fires missed while no scheduler ran are not queued. A running scheduler catches up on at
  most 60 minutes that it slept through, and logs how many older fires it dropped.
- Claims last 10,800 seconds. Schedulers whose clocks are more than two hours apart could queue a fire
  twice.
- Entries in a pass run concurrently, each with a 50-second budget. A slow or failing entry does not
  delay the others.

## 8. Mail

With `jobs` on, a mail sent in an action travels as a built-in event and is queued after the commit as a
`SendMail` job on the `mail` queue (retries 5, backoff 30 seconds, timeout 120 seconds). It runs as the
system actor `mail`, in no organization.

**The message is sealed.** It is encrypted with AES-256-GCM, with a key derived from `APP_KEY`, before it
goes into the envelope. Someone who can read Redis learns nothing of it, not even a password reset token
in its body. Opening it tries the same keys as an envelope's signature, so a planned rotation keeps queued mail
readable; `panther key:reseal` seals it again with the current key.
`SendMail` declares `mutates = False`, so its attempts are not audited: an audit entry would hold the
message.

A mail refused for good by the provider (`PermanentMailError`, which is `NotRetryable`) is parked at once.
A queued message may carry at most 10 MB of attachments, because it travels base64-encoded in the
envelope.

Without `jobs`, the transport is called directly, and a failure after the commit is logged: the action has
already succeeded.

## Where a job can still be lost

Bast never runs a job for a change that rolled back, and a failing job is parked, not dropped. These are
the places where a job can still go missing or run unexpectedly.

| Where | What happens | What to do |
|---|---|---|
| The process dies after the commit, before the queue write | The job is never queued. Nothing records it was pending | Make the work discoverable from data (a status column and a sweep job), or accept the loss |
| The queue write fails after the commit (Redis is down) | The failure is logged by class name. The caller has already succeeded. The job is lost | Same. Alert on the `bast.jobs` error log |
| A scheduler dies between the claim and the queue write | That fire is lost | Make scheduled work catch up from data, not from "one per minute" |
| A fire is missed while no scheduler runs, or is older than 60 minutes | Not queued | Same |
| A worker dies or hangs | The job is delivered again, after timeout plus margin | Write jobs idempotently |
| A worker dies between a chunk's commit and its checkpoint | The retry does that chunk again, and queues its jobs again | Write the chunk's work idempotently |
| Two schedulers' clocks differ by over two hours | A fire may be queued twice | Keep clocks synced |
| `APP_KEY` is replaced because it leaked, with jobs queued | Jobs it signed are parked as `EnvelopeRejected` | Review each with `panther jobs:reseal`. A planned rotation parks nothing |
| Redis loses data (no persistence, failover without replication) | Queued jobs are gone | Run Redis with persistence appropriate to your tolerance. Bast does not configure it |
| A parked job nobody looks at | It stays parked | Watch `panther jobs:failed` |
| The `memory` driver | Everything is lost when the process ends | Use it only in tests and scripts |

The design is transactional about what is queued, and at least once about what runs. It is not
transactional between the database and Redis: that would need an outbox table written inside the action's
transaction, which Bast does not have (see [transactions and events](transactions-and-events.md#consistency-edges)).

## Related

- [The jobs feature](../features/jobs.md): defining, dispatching, scheduling and running jobs.
- [Transactions and events](transactions-and-events.md): the after-commit step.
- [Settings reference](../reference/settings.md): the queue and retention settings.
- [Known limitations](../limitations.md#jobs-and-mail).
