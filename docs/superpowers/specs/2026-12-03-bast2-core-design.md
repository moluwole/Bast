# Bast 2.0 — Core design

## Context

Bast (github.com/moluwole/Bast) is a Laravel-inspired Python web framework started in 2018 (Tornado + Jinja + Orator, `panther` CLI). Last real commit Dec 2019. Reviewing it showed a sound idea (Laravel-style developer experience in Python) on plumbing that can't be kept: per-app shared session keyed by `APP_KEY`, one HTTP method per URL, class-level mutable route list, missing-argument crashes, runtime `pip install` from models, no tests, and an abandoned ORM (Orator) underneath.

The owner wants to **revive Bast as a real product**: a framework other people adopt. Success in 12 months = **"both, team first"** — the owner's team ships real client projects on it first, then it opens up publicly once battle-tested.

Audience: full-stack solo builders, AI-app builders, and teams like the owner's. That team currently builds every backend as Django + Strawberry GraphQL + Celery with a separate web frontend, and rebuilds the same modules each time (accounts/access in 5/5 projects; audit in 3; notifications in 4; organizations/tenancy in 2–3; dashboards/reports in 4).

**What makes Bast 2.0 different:** define your domain once — models, actions, policies — and Bast serves it as **REST, GraphQL, and (later) AI tools**, through one pipeline that applies auth, tenancy, policy and audit identically whichever door a call comes through. AI matters in both directions: apps that *use* AI and apps that AI agents can *use*.

## Goals, non-goals, anti-goals

**Goals (Core)**
- Async-native ASGI framework, released as **Bast 2.0** in the same repo and PyPI name (1.x archived on a branch/tag).
- Bast-owned model declarations + Eloquent-style async query API.
- Standalone **Actions** hold all behaviour; **Policies** guard them.
- REST + GraphQL generated from models and actions.
- One **action pipeline**: authenticate → resolve organization → policy → run in transaction → audit → emit events.
- Built in: auth (users, roles, policies), multi-tenancy (organizations), audit log.
- The pipeline and action metadata (description, typed inputs/outputs) are designed so the AI tool surface (sub-project 3) can plug in without changes to Core.

**Non-goals (Core)** — handled by later sub-projects, in this order:
2. Jobs + `panther` CLI: background queue, scheduler, scaffolding, migration commands, **notifications**, **reports/dashboards** (subscribe to Core events).
3. AI tool surface: actions exposed as permission-checked MCP / function-calling tools.
4. AI module: LLM calls, streaming, RAG over models, agent workflows as jobs.
Also out of Core: server-rendered templates/views/static files (Bast 2 is headless), admin UI, file uploads, i18n, rate limiting.

**Anti-goals** (failure even if it technically works)
- Users having to write SQLAlchemy, Strawberry or Starlette code to do ordinary things — those are hidden engines.
- A policy check that can be bypassed by calling through a different door (REST vs GraphQL vs tool).
- An action that mutates data without an audit entry, or a query that leaks across organizations.
- Depending on a small, single-maintainer library for a load-bearing layer (the Orator lesson).
- Repeating the 2019 stall: Core grows until it never ships. Core must be usable by one real greenfield pilot project.

## Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| A. Layer on Django | Team can adopt incrementally, proven auth/admin/migrations; weak public identity, partial async | Not chosen |
| **B. New async-native framework** | Cleanest identity, best for streaming/agents; longer road, existing Django apps won't migrate | **Chosen by owner** |
| C. Framework-agnostic core, Django backend first | Team-first and future async; abstraction overhead | Not chosen (was Claude's recommendation) |

Consequence of B: "team first" means **one greenfield client project** is the pilot; existing projects stay on Django.

Model engine options: SQLAlchemy 2 hidden (chosen), Piccolo, Tortoise ORM, own ORM. Chosen for maturity, drivers, Alembic; kept out of the public API so it can be swapped.

Code style options: methods-on-models with actions (sketched first), explicit/manual routing, **separate layers (chosen)**: models are data only, behaviour lives in standalone Action classes.

## Decisions made by the owner
- Revive as a real product; success = team ships on it first, then public.
- Audience: solo full-stack + AI-app builders + teams like theirs.
- Scope: REST + GraphQL + AI, AI in both directions.
- Foundation: new async-native framework (B).
- Sub-project order: Core → Jobs + CLI → AI tool surface → AI module.
- Separate layers: models = data; standalone Actions; Policies.
- SQLAlchemy 2 (async) underneath, hidden.
- Batteries: audit log, multi-tenancy, notifications, reports all in 2.0 (audit + tenancy in Core; notifications + reports in sub-project 2 — Claude's placement, accepted).

## Language (owner decision)
Considered: Python on Rust-powered parts (chosen), hybrid Python API on a Rust engine via PyO3 (Robyn-style), all Rust (Axum + SeaORM + async-graphql). Owner's drivers were **performance + safety/reliability**. Chosen approach meets them by:
- **Performance:** run on Granian (Rust ASGI server); Pydantic v2 (Rust core) for validation/serialization; orjson for JSON. Benchmarks against FastAPI on the reference app are part of Core's verification. Any measured hot path (e.g. pipeline, serialization) may move to a Rust extension via PyO3 later without changing the public API.
- **Safety:** pyright strict across Bast and generated stubs; fully typed public API; Pydantic validation at every boundary (HTTP, GraphQL, tool calls); the design-level guarantees (tenancy, policy on every door, mandatory context, audit) enforced and tested.
Not chosen: hybrid (two-language maintenance, DB layer still Python) and all-Rust (loses the Python AI ecosystem and the team-first path, competes with Loco.rs).

## Developer-facing shape (illustrative, not final API)

```python
from bast import Model, Action, Context

class Order(Model):                 # data only
    customer: "Customer"
    total: Decimal
    status: Literal["pending", "approved", "rejected"] = "pending"

    class Meta:
        expose = ["list", "get", "create", "update"]   # opt-in CRUD

class ApproveOrder(Action):
    """Approve a pending order"""                     # description reused by REST docs, GraphQL, tools
    policy = "orders.approve"
    async def handle(self, ctx: Context, order: Order, note: str | None = None) -> Order:
        order.status = "approved"
        await order.save()
        ctx.emit("order.approved", order)
        return order

# query API
pending = await Order.where(status="pending").order_by("-created_at").get()
```

Generated surfaces for the above:
- REST: `GET /orders`, `GET /orders/{id}`, `POST /orders`, `PATCH /orders/{id}`, `POST /orders/{id}/approve`
- GraphQL: `orders`, `order(id)`, `createOrder`, `updateOrder`, `approveOrder`
- (Sub-project 3) tool: `approve_order(order_id, note)`

## Claude's calls (owner may override)
- HTTP layer on Starlette/ASGI; GraphQL via Strawberry; schemas/validation via Pydantic; migrations via Alembic. All hidden behind Bast APIs.
- Auth: JWT access + refresh tokens for frontends; API keys for machines and agents.
- Postgres-first; other databases best-effort.
- Audit entry records actor type (user / API key / AI agent), actor id, organization, action, inputs, result/outcome, timestamp.
- Core emits domain events in-process; sub-project 2 adds durable delivery.
- Python 3.12+; typed throughout; pytest suite from the first commit (testing was the never-finished milestone in 1.x).

## Settled after builder review (Claude's calls, owner may override)
- **Tenancy model:** one shared database, an `organization_id` on every tenant-scoped model, applied automatically by the query layer. Users can belong to many organizations; roles are assigned per organization. Models can opt out as `global` (reference data, the User table itself).
- **Policies are record-aware:** a policy receives the actor and, where relevant, the loaded record ("only the owner can approve"). Policies can also contribute a list scope, so generated REST/GraphQL lists return only what the actor may see, on top of org scoping.
- **Migrations ship in Core** as a minimal `bast migrate` / `bast makemigrations` wrapping Alembic, so the pilot never touches Alembic directly. Rich scaffolding (`panther create:*`) stays in sub-project 2.
- **Auth scope in Core:** register, login, refresh, logout, password hashing, password reset, and invite-to-organization. Email for reset/invites goes through a small pluggable mail sender (console + SMTP) in Core; sub-project 2's notifications replaces it. The User model is extendable. Social login/SSO later.
- **Guarantees outside the pipeline:** queries and saves always need a context. Inside an action it is implicit; outside (tests, scripts, future jobs) code must open an explicit context, e.g. `async with bast.context(org=..., actor=bast.system("seed-script")):`. With no context, the call raises. No unscoped, unaudited back door.
- **What gets audited:** every mutating action — succeeded, denied, or failed (with error class). Reads are not audited by default; actions can opt in.

## Pilot and cut line (owner: decide pilot later)
No pilot project chosen yet. Until then, Core's first-release cut line is set by a **reference app** built alongside it, modelled on the team's recurring domain: Organizations, Users (multi-org, per-org roles), Customers, Orders (belongs-to Customer, has-many OrderItems), plus an `ApproveOrder` action and a cross-model `Checkout` action. Must-haves are what that app needs: belongs-to / has-many relations, filtering + sorting + cursor pagination on lists, the auth flows above, full GraphQL coverage of exposed models and actions. The pilot is chosen before the 2.0 release and may move the cut line.

## Left to the builder
- Exact public API names and module layout.
- How policies are declared (string names vs classes vs callables), as long as one check serves all doors.
- REST conventions (pagination, filtering, error format) and GraphQL naming conventions.
- How organization is resolved per request (header, subdomain, token claim) — pick one default, allow override.
- Project layout produced for a new Bast 2 app.

## Next steps after approval
1. Commit this doc to the Bast repo at `docs/superpowers/specs/2026-12-03-bast2-core-design.md` on a new branch (per global rules: worktree + branch off the integration branch, never on `master`/`main`).
2. Write the implementation plan for Core (superpowers:writing-plans).
3. Pick the greenfield pilot client project before the 2.0 release.
4. Brainstorm sub-project 2 (Jobs + CLI, notifications, reports), then 3 and 4.

## Verification (for the eventual implementation)
- A sample app (Order/Customer, two organizations, two roles) exercised end-to-end through REST and GraphQL with pytest + an ASGI test client.
- Cross-door policy tests: the same forbidden action is rejected via REST and GraphQL.
- Tenancy tests: org A can never read or mutate org B data through any surface.
- Audit tests: every successful, denied and failed mutating action writes exactly one audit entry with the right actor type.
- Context tests: a query or save with no context raises; a `system` context works and is audited as such.
- Record-level policy tests: list endpoints (REST and GraphQL) only return records the actor's policy scope allows.
- Type safety: pyright strict passes on Bast and on the reference app.
- Performance: reference-app benchmark (e.g. oha/wrk) on Granian vs an equivalent FastAPI app; results recorded per release.
