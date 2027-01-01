# Transactions and events

This page says what one action's transaction covers, when the database connection is taken and
returned, and what happens to side effects that are not part of the transaction: the audit entry,
events and queued jobs. If you need to reason about "what if the process dies here", start with the
[table of edges](#consistency-edges).

Source: [`database/session.py`](https://github.com/moluwole/Bast/blob/main/src/bast/database/session.py),
[`database/engine.py`](https://github.com/moluwole/Bast/blob/main/src/bast/database/engine.py),
[`database/dialect.py`](https://github.com/moluwole/Bast/blob/main/src/bast/database/dialect.py),
[`_context.py`](https://github.com/moluwole/Bast/blob/main/src/bast/_context.py),
[`events.py`](https://github.com/moluwole/Bast/blob/main/src/bast/events.py).

## One action, one transaction

An action runs in one `Context`. With the `database` feature on, the context holds one session and one
transaction. It commits when `handle` (and the render step) finish without an error, and rolls back on
any error, cancellation included.

A statement the database refuses finishes the transaction, whatever sent it and whichever database it is: the work
before it is rolled back, and every later use of the session, its commit included, raises `TransactionRolledBack`.
So a `try` in `handle` that swallows a refusal does not turn it into a success. The databases differ here if left alone:
PostgreSQL fails the transaction and then answers its `COMMIT` with a silent rollback, the others drop only the
statement, and a deadlock drops everything on all but PostgreSQL. A listener on the driver's errors marks the
transaction, and the session rolls it back before it is used again
([`database/rolled_back.py`](https://github.com/moluwole/Bast/blob/main/src/bast/database/rolled_back.py)).

A savepoint, `async with ctx.session.begin_nested():`, takes a refusal for itself: only the block is undone, and a block that
caught the refusal itself raises as it ends. Open it on
the session, as here: one your code writes in SQL (`SAVEPOINT x`) is unknown to the session, and a refusal inside it
finishes the whole transaction. A value that Bast's own check refuses never reaches the database, and finishes nothing.

The one exception is a job that loops with [`ctx.chunks`](../features/jobs.md#chunked-commits): its
context commits after each chunk, dispatches that chunk's events, and goes on in a new transaction on
the same session. An error then rolls back only the chunk in progress.

Without the `database` feature there is no session, and no transaction.

### Writes are noticed, not declared

The session watches what runs. Every statement sent on the context's connection is checked, whatever
sent it: a model save, `ctx.session.execute(...)`, or the session's own connection
(`(await ctx.session.connection()).execute(...)` or `.exec_driver_sql(...)`). A write marks the context
as having written. In a read-only context (an action with `mutates = False`), it is refused with a
`ConfigurationError` before it runs. This is how `mutates = False` is enforced rather than trusted.

Textual SQL is read fail-safe: only what is recognisably a read counts as one. That is a single
statement starting with `SELECT`, `WITH`, `VALUES`, `TABLE`, `SHOW`, `EXPLAIN` or a read-only SQLite
`PRAGMA`, or a savepoint (`SAVEPOINT x`, `RELEASE x`, `ROLLBACK TO x`: how `begin_nested` works), with
no write word anywhere outside its literals and comments. So `WITH x AS (INSERT ... RETURNING id) SELECT ...`,
`EXPLAIN ANALYZE DELETE ...`, `SELECT ... INTO`, a row lock (`FOR UPDATE`, `FOR SHARE`, or on SQL Server a hint that
holds a lock until the transaction ends, such as `WITH (UPDLOCK)`) and
`SELECT 1; CALL p()` are all writes. So is any other transaction control (`COMMIT`, a bare `ROLLBACK`,
`BEGIN`, `START TRANSACTION`): a read-only context cannot end its own transaction and carry on outside
it. On PostgreSQL, functions that change the session beyond the transaction or reach outside it
(`set_config(..., false)`, session advisory locks, `dblink`) count as writes too. The SQL is read with
the rules of the database it runs on (where its literals, quoted identifiers and comments begin and
end); a comment nested in a block comment is not read on trust, and counts as a write.

On PostgreSQL the database enforces it too: a read-only context's transaction is a `READ ONLY`
transaction. That catches what no reading of the SQL can, such as a function that writes
(`SELECT nextval('s')`, a procedure called from a `SELECT`). PostgreSQL's refusal becomes the same
`ConfigurationError`. With asyncpg it costs nothing: the transaction begins as `BEGIN READ ONLY`, and a
REST request's or MCP tool call's caller lookup begins it that way when its action is read-only. (A
read-only context that joins a transaction already running read-write sends one
`SET TRANSACTION READ ONLY`. An engine set to `AUTOCOMMIT` has no transaction to make read-only: only
the statement check applies there.)

A write is noted before it runs, so a context whose write fails (a constraint violation, say) still
records its audit entry, as `failed`.

## The request session and the connection

For a REST request, the door opens one request session that the caller lookup and the action share.
Its life, in order:

1. **Opened with no connection.** A request that runs no SQL (a `public` action, say) takes none.
2. **The caller lookup** runs on it. Its transaction begins with its first statement and stays open.
3. **The action** runs on the same session, in the same transaction, and commits or rolls it back where
   its own transaction would end. So the caller lookup and the action are one transaction. A request
   needs one connection, not two.
4. **The audit entry** is written on the same session after the action's transaction ended, in a
   transaction of its own. With the `audit` feature on, the session is pinned to one connection from
   its first use, so the entry follows on the same connection. Without `audit`, the transaction
   itself holds the connection, taken at its first statement and returned at its end.
5. **The session is released** once the entry is written, before the events are dispatched. An event
   handler never holds the request's connection and never needs a second one.

A failed action's follow-ups also run on the request session, each in a transaction of its own, after
the rollback. A refusal therefore never waits for a second connection while it holds one. This is what
keeps a request from deadlocking on a small pool.

Any context that does not join the request session opens its own session. That includes
`bast.context(...)` in a script or a handler, and a context opened inside `handle` while the action
owns the request session.

GraphQL differs here: each root field runs its own `run_action`. See [doors](doors.md#graphql).

### Pool settings and the connection

The pool is the engine's. Its size is `DATABASE_POOL_SIZE` (5) plus `DATABASE_MAX_OVERFLOW` (10); a
request waits `DATABASE_POOL_TIMEOUT` seconds (30) for a connection before it fails. Connections are
tested before use (`DATABASE_POOL_PRE_PING`) and replaced after `DATABASE_POOL_RECYCLE` seconds (1800).
SQLite keeps its own pool. See the [settings reference](../reference/settings.md).

## Isolation and locking

Bast does not set a transaction isolation level. Each database runs at its own default.

Two things Bast does set:

- **SQL Server must have `READ_COMMITTED_SNAPSHOT` on.** Without it a read waits on another
  transaction's uncommitted write, and a request can wait on itself. The app checks at start-up and on
  the first connection, and refuses to run with the command that fixes it.
- **A lock timeout, if you set `DATABASE_LOCK_TIMEOUT`.** It is applied to each new connection:
  `lock_timeout` on PostgreSQL, `LOCK_TIMEOUT` on SQL Server, `innodb_lock_wait_timeout` on MySQL and
  MariaDB (whole seconds, rounded up), `busy_timeout` on SQLite. Unset, the database's own default
  applies, and **SQL Server then waits forever**. Bast warns at start-up when it is unset on PostgreSQL
  or SQL Server. Other dialects get no statement.

A statement that times out waiting for a lock becomes `Busy`: `503` with a `Retry-After` header (1
second), not logged as a server error. Nothing was changed by that statement's transaction, which is
rolled back. A client may retry.

Where Bast itself needs a row lock, it takes it explicitly. The built-in auth actions lock the user
row (`FOR UPDATE`, or the table hint on SQL Server) before they issue or revoke tokens, in one fixed
order, so they cannot deadlock each other. Your own actions take no locks unless you write them to: lock a
model's rows with its query's [`for_update()`](../orm/bulk-and-locks.md#take-turns-with-a-lock), in a fixed order.

The built-in actions follow two lock orders, which never cross:

- **Invitations and members:** organization, then invitation, then user, then membership. `InviteMember`,
  `ResendInvitation`, `EditInvitation`, `CancelInvitation` and the delivery of a held invitation lock the organization row (`FOR NO
  KEY UPDATE` on PostgreSQL, so tenant rows that reference it are not blocked), then the invitation.
  `SuspendMember` cancels the invitations the member sent (`cancel_invitations_sent_by`, which locks the organization
  row itself) before it locks the membership.
  `RemoveMember`, `SuspendMember` and `ReinstateMember` lock the organization row before the membership, so a
  removal and an invitation in one organization take turns. `AcceptInvitation` locks the organization, the
  invitation and an existing account's user row, then writes the membership. One exception: soft-deleting a user
  locks the user, then the invitations they sent, without the organization.
- **Sign-in:** refresh token, then user. `Refresh` locks the token, then the user; `ChangePassword` revokes the
  tokens, then locks the user.

Accepting an invitation is public, so it checks the token, and verifies or hashes the password, before it
locks anything. An unknown, expired or cancelled token is refused there, without a lock. Under the locks it
checks again what may have changed meanwhile: that the invitation is still open, that an existing account is
still active, with the same address and password, and that nobody registered the address. It takes the locks
in a new transaction, so that it sees what other requests saved while it waited. If a [password
rule](../features/auth.md#password-policy) of yours wrote something first, the transaction stays the same, and
the write is saved or undone with the accept.

An invitation hook of your own runs with the organization and the invitation already locked. It may lock that
organization again (with `key_share=True`), then rows that come later in the order (a membership, your own tables),
never another organization or its invitations. See
[what a hook may lock](../features/organizations.md#extending-the-invitation-flow).
Bast gives you no optimistic-locking or version column. Two actions that read then write the same row
race, and the last one wins.

## The audit entry

The entry is a second write, after the transaction ended, so it is not atomic with the change. The
[pipeline page](action-pipeline.md#9-audit) has its rules. In short:

- A failed or denied action whose entry cannot be written surfaces the audit failure.
- A succeeded action whose entry cannot be written: the change is committed, and the caller sees an
  error.
- A cancellation does not lose an entry: the write is shielded.

If you need an audit trail that can never disagree with the data, Bast does not give you that: the
two are separate commits.

## Events

`ctx.emit(name, payload)` appends to a list on the context. `@on(name)` registers an async handler.
After the action is audited and the request session is released, the pipeline calls each handler for
each event, in the order the events were emitted and then in registration order.

What that means:

- **Events fire after the commit, and only on success.** A rolled-back action emits nothing.
  Follow-ups' events fire when the follow-up committed.
- **Plain handlers run in the same process, one after another,** in the request task. A slow handler slows
  the response, because the response is returned after the dispatch.
- **A handler's failure is logged and swallowed** (logger `bast.events`). It does not change the
  response and does not stop the other handlers.
- **Handlers have no context.** They run after the commit, with none open. A handler that needs the
  database opens its own `bast.context(...)`. The payload may be a model from a closed session, with only the
  relationships that the action's query loaded.
- **Plain events are at most once** (a queued handler is a [durable handler](#durable-handlers)). If the process dies between the commit and the dispatch, or a handler
  is cancelled, the event is never delivered. Nothing records that it was pending.

### Durable handlers

`@on(name, queued=True)` registers a handler that is meant to survive the process. `ctx.emit` encodes the
payload at once (a saved model as its name and id, anything else as plain JSON) and appends one internal
event, `bast.events.queued`, for each queued handler, after the event itself. A payload that cannot be
encoded raises `ConfigurationError` in the action, so the action rolls back.

After the commit, the built-in handler of that internal event takes over:

- **With `jobs` on**, it queues the handler's job as the emitter, in the emitter's organization. The job
  is audited per attempt, retried, and parked when it keeps failing. The worker decodes the payload and
  reloads a model by id in the job's context, so a record deleted in between parks the job as `failed`
  (`NotFound`) without calling the handler.
- **With `jobs` off**, it looks the emitter up again (a deactivated or removed user, or a lost
  membership, skips the handler with a warning), then runs the handler in-process, once, in a context
  opened as the emitter. A failure is logged and swallowed.

The gap is the same as for any job: a crash after the commit and before the queue write loses the event.
There is no outbox. Queued handlers have no ordering between them, or with plain handlers, and a direct
`bast.events.dispatch([(name, payload)])` call does not reach them: they are reached through
`ctx.emit`, or by passing `ctx.pending_events` to `dispatch` unchanged. See
[durable handlers](../features/events.md#durable-handlers).

### Events and jobs

Jobs are queued the same way: a handler registered by the `jobs` feature, run in the after-commit
dispatch. So a job is queued only for a change that committed. The other side of that promise is in
[jobs](jobs.md#where-a-job-can-still-be-lost): a crash between the commit and the queue write loses the
job. The delivery of the job once queued is at least once.

| | Events | Jobs |
|---|---|---|
| Delivered when | After commit, in the request process | After commit, by a worker process |
| Guarantee | At most once | At least once, once queued |
| Survives a crash after commit | No | No, if the crash is before the queue write |
| Retries | None | Per the job's `retries` and backoff |
| Visible state | None | Status, kept for `JOB_STATUS_RETENTION` seconds |

A [durable handler](#durable-handlers) is an event whose handler runs as a job, so it follows the job
column.

Choose an event for a light, loss-tolerant reaction (cache warm-up, a log line). Choose a job for work
that must happen, and write it to be safe to run twice.

## Consistency edges

| If the process fails... | Then |
|---|---|
| Before the commit | The change is rolled back. No audit entry, no events, no jobs |
| After the commit, before the audit write | The change is stored, with no audit entry. Events and jobs are not dispatched |
| After the audit write, before the dispatch | The change and the entry are stored. Events and jobs are lost |
| During the dispatch | Handlers that already ran have run. The rest are lost |
| After the job was queued | The job is delivered at least once |

Every row but the first is a case where the data changed and a side effect did not follow. Bast
chooses not to hide that behind a distributed-transaction promise it cannot keep. The structural fix, a
transactional outbox written inside the action's transaction, is not part of Bast.

## Related

- [The action pipeline](action-pipeline.md): the order of commit, audit, release and events.
- [Jobs](jobs.md): the queue, and where a job can still be lost.
- [Settings reference](../reference/settings.md): the pool and lock settings.
- [Known limitations](../limitations.md#data-and-databases).
