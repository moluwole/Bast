# Architecture

This section is for engineers and architects who want to know how Bast works before they depend on
it: what runs when a request arrives, where the guarantees come from, and where they stop. It does
not teach you to build an app. For that, start with the [quickstart](../quickstart.md).

Every page here describes code that exists and links the source file it describes. Where the code
has a sharp edge, the page says so.

## The shape of Bast

Bast is a small **kernel** plus seventeen **features** that you switch on one by one in `config/app.py`.
A feature that is off does no work: its packages are not imported, it adds no per-request step and
it creates no tables. Both the kernel and the features are code in
[`src/bast`](https://github.com/moluwole/Bast/tree/main/src/bast).

The **kernel** is always present: settings, actions, policies, the action pipeline, the REST and
GraphQL doors, events, errors, contexts and the `panther` CLI. It knows nothing about databases,
accounts, organizations or the audit log. Each feature plugs into the kernel through a fixed set of
hooks in [`hooks.py`](https://github.com/moluwole/Bast/blob/main/src/bast/hooks.py) (internal, see
[extension points](extension-points.md#internal-may-change)). That is how the pipeline can be one
fixed sequence and still skip a step when its feature is off.

```mermaid
flowchart TB
    client([HTTP client]) --> granian[Granian<br/>ASGI server]
    granian --> bast["Bast app (app.py)<br/>Starlette routes"]

    subgraph kernel[Kernel, always present]
        direction TB
        rest["REST door<br/>rest.py"]
        gql["GraphQL door<br/>graphql.py"]
        doors["Shared door logic<br/>doors.py"]
        pipeline["Action pipeline<br/>pipeline.py"]
        specs["ActionSpec registry<br/>actions.py"]
        pol["Policies and scopes<br/>policies.py"]
        ev["Events<br/>events.py"]
        hooks[("Hooks<br/>hooks.py")]
    end

    bast --> rest
    bast --> gql
    rest --> doors
    gql --> doors
    doors -->|caller steps| hooks
    rest --> pipeline
    gql --> pipeline
    pipeline --> pol
    pipeline --> specs
    pipeline -->|session, records, audit| hooks
    pipeline --> ev

    subgraph features[Features, each opt-in]
        direction TB
        db["database<br/>database/, models/"]
        auth["auth<br/>auth/"]
        org["organizations<br/>organizations/"]
        audit["audit<br/>audit.py"]
        jobs["jobs<br/>jobs/"]
        mail["mail<br/>mail/"]
        storage["storage<br/>storage/"]
    end

    db -->|session, records| hooks
    auth -->|caller step, actor resolver| hooks
    org -->|caller step, actor resolver| hooks
    audit -->|audit sink| hooks
    jobs -->|job runtime| hooks
    mail -->|mailers| hooks
    storage -->|disks, signed-link routes| hooks
```

The diagram shows where each feature attaches, not every import. The arrows into the hooks box are
each feature's `install` step, run when the app is built
([`modules/`](https://github.com/moluwole/Bast/tree/main/src/bast/modules)).

## Module layout

| Path in `src/bast` | What it is |
|---|---|
| [`app.py`](https://github.com/moluwole/Bast/blob/main/src/bast/app.py) | The `Bast` ASGI app and what building it does ([Building the app](build.md)) |
| [`actions.py`](https://github.com/moluwole/Bast/blob/main/src/bast/actions.py) | `Action` and the `ActionSpec` every door is generated from |
| [`pipeline.py`](https://github.com/moluwole/Bast/blob/main/src/bast/pipeline.py) | `run_action`: the one sequence every action runs through ([pipeline](action-pipeline.md)) |
| [`rest.py`](https://github.com/moluwole/Bast/blob/main/src/bast/rest.py), [`graphql.py`](https://github.com/moluwole/Bast/blob/main/src/bast/graphql.py), [`doors.py`](https://github.com/moluwole/Bast/blob/main/src/bast/doors.py) | The two doors, and what they share ([doors](doors.md)) |
| [`policies.py`](https://github.com/moluwole/Bast/blob/main/src/bast/policies.py) | Named policies and per-model scopes |
| [`events.py`](https://github.com/moluwole/Bast/blob/main/src/bast/events.py) | In-process events, delivered after the commit; queued handlers run as jobs |
| [`_context.py`](https://github.com/moluwole/Bast/blob/main/src/bast/_context.py), [`actors.py`](https://github.com/moluwole/Bast/blob/main/src/bast/actors.py) | `Context`, `Actor`, and stored actor references (for jobs) |
| [`errors.py`](https://github.com/moluwole/Bast/blob/main/src/bast/errors.py) | The error classes, each with a code and an HTTP status ([errors](../reference/errors.md)) |
| [`settings.py`](https://github.com/moluwole/Bast/blob/main/src/bast/settings.py), [`config.py`](https://github.com/moluwole/Bast/blob/main/src/bast/config.py) | Environment settings, and the `config/` package ([settings](../reference/settings.md)) |
| [`crud.py`](https://github.com/moluwole/Bast/blob/main/src/bast/crud.py) | Generates CRUD actions from `Meta.expose` |
| [`hooks.py`](https://github.com/moluwole/Bast/blob/main/src/bast/hooks.py) | The points where features plug in (internal) |
| [`modules/`](https://github.com/moluwole/Bast/tree/main/src/bast/modules) | One definition per feature: what it needs, how it installs |
| [`database/`](https://github.com/moluwole/Bast/tree/main/src/bast/database), [`models/`](https://github.com/moluwole/Bast/tree/main/src/bast/models) | The `database` feature: engine, sessions, models, queries, migrations |
| [`auth/`](https://github.com/moluwole/Bast/tree/main/src/bast/auth) | The `auth` feature: accounts, tokens, API keys, the caller step |
| [`organizations/`](https://github.com/moluwole/Bast/tree/main/src/bast/organizations) | The `organizations` feature: memberships, invitations, the organization caller step |
| [`audit.py`](https://github.com/moluwole/Bast/blob/main/src/bast/audit.py) | The `audit` feature: the audit log table and writer |
| [`jobs/`](https://github.com/moluwole/Bast/tree/main/src/bast/jobs) | The `jobs` feature: queue drivers, worker, scheduler |
| [`mail/`](https://github.com/moluwole/Bast/tree/main/src/bast/mail) | The `mail` feature: mailers and transports |
| [`storage/`](https://github.com/moluwole/Bast/tree/main/src/bast/storage) | The `storage` feature: disks, links, signed-link routes |
| [`cli.py`](https://github.com/moluwole/Bast/blob/main/src/bast/cli.py) | The `panther` command |

The kernel does not import the model layer. Code that has to recognise a model (serialization,
redaction) goes through
[`_lazy.py`](https://github.com/moluwole/Bast/blob/main/src/bast/_lazy.py), so an app without
`database` never loads SQLAlchemy models.

## Design principles

These come from the project's design notes, which are not published in the repository. Each one is
something the code enforces or tests.

1. **Define once, serve everywhere.** You write models, actions and policies. Bast serves them as
   REST and GraphQL from the same `ActionSpec`s, through one pipeline. A policy cannot be skipped by
   calling through the other door, because there is no second code path. ([Doors](doors.md))
2. **Behaviour lives in actions.** Models are data. All behaviour is in standalone `Action` classes,
   and who may run one is a named policy.
   ([Design decisions](design-decisions.md#why-actions-and-not-views-or-methods-on-models))
3. **Features are opt-in, and off costs nothing.** No middleware, no per-request lookup, no import of
   the feature's packages, no tables. ([Building the app](build.md#feature-resolution))
4. **Fail at build, not at the first request.** A missing setting, package or policy, or a route
   clash, stops the app at start-up with a message naming the fix.
   ([Building the app](build.md#start-up-failure-philosophy))
5. **No back door around the guarantees.** Queries and saves need a context. Inside an action it is
   implicit. Outside, code opens one explicitly, naming an actor and an organization. With none, the
   call raises. ([Tenant isolation](tenant-isolation.md))
6. **Hide the engines.** You write Pydantic-typed actions and Bast models, not SQLAlchemy, Strawberry
   or Starlette code, to do ordinary things. Those libraries sit behind Bast's own API, which is why
   the [extension points](extension-points.md) are few.
7. **A job never runs for a change that was rolled back, and a failing job is parked, not dropped.**
   Jobs are queued after the commit. The honest edge of that promise is on the
   [jobs page](jobs.md#where-a-job-can-still-be-lost).

## Reading guide

You do not have to read this section in order.

| If you want to know | Read |
|---|---|
| What `Bast(...)` checks and does, and why a bad config stops the app early | [Building the app](build.md) |
| What happens between a TCP connection and your `handle` method | [Request lifecycle](request-lifecycle.md) |
| The order of validation, policy, commit, audit and events, and what each failure does | [The action pipeline](action-pipeline.md) |
| How one action becomes a REST route and a GraphQL field, and what the limits are | [REST and GraphQL doors](doors.md) |
| What is authenticated, how, and what a policy can and cannot see | [Authentication and policies](auth-and-policies.md) |
| Whether organizations can leak into each other, and how you could still make that happen | [Tenant isolation](tenant-isolation.md) |
| What one transaction covers, and which side effects can be lost | [Transactions and events](transactions-and-events.md) |
| How a queued job reaches a worker, and what "at least once" costs you | [How jobs are delivered](jobs.md) |
| What you can extend (middleware included), what you cannot, and what is internal | [Extension points](extension-points.md) |
| What was measured, and under which conditions | [Performance](performance.md) |
| Why Bast is built this way, and what it gave up | [Design decisions](design-decisions.md) |
| Everything that does not work, or works differently than you may expect | [Known limitations](../limitations.md) |

!!! note "Source links"
    Links to code point at the `main` branch and name no line numbers, because they drift. Search
    the linked file for the function or class the page names.
