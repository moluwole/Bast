# The action pipeline

Every action runs through one function, `run_action`, in
[`pipeline.py`](https://github.com/moluwole/Bast/blob/main/src/bast/pipeline.py). REST, GraphQL, MCP, the WebSocket door and
jobs all call it. The order of the steps is fixed, and so is what each failure does. This page lists
both.

For the path from the socket to the door, read the [request lifecycle](request-lifecycle.md). This
page starts where the door hands over: with an action spec, raw input, an actor, an organization id
and a `via` value.

## The steps

```mermaid
flowchart TD
    entry([run_action called]) --> avail{Action served by<br/>this app?}
    avail -- no --> cfg[ConfigurationError]
    avail -- yes --> val{Input valid?}
    val -- no --> inv[InvalidInput<br/>not audited]
    val -- yes --> ctx[Open context<br/>read-only if mutates = False]
    ctx --> load{Record parameters<br/>found in scope?}
    load -- no --> nf[NotFound<br/>not audited, except jobs]
    load -- yes --> pol{Policy allows the<br/>first record parameter?}
    pol -- no --> den[PolicyDenied]
    pol -- yes --> handle[handle runs]
    handle --> render{Door gave a<br/>render function?}
    render -- yes --> flush[Flush, then render<br/>the result]
    render -- no --> commit
    flush --> commit[Commit]
    commit --> aud[Audit: succeeded]
    aud --> rel[Release request session]
    rel --> aa[After-action hooks<br/>door calls only]
    aa --> ev[Dispatch events]
    ev --> out([return result])

    handle -. any error .-> rb[Rollback]
    flush -. any error .-> rb
    commit -. any error .-> rb
    den --> rb
    nf --> rb
    rb --> fu[Run follow-ups, if the<br/>error carries any]
    fu --> audf[Audit: denied or failed]
    audf --> rel2[Release request session]
    rel2 --> re([error propagates])
```

## 1. Check the action is served

`_ensure_available` refuses an action whose `requires` features are off or whose `excluded_by`
feature is on, with a `ConfigurationError`. The doors only expose served actions, so this guards code
that calls `run_action` directly.

## 2. Validate

The raw input is validated against the action's input model (Pydantic). A failure is `InvalidInput`
(`422 validation_error`) with `details` listing where and why. The details hold no submitted values
and no exception objects, because a value may be a password. Nothing has been attempted yet, so this
is not audited.

If an audit sink is installed, the validated input is dumped to JSON now, before `handle` can change
anything. That dump is what the audit entry will hold. With no audit sink, nothing is dumped.

## 3. Open the context

`open_context` builds the `Context` that `handle` receives as `ctx`
([`_context.py`](https://github.com/moluwole/Bast/blob/main/src/bast/_context.py)). It carries the
actor, the organization id, the `via` value and the action name as its label. With the `database`
feature on, it holds the transaction (see [Transactions and events](transactions-and-events.md)).

Two settings of the context matter here:

- **Read-only** when the action declares `mutates = False`. An insert, update or delete in it raises a
  `ConfigurationError`, and the context records that a write was refused.
- **Events deferred.** `ctx.emit(...)` appends to a list. Nothing is delivered yet.

The whole block runs under `asyncio.timeout(timeout)`. Only the job runner passes a `timeout`. REST
and GraphQL pass none, so Bast puts no time limit on a request action. Put one in front (see
[limitations](../limitations.md#operations)).

## 4. Load the record parameters

Each parameter typed as a model has an `<name>_id` field in the input. The pipeline loads those
records through the record hook of the `database` feature. The load applies the organization filter
and the model's scopes, so a record outside the caller's reach is `NotFound`, the same as one that
does not exist. [Tenant isolation](tenant-isolation.md) explains why.

An optional record parameter that was not given is `None`. If the action takes a record parameter and
the `database` feature is off, the load raises a `ConfigurationError`.

## 5. Check the policy

`policies.check(spec.policy, actor, first)` runs the action's named policy
([`policies.py`](https://github.com/moluwole/Bast/blob/main/src/bast/policies.py)).

**The policy sees the first record parameter only.** That record is the action's resource: it is what
the policy is called with and what the audit entry names. This holds even when that parameter is
optional and absent, in which case the policy gets `None`. Further record parameters are loaded with
the same organization filter and scopes, but no policy runs on them. If an action moves a note
between two notebooks, the policy sees one of them. Check the other in `handle`.

A policy that returns false ends the action with `PolicyDenied`. An unregistered policy never gets
this far: the build refuses it. [Authentication and policies](auth-and-policies.md) covers how
policies are evaluated.

## 6. Run `handle`

`handle(ctx, **records, **values)` is called with the loaded records and the remaining input values.
Whatever it raises goes to the failure paths below.

## 7. Flush and render

REST passes a `render` function (the serializer) unless the response is `204`. The pipeline then:

1. Flushes pending changes, so the response shows stored rows: ids, timestamps and `onupdate` values.
   The flush runs under the same checks as the commit would.
2. Calls `render(result)` inside the action's context, before the transaction ends.
3. Takes the id of the returned record for the audit entry, but only after the render succeeded.

A result that cannot be rendered fails the action like any error in `handle`: it is rolled back and
audited as `failed`.

For a mutation, GraphQL passes a `render` that builds its answer and checks each value the client selected, so
[a result GraphQL cannot send](../how-to/rest-and-graphql.md#when-graphql-cannot-send-a-mutations-result) is rolled
back too. Relation fields are loaded after the commit and are not part of the check. For a query it passes none and
builds the answer after `run_action` returns.

## 8. Commit

Leaving the context commits the transaction. A write the database rejects (a unique, foreign-key or
check violation, or a value out of range) is turned into `InvalidInput` by the session provider's
`translate_error`. The database's own message is never shown, because it can quote table names and
values.

## 9. Audit

After the context has exited, committed or rolled back, `record_audit` hands one entry to the audit
sink ([`audit.py`](https://github.com/moluwole/Bast/blob/main/src/bast/audit.py)). The entry is
written after the action's transaction ends, so it never competes with it for locks. With no `audit`
feature, nothing is written.

| Outcome | When |
|---|---|
| `succeeded` | The action completed. |
| `denied` | A `PolicyDenied`, at any point. |
| `failed` | Any other exception, cancellation included. The error column holds the exception's class name. |
| `unknown` | The call was cancelled while its transaction was being committed, and the database did not say in time whether it was saved. |

A cancellation that arrives once the `COMMIT` is sent is held back until the database answers, 5 seconds at most. A commit
that succeeds is audited `succeeded` and its events are dispatched, for 5 more seconds at most before they are left to
finish on their own; then the cancellation propagates. An app that stops waits up to 10 seconds for what was left. See
[cancelled during the commit](../features/database.md#cancelled-during-the-commit).

An action is audited when it mutates (the default) or sets `audit_reads`. Two cases differ. A
read-only action that tried to write is audited as `failed` anyway. A job's every attempt is audited,
including one whose record is gone by the time it runs. For REST and GraphQL, invalid input and a
record that is not found while loading are not audited, because nothing was attempted yet.

**The write is shielded from cancellation.** A client that disconnects mid-write does not lose the
entry.

**Auditing fails closed.** If the entry for a failed or denied action cannot be written, the failure
to write it surfaces in place of the original error. The exception is a cancellation: it still
propagates, and the audit failure is logged. For a succeeded action, the entry is written after the
commit, so a failing audit write cannot undo the change: the caller gets the error although the change
is stored. That is the trade of writing the entry after the commit instead of inside it. It is listed
as a consistency edge on the [transactions and events](transactions-and-events.md) page.

### What an entry holds

The entry records the actor, organization, action name, `via`, record id, outcome, error class, the
inputs and the client address. Every entry is built by `bast.hooks.audit_record`, which applies the app's
policy before the entry reaches any audit sink, the database sink or a custom one installed through
`bast.hooks`. The inputs are cleaned twice for secrets, in one internal kernel helper, `audit_inputs` in
`_redaction.py`, which is not public API; then the app's personal-data keys
([`audit_redaction`](../features/audit.md#personal-data)) are removed, masked or hashed, and the address is
kept, shortened or dropped (`AUDIT_CLIENT_ADDRESS`).

- **Hidden fields.** The value of every `field(hidden=True)` of the action's models is replaced by
  `[redacted]`. Bast finds them by name at any depth of the inputs, whatever the field is called
  ([`_redaction.py`](https://github.com/moluwole/Bast/blob/main/src/bast/_redaction.py)). "The action's
  models" are its resource, its record parameters' models, and every model whose generated input
  model is validated anywhere in the input. A non-hidden key that shares a hidden field's name is
  redacted too: over-redacting is safe, leaking is not.
- **Key patterns.** Bast redacts any key whose name matches `password`, `passwd`,
  `secret`, `token`, `authorization`, `api_key` (or `api-key`, `apikey`), `credential`, `cookie`,
  `private_key` (same variants) or `session`, ignoring case.

An input field that holds a secret, is not marked `hidden` and has a name that matches none of those
patterns reaches the audit sinks, and is stored in the audit log, as it was sent. Mark such fields
`hidden=True`. A hidden field is redacted whether or not it is read-only; `read_only=False` is
needed only for a generated create or update, or `Model.input_model()`, to accept the value, not for
redaction. It also lets anyone allowed to update replace the value.

## 10. Release, after-action hooks, then events

On success, `_release_request` returns the request session's connection to the pool. Then, for a call a
door served (`rest`, `graphql`, `tool`, `websocket`, `page`; never `internal` or `job`), the app's
[after-action hooks](../actions.md#after-action-hooks) run, each in a writable context of its own. Only
then are the events dispatched, the action's first and then the hooks', so a slow event handler does not
hold a database connection.

A hook is audited as a follow-up is: `succeeded` under its name if it wrote, nothing if it did not,
`failed` with the error class if it raised. An ordinary exception in a hook is logged on the
`bast.after_actions` logger, the next hook runs, and the action's result is returned unchanged. The hooks
of one call share one time limit (5 seconds); the one running when it ends fails with `TimeoutError` and
the rest are skipped. A cancellation is audited and propagates, after the events of the action and of the
hooks that committed are dispatched. A read-only action audited `failed` for a write it caught runs no
hooks.

Plain events are in-process and run in registration order (a handler registered with `queued=True` is
queued as a job instead, see [durable handlers](../features/events.md#durable-handlers)). A handler that
raises is logged and swallowed: it never changes the result of the committed action. Events are not
durable. If the process dies between the commit and the dispatch, they are lost. Use a [job](jobs.md) for
work that must happen.

## Failures

| Where it fails | What happens | Audited |
|---|---|---|
| Input invalid | `InvalidInput`; no context is opened | No |
| Record not found or out of scope | `NotFound` | No (jobs: yes) |
| Policy denies | Rollback, `PolicyDenied` | `denied` |
| `handle` raises | Rollback, the error propagates | `failed` |
| Read-only action writes | Rollback, `ConfigurationError` | `failed`, even without `audit_reads` |
| Render fails | Rollback, the error propagates | `failed` |
| Commit rejected | Rollback; a data error becomes `InvalidInput` | `failed` |
| Time limit (jobs only) | Cancelled, rollback, `TimeoutError` | `failed` |
| Cancellation | Rollback, `CancelledError` propagates | `failed`, shielded |
| Cancellation during the commit | Waits for the database's answer, then `CancelledError` propagates ([details](../features/database.md#cancelled-during-the-commit)) | `succeeded`, `failed` or `unknown` |

In every failure after validation, the request session is released after the audit step, whatever
the audit write did. The "Audited" column applies when the action mutates or sets `audit_reads`.

A refusal (a `BastError`, such as `PolicyDenied`) raised by a `TaskGroup` child reaches the pipeline inside
an exception group. When it is the only error in the group, the pipeline treats it as itself: the door
answers its status and code, the audit records its class, and a job gets its park or retry decision. The
group stays visible as its `__context__`. A group of several errors, or of one that is not a refusal,
stays the group.

### Follow-ups

An error can carry follow-up work that must run even though the action rolled back. The pipeline
takes them as the error leaves the action's context, and runs them after the rollback, each in a
context of its own that commits. Refresh-token reuse detection works this way: it revokes the session
while the request that found the reuse still fails. Without a follow-up, the revocation would be
rolled back with everything else.

`FollowUp` and the `after_rollback` mechanism are **internal** (see [extension
points](extension-points.md#internal-may-change)). Facts that matter when you read the audit log:

- The follow-ups of one failed action share a budget of at most 30 seconds, and at least 5 seconds
  even if the action used up its own limit.
- Each follow-up is audited: `succeeded` if it wrote, `failed` with the error class if it raised.
- An ordinary exception in a follow-up is logged, and the next one runs. A cancellation is audited and
  propagates, and the remaining follow-ups are skipped and logged as skipped.
- A follow-up or hook cancelled while it was being committed is audited as an action is: `succeeded`, `failed` or `unknown`.
- The events that committed follow-ups emitted are dispatched, even when a later follow-up is
  cancelled.

## The `via` values

`via` says which door started the action. It is stored on the context and in the audit entry.

| Value | Set by |
|---|---|
| `rest` | The REST door |
| `graphql` | The GraphQL door |
| `job` | The job runner, for each attempt |
| `internal` | Code that opens `bast.context(...)` itself, and Bast's own caller lookups for auth and organizations |
| `tool` | The MCP tool door ([`mcp` feature](../features/mcp.md)) |
| `websocket` | The WebSocket door ([`realtime` feature](../features/realtime.md)), for each `call` message |

## Consequences

- **A policy cannot be skipped by the door you choose**, because all doors call the same function.
  What a policy does not cover is whatever `handle` does with records it did not receive as record
  parameters.
- **The audit entry is not part of the action's transaction.** That keeps lock waits short. It also
  means the entry and the change are two writes, and the failure table above is the contract.
- **Rendering before the commit** keeps rows from living across the commit round trip. The cost is a
  few tens of microseconds more transaction time
  ([performance](performance.md#what-the-measurements-changed)).
- **A mutating action with no audit sink is not audited.** Turn `audit` on if you need the trail.

## Related

- [Transactions and events](transactions-and-events.md) for the session and the commit.
- [Authentication and policies](auth-and-policies.md) for step 5.
- [Tenant isolation](tenant-isolation.md) for step 4.
- [Errors reference](../reference/errors.md) for each error's status and code.
