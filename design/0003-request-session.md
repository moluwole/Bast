# 0003 — One database session per request

- **Status:** Draft
- **Date:** 2026-12-03
- **Builds on:** [0001 — Bast 2.0 Core](0001-core.md) and 0002 Phase 1 (opt-in modules). Every 0001 guarantee listed under "Guarantees" holds unchanged.

## Why

The owner's bar is that Bast beats a typical-team FastAPI app doing the same work (0002 §9). The first benchmark ladder shows Bast behind from rung 2 up. At rung 5, 41% of the time goes to working out who the caller is.

Today a REST request with database, auth, organizations and audit on opens **four** database sessions, one after the other. Each one checks out a connection from the pool and runs its own begin and commit:

1. the `auth` caller step: a read-only lookup of the user;
2. the `organizations` caller step: a read-only lookup of the membership;
3. the action: load the records, then the action's own writes;
4. the audit entry, in its own transaction after the action has ended (R11).

The FastAPI app does the same work in one session: one transaction for the reads and the action, then one for its audit row.

## Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| A. One shared read-only lookup for all caller steps | Saves one session and transaction; two queries remain | Not chosen |
| B. A, plus one joined user-and-membership query | Removes most of the caller cost with no pipeline change | Not chosen (Claude's recommendation) |
| **C. One session per request: the caller is resolved inside the action's own transaction** | Biggest saving; touches the pipeline's transaction handling, so every guarantee must be re-shown | **Chosen by owner** |

## Design

**The request session.** The database feature's `SessionProvider` gains `request()`, an async context manager that the doors open around one action call. It checks out one session, begins one transaction, and marks itself as the active request session in a contextvar. Without the `database` feature no provider exists, and the doors behave exactly as today.

**Contexts join it.** While a request session is active, `SessionProvider.scope(ctx, …)` does not open a session. Instead it makes `ctx` the session's owning context: the flush and execute listeners already read the owner from `session.info`, so read-only checks, write detection and the R10 tenancy checks all apply to the phase that is running. Each context keeps its own `read_only`, actor, organization and label. Outside a request session, for example `bast.context()` in scripts, code-level `run_action` calls and jobs later, `scope` works exactly as today.

**Phases inside one REST request:**

1. **Caller steps.** These run in `lookup` contexts (system actor `auth`, read-only) that join the request transaction. Nothing is committed.
2. **The action.** `run_action` opens the action's context, which joins the same transaction and **owns its end**. When the action context exits, the transaction is committed, or rolled back on any error, exactly where 0001 committed or rolled back. Input validation still happens before anything is loaded.
3. **The audit entry.** This is written after the action's transaction has ended (R11). It uses a **second transaction on the same session**, so there is no second pool checkout. The `AuditSink` is given the request session when one is active; otherwise it opens its own, as today.
4. **Events.** These are dispatched after the audit entry, as today.

**Refused callers.** If a caller step raises, the request transaction is rolled back; it has written nothing, because lookups are read-only. `audit_refused_caller` then writes its "denied" entry in the second transaction, as in step 3. The response and the audit entry are unchanged.

**GraphQL.** A GraphQL request can run several root fields at the same time. A database session must not be shared between concurrent tasks, so GraphQL keeps one session per root field. Its caller resolution, which is already cached once per request, runs in **one** shared lookup for all caller steps (approach A). So GraphQL gains A, and REST gains C.

**The organizations step** keeps its own query but no longer opens a session: it joins the request session. A joined user-and-membership query (approach B) stays available as a later step if the ladder still shows a gap.

## Guarantees (unchanged, each with a test that already exists or is added)

- **R10, tenancy at the flush boundary.** This is checked against the owning context, which is the action's while the action runs. Lookups run with no organization and are read-only.
- **Read-only actions cannot write.** The action's context owns the session while it runs, and a write in a lookup phase is refused as today.
- **R11, audit after the action's transaction ends.** The audit uses a second transaction, so a rolled-back action still gets its "failed" entry.
- **Exactly one audit entry per mutating action.** Succeeded, denied and failed are each written once. Refused callers keep their entry.
- **R14, public actions.** These ignore the organization header and run in no organization.
- **R6, error translation.** Only the pipeline turns database errors into `InvalidInput`.
- **`bast.context()` and code-level `run_action`.** Outside the doors these behave exactly as today.
- **Off costs nothing.** Without `database` there is no request session, and the kernel still imports no SQLAlchemy.

## Verification

- Session and transaction counts per REST request, checked with engine event listeners:
  - one connection checkout per request at every rung;
  - one transaction for the action (two with audit on);
  - the same for a refused caller.
- The whole existing suite passes on SQLite and Postgres 16, unchanged.
- The benchmark ladder is re-run for rungs 2–5, and the results are recorded in `bench/RESULTS.md` next to the Phase 1 run.

## Left to the builder

- Where the contextvar lives and how `request()` is entered by the REST door.
- How the audit sink receives the request session (an optional argument or the contextvar).

**Claude's call:** the order of checks stays as in 0001: caller first, then input validation. A bad token still wins over a bad body, so the error a client sees for a given request does not change. The cost is that a request with invalid input still checks out a connection.
