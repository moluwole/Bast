# Design decisions

Each section here names a decision, what it buys, and what it costs. The decisions are visible in the
code and covered by tests. The project's design notes are not published in the repository, so this page
describes the decisions by what the code does and does not do. Where a section gives a reason, it is the
reason the consequence supports, not a quotation.

## Why actions and not views or methods on models

In Bast, behaviour lives in `Action` classes. A model is data: fields, relations and a `Meta`. There is no
view layer to write, and no business method on the model that the API calls.

**What it buys.**

- **One unit to attach rules to.** An action has a name, a policy, an input model, a return type and a
  `mutates` flag. The doors, the audit entry, the job queue and the policy check all work on that one
  unit. Because an action is a class with a typed `handle`, REST routes and GraphQL fields can be
  generated from it with no extra code.
- **The same code runs from anywhere.** A job is an action. A script that calls `run_action` runs the same
  pipeline as a request. A model method called from a view can skip what the framework does around a
  view. An action cannot be called in a way that skips its policy, because the policy is part of calling
  it.
- **Rules are findable.** "Who may do this?" is the `policy` attribute on one class. "What can this
  endpoint do?" is its `handle`.

**What it costs.**

- More classes than a model with methods. A small change is a new action, not a new method.
- Logic that belongs to the model's data (a derived value, a state transition) has no home on the model.
  Put it in a plain function and call it from the actions that need it.
- If you want a different shape of API (an RPC style, a hand-written REST resource), you cannot write one
  beside the generated doors.

## Why one pipeline

Every door calls `run_action`. There is no second implementation of validation, policy, audit or events.
The section [Why one pipeline](doors.md#why-one-pipeline) has the argument. The cost is that the doors are
exactly as capable as the pipeline: no streaming responses, no per-route behaviour, no middleware inside a
door (request middleware can be limited to a door's paths, but runs in front of it).

## Why features are opt-in

The kernel knows nothing about databases, accounts, organizations or audit. Each of the seventeen features is
off until you list it in `config/app.py`. A feature that is off imports none of its packages, adds no
per-request work and creates no tables.

**What it buys.** A kernel-only app has no SQLAlchemy in its request path. At rung 1 of the benchmark (no
database), Bast served more requests per second than the typical FastAPI app in the first full run
([performance](performance.md)). A
feature you do not use cannot fail at start-up, cannot be misconfigured and cannot leak.

**What it costs.** The features interlock through hooks, so a feature that is on constrains the others
(`organizations` needs `auth`, which needs `database`). You decide each time. The hook layer is internal,
so third parties cannot add a tenth feature
([extension points](extension-points.md#internal-may-change)).

## Why NotFound for another organization's records

A record of another organization is `404 not_found`, the same as a missing one. A `403` would confirm
that the record exists. The organization filter is part of the query, so the record is not found at all;
the policy never has to decide.

**What it buys.** A client cannot probe for the existence of another organization's records, by id or by
timing the difference between two error codes.

**What it costs.**

- Debugging is harder. "Not found" can mean "wrong id" or "right id, wrong organization". The audit log
  does not record a not-found as an attempt for requests, so the evidence is thin.
- A user who names an organization they do not belong to gets `403`. That reveals that the organization
  exists. Bast accepts that because the user has a valid account and the response says nothing about what
  is inside.

## Why jobs are at least once

The queue delivers a job again if its worker does not settle it in time. A job can therefore run more than
once. The alternative, at most once, would lose a job whenever a worker died, and Bast chose not to.

**What it buys.** A worker crash, a deploy in the middle of a job and a Redis connection drop never lose a
job that was queued. Every attempt is audited, and a failing job is parked where a person can see it.

**What it costs.** Handlers must be safe to run twice. The fencing on delivery protects the queue's state,
not a slow worker's side effects. And queuing is not atomic with the commit: a crash between the two loses
the job. Bast has no outbox. See [where a job can still be lost](jobs.md#where-a-job-can-still-be-lost).

## Why events are at most once

Plain events are in-process and run after the commit. They are a convenience for light reactions. Bast does not
make them durable, because durable delivery is what a job is. The two guarantees are different on purpose:
an event is cheap and may be lost, a job is recorded and may repeat. Pick the one whose failure you can
live with ([transactions and events](transactions-and-events.md#events-and-jobs)).

**The opt-in.** A handler registered with `@on(name, queued=True)` is durable: with `jobs` on, it runs
as its own job (retried, parked, audited), so a reaction that must happen does not need a hand-written
job. Plain handlers stay at most once, and nothing changes for them. A durable handler is still lost if the
process crashes between the commit and the queue write, because Bast has no outbox
([transactions and events](transactions-and-events.md#durable-handlers)).

## Why the audit entry is a second write

The entry is written after the action's transaction ends. It does not compete with the action for locks,
and a slow audit sink does not lengthen the action's transaction.

**What it costs.** The entry and the change are two commits. A crash between them leaves a change with no
entry, and a failed audit write after a successful commit surfaces as an error to a caller whose change
stuck. Bast makes auditing fail closed for failed and denied actions, and cannot make the two commits
atomic ([pipeline](action-pipeline.md#9-audit)).

## Why hide the engines

You write Pydantic-typed actions and Bast models. SQLAlchemy, Strawberry and Starlette are used, not
exposed, for ordinary work.

**What it buys.** Bast can enforce guarantees that depend on owning the layers (the flush-time tenancy
check, the read-only context, the typed GraphQL inputs, the same validation errors over both doors). And
the API you learn does not change if an engine does.

**What it costs.** The extension surface is small. Where Bast has not wrapped something, you either wrap
the ASGI app or you cannot do it ([extension points](extension-points.md)).

## Why middleware stays outside the pipeline

Bast has [middleware](../features/middleware.md) at two layers: standard ASGI middleware around every
request, and action middleware around every action a door runs. Neither is a step inside the pipeline.

**Why.** Logic that Bast wants in actions and policies (permissions, tenancy, validation) must stay where
the guarantees reach: the policy check, the tenancy scope and the audit. So request middleware sees
requests but not callers, and action middleware sees the caller but cannot change an action's input or
result (what `call_next()` returns is opaque), and a refusal from it is not audited. The order rule is one
sentence at both layers, "the first listed is the outermost", and the lists are fixed when the app is
built.

**What it costs.** Middleware cannot do some things other frameworks allow: rewrite an action's input or
result, use the database (action middleware runs while the request holds its connection), or run for
jobs. Those belong in the action, or in a policy.

## Why one app per process

Settings, hooks, registries and the database configuration are process-wide. This keeps the hot path free
of lookups (there is no app object to find) and lets importing a model register it. The price is that two
`Bast` objects in one process share and overwrite state, and tests need snapshots to cope. Run one app per
process ([build](build.md#consequences)).

## Related

- [Architecture overview](index.md): the principles in one list.
- [Extension points](extension-points.md): what you can do instead.
- [Known limitations](../limitations.md).
