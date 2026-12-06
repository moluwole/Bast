# Events

An event is a named message an action raises when something has happened ("an order was approved").
Handlers you register for that name run **after the action has committed**. Use events to react to a
change without putting the reaction inside the action: send a notification mail, queue a job, update
a cache.

Events are part of the kernel, not a [feature](index.md): there is nothing to turn on, they need no
database and no broker, and an event nobody listens to costs nothing. They are in-process only:
handlers run in the same process that ran the action.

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
- **One at a time.** Handlers for an event run one after another, never together. The next one
  starts when the previous one has finished.
- **The caller waits for them.** The pipeline awaits the handlers before it returns the action's
  result to the door, so a slow handler makes the response slow. For slow work (sending a message
  to a provider, a long computation), have the handler [queue a job](jobs.md) and return.
- **Failures are logged and swallowed.** A handler that raises is logged on the `bast.events` logger
  at ERROR with its traceback (`Event handler NAME failed for 'order.approved'`). The action's
  result is not changed, the committed data stays, and the other handlers still run.
- **No context in a handler.** Handlers run after the action's context has closed. There is no
  actor, no organization and no database session: the database `ctx` of the action is gone, and
  `bast.context()` is not open. A handler that needs the database opens its own (below).
- **The payload is whatever you passed.** If it is a model instance, it comes from a closed session:
  its fields are loaded, its relationships are not (reading one raises `RelationNotLoaded`). Emit
  plain values or ids when a handler needs more.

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

### A job from a handler

A job dispatched in a handler is "outside any context": it runs as the system actor `dispatch`,
which holds every role, in no organization, not as the user whose action raised the event. To act
for someone, open a `bast.context(actor=..., org=...)` in the handler and dispatch inside it, or pass
`actor=` to `dispatch`. See [Queueing a job](jobs.md#queueing-a-job).

### `defer_events`

`bast.context(defer_events=True)` opens a context whose events are **not** dispatched when the block
ends. They stay in `ctx.pending_events` for the caller to dispatch (or drop):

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
handlers run for both. `member.removed` (raised when an owner or admin
[removes a member](organizations.md#members)) is one.

## Security considerations

- **Handlers hold no rights.** There is no actor in a handler, so nothing checks a policy for you.
  A handler that opens `bast.context(actor=bast.system(...))` acts with a system actor, which holds
  every role. Choose the actor on purpose, and never build `org` from request input.
- **Do not trust the payload's secrets to the log.** A failing handler is logged with its traceback,
  and a traceback can show values. Keep tokens and passwords out of event payloads.
- **The audit entry does not record events.** The audit log records the action, not what its
  handlers did. A handler that writes inside `bast.context` records its own entry.

## Limitations

- **In-process, no broker.** Events do not cross processes. A handler runs in the process that
  handled the request (or the worker, for an event raised in a job). Another worker or host never
  sees it.
- **At most once, no retry.** A handler that fails is not retried. If the process stops after the
  commit and before the handlers have run, the events are lost. For work that must happen, queue a
  [job](jobs.md): jobs are stored, retried and delivered at least once.
- **Handlers run one at a time**, before the action returns. There is no concurrency, and the
  action's `timeout` does not cover them: it ends when the action commits.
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
| `MissingContextError`: "No active Bast context; wrap the call in `async with context(...)`" | the handler queried or saved a record with no context open | open `bast.context(...)` in the handler |
| `RelationNotLoaded`: "Relations are not loaded implicitly; use `await obj.related(name)`" | the handler read a relationship on a model payload | emit the values or ids the handler needs, or open a context and call `await obj.related(name)` |

## Related

- [Transactions and events](../architecture/transactions-and-events.md): why events follow the
  commit, and what the pipeline guarantees.
- [The action pipeline](../architecture/action-pipeline.md): the order of validate, policy, handle,
  commit, audit, events.
- [Jobs](jobs.md): durable work, for what an event handler must not lose.
- [The kernel reference](../reference/bast.md): `on`, `Context.emit`, `context`.
