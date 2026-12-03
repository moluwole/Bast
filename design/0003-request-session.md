# 0003 — Faster caller resolution

- **Status:** Accepted (step 1); step 2 is decided by measurement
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

**Behaviour stays the same, including which error wins:**

- A bad, expired or inactive-user token is still `Unauthenticated` before the organization header is even looked at.
- A malformed or duplicated organization header is still `InvalidInput`.
- A user who is not a member is still refused with `CallerDenied` and audited when refused.
- R14 (public actions resolve credentials with the organization header stripped) is unchanged.

**GraphQL** already resolves the caller once per request and caches it. It gets the same single lookup and the same joined queries.

## Step 2: approach C (conditional)

C runs only if, after step 1, the ladder still shows Bast behind FastAPI at rungs 3–5. Its design is as follows.

- **One session per REST request.** The REST door opens it, and caller lookups and the action share one transaction.
- **The action's context owns the commit.** It commits or rolls back exactly where it does today.
- **The audit entry gets a second transaction on the same session**, after the action's transaction ends, so R11 still holds.
- **Refused callers:** the transaction is rolled back, then the "denied" entry is written as today.
- **GraphQL** keeps one session per root field, because root fields run concurrently.
- **Outside the doors nothing changes.** `bast.context()` and code-level `run_action` behave exactly as today.

C would get its own plan and its own review once the step 1 numbers are in.

## Verification (step 1)

- New tests count connection checkouts, transactions and SQL statements per REST request at each relevant feature set, using engine event listeners:

  | Features on | Request | Checkouts | Lookup queries |
  |---|---|---|---|
  | database + auth | bearer token | 1 for the lookup, plus the action's own | 1 |
  | database + auth + organizations | bearer token with organization header | 1 for the lookup, plus the action's own | 1 |

- The existing suite passes on SQLite and Postgres 16. This includes every caller-resolution and refused-caller test, unchanged.
- The ladder is re-run for rungs 2–5, and the results are recorded in `bench/RESULTS.md` next to the Phase 1 run. The decision on step 2 is taken from those numbers.
