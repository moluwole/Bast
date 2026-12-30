# Events

An event is a named message an action raises when something has happened ("an order was approved").
Handlers you register for that name run **after the action has committed**. Use events to react to a
change without putting the reaction inside the action: send a notification mail, queue a job, update
a cache.

Events are part of the kernel, not a [feature](index.md): there is nothing to turn on, they need no
database and no broker, and an event nobody listens to costs nothing. A plain handler runs in the same
process that ran the action, and is lost if that process stops first. For a reaction that must not be
lost, register a [durable handler](#durable-handlers): with the `jobs` feature on, it runs as its
own job, with retries and a status.

## A basic example

The action raises the event with `ctx.emit(name, payload)`. This is the shop's `ApproveOrder`:

```python title="examples/shop/actions.py"
--8<-- "examples/shop/actions.py:events-approve-order"
```

A handler is an `async` function that takes the payload, registered with `@on(name)`:

```python
# handlers.py
import logging

from bast import on

logger = logging.getLogger("shop")


@on("order.approved")
async def log_approval(order) -> None:
    logger.info("order %s approved", order.id)
```

`ctx.emit` does not run anything. It records `(name, payload)` on the context. The handler runs when
the action has committed and its audit entry is written.

The handler module must be imported when the app is built, or the decorator never runs. List it in
`Bast(modules=[...])` (the shop lists `models`, `policies` and `actions`; a project made with
`panther new` lists its own packages the same way, see [configuration](../configuration.md)).

## How it works

1. An action (or a job, or a `bast.context()` block) calls `ctx.emit(name, payload)`. The pair is
   kept in `ctx.pending_events`.
2. The action finishes. The pipeline commits the transaction, then writes the audit entry.
3. Only then does it call the handlers registered for each name, in the order the events were
   emitted, and for one name in the order the handlers were registered.

```mermaid
sequenceDiagram
    participant A as Action
    participant P as Pipeline
    participant D as Database
    participant H as Handlers
    A->>P: handle() returns, ctx.pending_events holds the events
    P->>D: commit
    P->>D: audit entry
    P->>H: one handler at a time
    P-->>A: result goes back to the door
```

What follows from that:

- **Not before the commit, never on a rollback.** If the action raises, nothing was committed and no
  handler runs. The tests check both: the handler has not run inside the action, and it does not run
  if the block raises.
- **One at a time.** Plain handlers for an event run one after another, never together. The next one
  starts when the previous one has finished.
- **The caller waits for plain handlers.** The pipeline awaits them before it returns the action's
  result to the door, so a slow handler makes the response slow. For slow work (sending a message
  to a provider, a long computation), have the handler [queue a job](jobs.md) and return.
- **Failures are logged and swallowed.** A handler that raises is logged on the `bast.events` logger
  at ERROR with its traceback (`Event handler NAME failed for 'order.approved'`). The action's
  result is not changed, the committed data stays, and the other handlers still run.
- **No context in a plain handler.** Handlers run after the action's context has closed. There is no
  actor, no organization and no database session: the database `ctx` of the action is gone, and
  `bast.context()` is not open. A handler that needs the database opens its own (below), or is
  registered as a [durable handler](#durable-handlers), which is given a context.
- **The payload is whatever you passed.** If it is a model instance, it comes from a closed session:
  its fields are loaded, and of its relationships only those the action's query loaded with
  [`with_related()`](../orm/relations.md#load-them-for-a-whole-list). Reading another raises `RelationNotLoaded`. Emit
  plain values or ids when a handler needs more.

Handlers registered with `queued=True` take a different path after the commit: each one is queued as
a job, or run in its own context when `jobs` is off. See [Durable handlers](#durable-handlers). Plain
handlers are not affected.

## Advanced use

### A handler that writes

Open a context of your own, with the actor and organization the work should run as. The payload
tells the handler which organization that is:

```python
# handlers.py
import bast
from bast import on


@on("order.approved")
async def stamp_approval(order) -> None:
    async with bast.context(actor=bast.system("approvals"), org=order.organization_id, label="stamp_approval"):
        ...  # read and write records, inside the order's organization
```

`bast.context` commits on a clean exit, rolls back on an error, and records one audit entry if
anything was written. See [scripts and seeds](../how-to/scripts-and-seeds.md) for the same call used
outside handlers. Take `org` from the payload your own code built, never from client input.

### Durable handlers

Register a handler with `queued=True` when the reaction must not be lost. The handler takes a context
and the payload:

```python
# handlers.py
from bast import Context, on


@on("order.approved", queued=True)
async def send_receipt(ctx: Context, payload: dict) -> None:
    ...  # runs with a context: read and write records, dispatch jobs
```

Options, all of which need `queued=True`:

| Option | Default | Meaning |
|---|---|---|
| `queue` | `"events"` | the queue the job goes to |
| `retries` | `3` | how many times a failed attempt is retried |
| `backoff` | `5.0` | seconds before the first retry; retry *n* waits `backoff * 2**(n-1)`, up to an hour |
| `timeout` | `300.0` | seconds before an attempt is cancelled |
| `job_name` | `event.<event>.<function name>` | the job's name, in the audit log and the job status |

Passing an option without `queued=True` is a `ConfigurationError`, and so is a bad value (see
[Common errors](#common-errors)). A plain handler and a queued handler can listen to the same event.

`queue`, `retries`, `backoff` and `timeout` apply only with `jobs` on. With `jobs` off the handler runs
once, in-process, with no time limit and no retries.

**With `jobs` on**, `ctx.emit` raises one internal event for each queued handler. After the commit,
each is queued as its own job:

- Nothing is queued before the commit, and nothing on a rollback.
- Each handler is its own job. It retries on its own, is parked when it keeps failing, has a status, and
  is audited for every attempt. One handler failing does not touch the others.
- The job runs as the user who raised the event, in that user's organization. If that user has been
  deactivated, or has lost the membership, by the time it runs, the job is parked as `denied` and the
  handler is not called.
- A job is delivered at least once, so write the handler to be safe to run twice.

**With `jobs` off**, the emitter is looked up again after the commit. If that user has been deactivated or
removed, or has lost the membership, the handler is skipped and a WARNING is logged on `bast.events`:
`Event handler event.order.approved.send_receipt skipped for 'order.approved': Unauthenticated` (or
`PolicyDenied`). An actor that cannot be checked (an agent) is logged as an error and skipped. Otherwise
the handler runs in-process after the commit, once, in a context opened as the emitter with the emitter's
current roles, in the emitter's organization. A failure is logged on the `bast.events` logger and swallowed,
as for a plain handler, and is not retried. If the handler writes, its context records one audit entry
under the handler's job name.

A read-only action (`mutates = False`) can still emit an event whose queued handler writes. The handler
runs as its own job, unlike `Job.dispatch`, which refuses to queue a mutating job from a read-only
context.

#### The payload

A queued handler's payload is encoded when `ctx.emit` runs, inside the action:

- **A saved model** is stored as `{"model": "Order", "id": 7}`. Its field values are never copied. The
  handler gets that record loaded fresh in its own context, under that organization's tenancy. It is
  never the instance you emitted, so changes you left unsaved are not seen, and its relationships can
  be loaded with `await payload.related(name)`.
- **Each queued handler gets its own copy** of the payload: a model is reloaded for each, and a JSON
  payload is copied for each, so one handler changing it does not change what another sees.
- **Anything else must be plain JSON**: strings, numbers, booleans, `None`, lists, and dicts with
  string keys. No tuples (use a list), no enum members (emit `.value`), no `NaN` or infinity, and
  nothing nested more than 100 lists or dicts deep. A model inside a list or dict is refused too: emit its id.
- **With `jobs` on, a JSON payload is capped** at `JOB_PAYLOAD_MAX_BYTES` (1 MiB by default), measured
  as the handler job's inputs in compact UTF-8 JSON (the [job size cap](jobs.md#the-size-cap-on-inputs)).
  The queue stores it whole; the audit log keeps only [a limited part](audit.md#large-values) of a large one. A model payload is a name and an id, so
  it is always small. Without `jobs` nothing is stored, and nothing is capped.
- **A payload that is refused** raises `ConfigurationError` from `ctx.emit`. That fails the action and
  rolls it back, so a bad payload is found in the action, not later. The message names the event and the
  kind of value, never the value (for a payload too large, its size and the limit). An event with no
  queued handler is not encoded or checked.
- **Hidden fields** (a user's password hash, say) never reach the queue, the job status or the audit
  log: a model payload carries only its name and id. A `TypedDict` is a plain `dict`, so the queue stores a key that it hides.

For example, when an action emits a saved `Order` (a model of your own), the handler receives a fresh
copy and can load its relationships:

```python
from bast import Context, on

from models import Order  # your own model


@on("order.approved", queued=True)
async def send_receipt(ctx: Context, order: Order) -> None:
    customer = await order.related("customer")
    ...
```

The action emits it with `ctx.emit("order.approved", order)`.

#### When the record has gone

If the record was deleted before the job ran, or belongs to another organization, the job is parked as
`failed` with `NotFound`. It is not retried, and the handler is not called. So for a deletion event,
emit the id (`{"id": order.id}`), not the model.

#### The worker must import the handler

The job exists in a process only if the handler's module was imported there. List it in
`Bast(modules=[...])` for the worker as well as the web process. If a worker did not import it, the job
is parked as `failed` with `ConfigurationError` before any attempt, and no audit entry is written.

#### Testing

`bast.testing.captured_events()` also records the internal `bast.events.queued` entries when an event
has queued handlers: one per handler, after the event itself. Their payloads are internal, so assert on
your own event name. See [testing audit and events](../testing/audit-and-events.md#events).

### A job from a handler

A job dispatched in a handler is "outside any context": it runs as the system actor `dispatch`,
which holds every role, in no organization, not as the user whose action raised the event. To act
for someone, open a `bast.context(actor=..., org=...)` in the handler and dispatch inside it, or pass
`actor=` to `dispatch`. See [Queueing a job](jobs.md#queueing-a-job).

### `defer_events`

`bast.context(defer_events=True)` opens a context whose events are **not** dispatched when the block
ends. They stay in `ctx.pending_events` for the caller to dispatch (or drop). The list also holds one internal
`("bast.events.queued", ...)` entry for each queued handler of an event. Pass the list to `dispatch`
unchanged, so those are delivered too:

```python
import bast
from bast.events import dispatch

async with bast.context(actor=bast.system("import"), org=None, defer_events=True) as ctx:
    ctx.emit("order.approved", order)
# committed here; no handler has run yet
await dispatch(ctx.pending_events)
```

This is how the pipeline itself works: it opens its context with deferred events, commits, audits,
and only then calls `dispatch`. Use it when you want to control when handlers run, for example to
dispatch only after a second step succeeds. Without `defer_events`, `bast.context` dispatches as
the block exits cleanly.

### Events inside Bast

Bast's own features use the same mechanism through an internal registration
(`bast.events.register_builtin`, internal): `mail` sends a message after the commit, and `jobs`
queues a job after the commit. That is why mail is never sent for a rolled-back action, and why
a job dispatched in an action does not exist if the action fails. Built-in handlers are kept even
when tests reset the handler registry.

Bast raises some events of its own. Their names are taken: do not emit an event with the same name, or your
handlers run for both:

- `member.removed`, raised when someone [removes a member](organizations.md#members).
- `invitation.role_changed`, raised when someone [changes the role of an invitation](organizations.md#editing-an-invitation).
- `member.suspended` and `member.reinstated`, raised when someone
  [suspends or reinstates a member](organizations.md#suspending-members). Emit `member.suspended` yourself only
  for a suspension your own code makes, to close the person's open connections at once.
- `bast.auth.credentials_changed`, raised when a user is signed out everywhere or changes their password, and
  when an API key is revoked or rotated. Its data is `actor_type` (`"user"` or `"api_key"`) and `actor_id`.
  The `realtime` feature uses it to close that caller's open connections
  ([Ending connections](realtime.md)).
- `bast.notifications.created` and `bast.notifications.read`, raised by the `notifications` feature when an
  in-app notification is written and when notifications are marked read
  ([Live updates](notifications.md#live-updates)).

## Security considerations

- **Plain handlers hold no rights.** There is no actor in a plain handler, so nothing checks a policy
  for you. A queued handler is different: it runs with the emitter's rights, in the emitter's
  organization. A plain handler that opens `bast.context(actor=bast.system(...))` acts with a system actor, which holds
  every role. Choose the actor on purpose, and never build `org` from request input.
- **A queued JSON payload is stored in the queue and the audit log.** It is a job input: signed when
  `APP_KEY` is set, not encrypted, and written to the audit log on every attempt. Keys such as `token`
  and `password` are redacted by name, but a secret under any other key is not. Keep secrets out of JSON
  payloads, or emit a model: a model payload holds only its id. Its size is capped (see
  [the payload](#the-payload)); still, emit a model or a bounded value, never unbounded request input.
- **A queued handler runs as the user who raised the event**, with that user's roles and organization,
  and a user deactivated since is refused: with `jobs` on the job is parked as `denied`; with `jobs`
  off the handler is skipped and a warning is logged. Its policy check is allow-all because
  only code queues it.
- **Do not trust the payload's secrets to the log.** A failing handler is logged with its traceback,
  and a traceback can show values. Keep tokens and passwords out of event payloads.
- **The audit entry does not record events.** The audit log records the action, not what its
  handlers did. A handler that writes inside `bast.context` records its own entry.

## Limitations

- **Plain handlers are in-process, with no broker.** They do not cross processes. A plain handler runs
  in the process that handled the request (or the worker, for an event raised in a job). Another worker
  or host never sees it. A queued handler runs as a job, in a worker.
- **At most once, no retry, for plain handlers.** A handler that fails is not retried. If the process stops after the
  commit and before the handlers have run, the events are lost. For work that must happen, queue a
  [job](jobs.md): jobs are stored, retried and delivered at least once. A [durable handler](#durable-handlers) gives
  you that without writing the job yourself.
- **Handlers run one at a time**, before the action returns. There is no concurrency, and the
  action's `timeout` does not cover them: it ends when the action commits.
- **Durable handlers can still lose an event.** If the process stops after the commit and before the
  queue write, the event is lost. There is no outbox, the same as `Job.dispatch`.
- **No ordering for queued handlers.** There is no order between queued handlers, or between them and
  plain handlers.
- **Queued handlers are reached through `ctx.emit`.** A hand-built `bast.events.dispatch([(name, payload)])`
  runs plain handlers only. Pass `ctx.pending_events` unchanged to reach queued ones.
- **Async only.** Registering a plain function fails when the module is imported with
  `ConfigurationError: Event handler for 'x' must be an async function`.
- **No wildcard names, no unsubscribe.** A name matches exactly. There is no API to remove a handler.
- **Registration is process-wide.** `@on` adds to one global table, so a handler registered at
  import is active for every app built in the process.

## Common errors

| Message | Cause | Fix |
|---|---|---|
| `ConfigurationError: Event handler for 'order.approved' must be an async function` | the handler is a plain `def` | make it `async def` |
| `Event handler NAME failed for 'order.approved'` in the log (with a traceback) | the handler raised | fix the handler; the action had already committed |
| `ConfigurationError: on('order.approved'): queue, retries need queued=True` | options passed to a plain `@on` | add `queued=True`, or drop the options |
| `ConfigurationError: on('order.approved', queued=True): retries must be an integer, 0 or more, not -1` | a bad option; the same form for `queue` and `job_name` (must not be empty), `backoff` (finite, 0 or more) and `timeout` (finite, above 0) | pass a valid value |
| `ConfigurationError: A queued handler for 'order.approved' must take (ctx, payload)` | the handler does not take exactly two positional arguments | `async def handler(ctx, payload)` |
| `ConfigurationError: A job named 'event.order.approved.send_receipt' is already registered: pass a distinct job_name= to on('order.approved', queued=True)` | two handlers with the same function name for one event, or a clashing job name | pass `job_name=` |
| `ConfigurationError: The job name '...' is 201 characters; at most 200: pass a shorter job_name=` | the generated name is too long | pass a shorter `job_name=` |
| `ConfigurationError: the payload of event 'order.approved' cannot be queued: it holds a tuple (use a list). A queued handler's payload is a saved model or plain JSON` | `ctx.emit` was given a payload JSON cannot carry (tuple, set, datetime, enum member, non-string key, `NaN`, a nested model, a circular reference) | emit a saved model, or plain JSON |
| `ConfigurationError: the payload of event 'order.approved' is an unsaved Order: save it before emitting` | an unsaved model was emitted | `await order.save()` first |
| `ConfigurationError: the payload of event 'order.approved' cannot be queued: it is nested too deeply (more than 100 lists or dicts)` | the payload is nested more than 100 levels | flatten it |
| `ConfigurationError: the payload of event 'order.approved' cannot be queued: it is 2097185 bytes as JSON, over JOB_PAYLOAD_MAX_BYTES (1048576) ...` | with `jobs` on, the JSON payload is larger than the cap | emit a saved model or a smaller value, or raise `JOB_PAYLOAD_MAX_BYTES` |
| `Event handler event.order.approved.send_receipt skipped for 'order.approved': Unauthenticated` in the log (WARNING; or `PolicyDenied`) | `jobs` is off and the emitter was deactivated, removed or lost the membership | expected: the handler was not called |
| a job parked `failed` with `NotFound` | the record was deleted (or is in another organization) before the job ran | emit an id for deletion events |
| a job parked `failed` with `ConfigurationError`, no audit entry, no attempts | the worker did not import the handler's module | list the module in `Bast(modules=[...])` for the worker |
| a job parked `denied` | the user who raised the event was deactivated before the job ran | expected: the handler was not called |
| `MissingContextError`: "No active Bast context; wrap the call in `async with context(...)`" | the handler queried or saved a record with no context open | open `bast.context(...)` in the handler |
| `RelationNotLoaded`: "Relations are not loaded implicitly; use `await obj.related(name)`" | the handler read a relationship on a model payload | emit the values or ids the handler needs, load the relation with `with_related(name)` in the action's query, or open a context and call `await obj.related(name)` |

## Related

- [Transactions and events](../architecture/transactions-and-events.md): why events follow the
  commit, and what the pipeline guarantees.
- [The action pipeline](../architecture/action-pipeline.md): the order of validate, policy, handle,
  commit, audit, events.
- [Jobs](jobs.md): durable work, for what an event handler must not lose.
- [The kernel reference](../reference/bast.md): `on`, `Context.emit`, `context`.
