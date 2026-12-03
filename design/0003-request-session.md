# 0003 — Faster caller resolution

- **Status:** Accepted; step 1 and step 2 implemented (step 2 taken on the step-1 ladder, see below)
- **Date:** 2026-12-03
- **Builds on:** [0001 — Bast 2.0 Core](0001-core.md) and 0002 Phase 1 (opt-in modules). Every 0001 guarantee holds unchanged.

## Why

The owner's bar is that Bast beats a typical-team FastAPI app doing the same work (0002 §9). The first benchmark ladder shows Bast behind from rung 2 up. At rung 5, 41% of the time goes to resolving the caller.

Today a REST request with database, auth, organizations and audit on opens four database sessions, one after the other. Each session checks out a connection from the pool and runs its own begin and commit:

1. the `auth` caller step, a read-only lookup of the user (plus the user's app-wide roles when organizations is off);
2. the `organizations` caller step, a read-only lookup of the membership;
3. the action itself;
4. the audit entry, written after the action's transaction ends (R11).

The FastAPI app does the same work in one session.

## Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| A. One shared read-only lookup for all caller steps | Saves one session and one transaction; two queries remain | Part of B |
| **B. A, plus one joined query for the caller** | Removes most of the caller cost with no change to the pipeline's transactions | **Step 1, chosen by owner** |
| C. One session per request: the caller is resolved inside the action's own transaction; audit uses a second transaction on the same session | The biggest saving, but it touches the pipeline's transaction handling, so every guarantee must be re-shown | **Step 2, only if the ladder still shows a gap after B (owner)** |

## Step 1: approach B

**One lookup for all caller steps.** When the `database` feature is on, the doors wrap all caller steps in one read-only `lookup` context: one session, one transaction. The steps' own `lookup()` calls join the open one instead of opening another. A step run on its own, as tests and `resolve_request` do, still opens its own lookup.

**One query for the caller.** The steps keep the same rules and errors, but get the data with fewer round trips:

- **Organizations off, bearer token:** the user and their app-wide roles come back in one query (user left-joined to `user_roles`).
- **Organizations on, bearer token and an organization header:** the user and their membership role in that organization come back in one query (user left-joined to `memberships` for that organization). The `organizations` feature supplies this query. The `auth` step never imports anything from organizations; the organizations feature extends the auth step's user lookup through a small hook.
- **API keys:** unchanged, one query.

**Who checks the account (ruling R2).** With organizations on, the `auth` step leaves the user's account unchecked (`Caller.pending_user_id`) for the `organizations` step, which checks it in the same query as the membership. It does so only inside the doors' fold (`run_caller_steps`, which sets `user_check_deferred()` for its duration and refuses a caller still pending at its end). The exported `AuthStep`, called any other way, checks the account itself and never returns a pending caller; `resolve_request` refuses one.

**Behaviour stays the same, including which error wins:**

- A bad, expired or inactive-user token is still `Unauthenticated` before the organization header is even looked at.
- A malformed or duplicated organization header is still `InvalidInput`.
- A user who is not a member is still refused with `CallerDenied` and audited when refused.
- R14 (public actions resolve credentials with the organization header stripped) is unchanged.

**GraphQL** already resolves the caller once per request and caches it. It gets the same single lookup and the same joined queries.

## Step 2: approach C

C was to run only if, after step 1, the ladder still showed Bast behind FastAPI. It did: the step-1 ladder (`bench/RESULTS.md`, "Caller resolution, step 1") had Bast behind on requests/s in every row at rungs 2–5, by 4% to 19%, and ahead on both measures in none. So step 2 was taken. Its design is as follows.

- **One session per REST request.** The REST door opens it, and caller lookups and the action share one transaction.
- **The action's context owns the commit.** It commits or rolls back exactly where it does today.
- **The audit entry gets a second transaction on the same session**, after the action's transaction ends, so R11 still holds.
- **Refused callers:** the transaction is rolled back, then the "denied" entry is written as today.
- **GraphQL** keeps one session per root field, because root fields run concurrently.
- **Outside the doors nothing changes.** `bast.context()` and code-level `run_action` behave exactly as today.
- **The body is read before the request session opens (ruling R1).** The REST door buffers a body-carrying request's body before it takes a connection, so a client that sends its body slowly never holds one; this is what FastAPI does too. The body is still parsed after the caller is resolved, so precedence is unchanged (a refused caller is refused before its input is looked at). The cost: an unauthenticated request's body is read before it is refused.
- **The connection is returned before events (release before events).** Once the action's audit entry is written (succeeded, failed or denied), the pipeline releases the request session (`SessionProvider.release_request`) and only then dispatches the action's events. An event handler never holds the request's connection, and one that opens `bast.context()` needs only its own; nothing after the audit holds it.
- **Nothing is shared through the identity map.** The caller lookup's records are expunged when the lookup ends and the action's when it ends, as closing their own sessions would: the action loads fresh instances, and event payloads and the result are detached.

Step 2 had its own plan and review.

## Verification (step 1)

- New tests count connection checkouts, transactions and SQL statements per REST request at each relevant feature set, using engine event listeners:

  | Features on | Request | Checkouts | Lookup queries |
  |---|---|---|---|
  | database + auth | bearer token | 1 for the lookup, plus the action's own | 1 |
  | database + auth + organizations | bearer token with organization header | 1 for the lookup, plus the action's own | 1 |

- The existing suite passes on SQLite and Postgres 16. This includes every caller-resolution and refused-caller test, unchanged.
- The ladder is re-run for rungs 2–5, and the results are recorded in `bench/RESULTS.md` next to the Phase 1 run. The decision on step 2 is taken from those numbers.

## Verification (step 2)

- `tests/test_request_session.py` counts checkouts and transactions over a whole REST request (every checkout and BEGIN on the engine):

  | Request | Checkouts | Transactions |
  |---|---|---|
  | mutating action, with the audit log | 1 | 2 (caller lookup and action; then the audit entry) |
  | mutating action, without the audit log | 1 | 1 |
  | read-only action | 1 | 1 |
  | refused caller (non-member, inactive user) on a mutating action | 1 | 2 (the lookup, rolled back; then the "denied" entry) |
  | refused caller whose token does not decode | 1 (the "denied" entry's) | 1 |

- The same file covers the review focus: a context opened inside an action's `handle` keeps its own session and commits on its own; an action that raises after writing is rolled back and audited "failed"; a cancelled request returns its connection; a 422 after a successful lookup closes the session with no audit entry; a slow body holds no connection; an event handler holds no request connection; the action never reuses a lookup's record; GraphQL and `bast.context()` keep step 1's counts.
- The existing suite passes on SQLite and Postgres 16, unchanged. The ladder was re-run for rungs 2–5 (`bench/RESULTS.md`, "Caller resolution, step 2").

## Amendment: the connection is pinned only for the audit entry (rung 2 work)

Approved by the owner with the rung 2 fixes (`bench/RESULTS.md`, "Rung 2: request overhead"). Step 2 pinned the request session to one connection, checked out when the session was first used, and began its transaction explicitly. The pin's purpose is the audit entry: it is written in a second transaction after the action's, and it must follow on the same connection. Without an audit hook nothing runs on the session after the action's transaction, so the pin is not needed for correctness, and dropping it is a trade-off rather than a free win: it saves a round into SQLAlchemy and connection churn per request (higher requests/s, lower p50), but holding connections only for the transaction gives a longer tail under pool contention, like FastAPI's session-per-request (the rung 3 and 4 list p99 in `bench/RESULTS.md`). The owner chose the throughput.

- **With an audit hook installed:** unchanged. The session is pinned to one connection; the audit entry follows on it.
- **Without one:** the session is bound to the engine. Its one transaction takes the connection with its first statement and returns it at its end. The caller lookup and the action still share that one transaction, so a request still checks out at most one connection.
- **No explicit BEGIN in either case:** the transaction begins with the first statement, as SQLAlchemy's sessions do. A request whose caller lookup and action run no SQL opens no transaction, and without an audit hook checks out no connection.

Counts, added to the step 2 table (`tests/test_request_session.py`, `tests/bench/test_ladder_request_cost.py`):

| Request | Checkouts | Transactions |
|---|---|---|
| action that runs no SQL, without the audit log | 0 | 0 |
| action that runs no SQL, with the audit log (read-only, so not audited) | 1 | 0 |
| ladder rung 2 list and approve (Bast and its FastAPI twin alike) | 1 | 1 |

## Amendment: the REST answer is rendered before the commit (rung 2 work)

Approved by the owner with the rung 2 fixes (`bench/RESULTS.md`, "The list's remaining gap: garbage collection"). The REST door used to write its JSON after the pipeline had committed, so the records a list loaded stayed alive across the COMMIT round trip; under load they filled the young GC generation. Now `run_action` takes an optional `render`, and the REST door passes its JSON writer:

- **Order inside the action's context:** `handle` returns, pending changes are flushed (as the commit would, under the same tenancy checks and with the same error translation), the result is rendered, then the transaction commits. The answer therefore shows the stored rows: ids, timestamps and `onupdate` values of records added or changed without `save()` included.
- **New failure mode:** a result that cannot be rendered fails the action like any other error in it. It is rolled back and audited "failed" (with no record id, since that row was rolled back), and the client gets a 500. Before, the change was committed and the client got a 500 anyway.
- **Trade-off:** the transaction, its connection and any row locks it took (an approve's `UPDATE`) are now held through the serialization, as in FastAPI's session-per-request. Serialization is in-memory work of tens of microseconds, but a lock is held that much longer.
- GraphQL and code-level `run_action` are unchanged: they pass no `render`.
