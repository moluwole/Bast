# Audit and events

An app records what it did in two places a test can read: the audit log, which says who did what, and
events, which tell other code that something happened. `bast.testing` asserts on both. The examples use
[`examples/memos`](https://github.com/moluwole/Bast/tree/main/examples/memos), a small app with the
`audit` and `mcp` features on, where members write memos and owners and admins approve them. This page
assumes the setup from [Testing a Bast app](index.md).

## The audit log

With the `audit` feature on, a mutating action writes an entry for each call, whatever came of it:
`succeeded`, `denied` (a policy or a caller refused), `failed` or `unknown` (cancelled during the commit, with no answer
from the database). `assert_audited` finds entries for an action and fails, with what it
did find, when there are none:

```python title="examples/memos/tests/test_audit.py"
--8<-- "examples/memos/tests/test_audit.py:audited"
```

`assert_audited(*, action, outcome="succeeded", actor=None, via=None, record_id=None, org=None, count=None)`
checks the entries for `action` against every filter you give, and answers the entries that match
(`AuditEntry` rows):

| Filter | Matches |
|---|---|
| `outcome` | `"succeeded"` (the default), `"denied"`, `"failed"` or `"unknown"`. |
| `actor` | An `Actor`, a `User` or a `TestApiKey`: the actor type and id on the entry. |
| `via` | The door: `"rest"`, `"graphql"`, `"tool"`, `"websocket"` or `"internal"`. |
| `record_id` | The id of the record the action worked on. |
| `org` | The organization, as an `Organization` or its id. |
| `count` | Exactly this many entries. Without it, at least one. |

```python title="examples/memos/tests/test_audit.py"
--8<-- "examples/memos/tests/test_audit.py:filters"
```

A call that a policy refuses is audited as `denied`, and an assertion for the default outcome fails
for it, so a test that checks both is exact:

```python title="examples/memos/tests/test_audit.py"
--8<-- "examples/memos/tests/test_audit.py:denied"
```

### Assert that nothing was audited

`assert_not_audited(*, action, outcome=None, actor=None, via=None, record_id=None, org=None)` fails,
listing them, when any entry matches. Its `outcome` is **any** unless you give one: "not audited at
all" is what the name says. That is the opposite default to `assert_audited`, which means a successful
entry unless told otherwise.

```python title="examples/memos/tests/test_audit.py"
--8<-- "examples/memos/tests/test_audit.py:not-audited"
```

A read-only action (`mutates = False`) is audited only if it sets `audit_reads = True`: see [Audit](../features/audit.md).

### When it fails

The `AssertionError` lists every entry for the action (up to 20, and how many more), says which of
the fields you asked for did not match on each, and names the filters you gave. A test that fails on
`via="graphql"` shows `via=rest` on the entry it found.

## Events

An action emits an event with `ctx.emit("memo.approved", memo)`, and the event is dispatched after
the transaction commits. `captured_events()` records every event dispatched in a block, built-in
events too, and handlers still run:

```python title="examples/memos/tests/test_events.py"
--8<-- "examples/memos/tests/test_events.py:events"
```

`CapturedEvents` has:

| Member | What it does |
|---|---|
| `names` | The name of each event, in the order dispatched. |
| `payloads(name)` | The payload of each event called `name`. |
| `assert_emitted(name, where=None, count=None)` | The payload of the last event `name` that `where` accepts (any, when not given). Fails, listing the events, when there is none, or when `count` is given and the number is not exactly that. With `count=0` it answers `None`. |
| `assert_not_emitted(name)` | Fails unless no event `name` was emitted. |

When an event has queued handlers (`@on(name, queued=True)`), `captured_events()` also records the
internal `bast.events.queued` entries, one per handler, after the event itself. Assert on your own event
name, or on `names` knowing the extra entries are there. See
[durable handlers](../features/events.md#durable-handlers).

Events are recorded after the commit, so a call that fails and rolls back emits nothing. A failure
lists the events by name and payload **type** only: a payload can hold what a message says (a reset
token, say), so it is never printed.

The `events` fixture records for a whole test, when a `with` block is awkward:

```python title="examples/memos/tests/test_events.py"
--8<-- "examples/memos/tests/test_events.py:fixture"
```

Under the hood both use `bast.events.observe(callback)`. It calls `callback(name, payload)` for every
event dispatched, whatever its name, before the handlers of that event, and answers a function that
removes the observer. An observer that raises is logged and swallowed, like a handler. Observers are not
part of the registry snapshot, so remove them yourself. You rarely need it in a test: it is what
`captured_events` is built on, and it is there for code that wants to watch events outside one.

## Related

- [Testing a Bast app](index.md)
- [Auth, policies and tenancy](auth-and-tenancy.md)
- [Audit](../features/audit.md)
- [Events](../features/events.md)
- [Testing reference](../reference/testing.md)
