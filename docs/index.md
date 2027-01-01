---
title: Bast
hide:
  - navigation
---

<h1 class="bast-hero">
  <img src="assets/brand/bast-horizontal-full-color.svg#only-light" alt="Bast">
  <img src="assets/brand/bast-horizontal-dark-background.svg#only-dark" alt="Bast">
</h1>

Bast is an async Python framework for building APIs. You write your **models**, **actions** and
**policies** once. Bast serves them as a REST API, a GraphQL API, AI tools (MCP) and a WebSocket with live pushes through **one pipeline**: the
same validation, authorization, organization scoping, transaction, audit and events, whichever
door a request comes through.

!!! info "Status: `2.0.0a1`, an alpha"
    Bast 2 is a rewrite, on PyPI as a pre-release: install it by version,
    `pip install "Bast[sqlite,auth]==2.0.0a1"` ([Installation](get-started/installation.md)). Its API may
    change before 2.0.0 ([API stability](project/stability.md)). A plain `pip install Bast` still gets
    the old 1.x series, a different framework (see [Upgrading from 1.x](project/upgrading.md)). Bast 2
    needs **Python 3.12 or newer**; CI tests 3.12, 3.13 and 3.14. `2.0.0a1` itself does not work on 3.14: the
    next release does.

## A first look

One file holds one action. Bast reads its signature and docstring and serves it over both doors:

```python title="actions/greet.py"
from bast import Action, Context


class Greet(Action):
    """Say hello to someone."""

    policy = "public"   # (1)!
    mutates = False     # (2)!

    async def handle(self, ctx: Context, name: str) -> str:
        return f"Hello, {name}!"
```

1. Who may run it. `public` lets anyone in; real actions name a rule you write. See [Policies](policies.md).
2. It changes nothing, so GraphQL serves it as a query rather than a mutation.

```python title="app.py"
from bast import Bast

app = Bast(modules=["actions"])
```

When you run this, Bast logs a warning that it found no `config/app.py` and that every feature is off. That is expected for an app with no features, like this one.

=== "REST"

    ```sh
    curl -X POST http://127.0.0.1:8000/api/greet \
         -H 'Content-Type: application/json' -d '{"name": "Ada"}'
    ```

    ```json
    "Hello, Ada!"
    ```

=== "GraphQL"

    ```sh
    curl -X POST http://127.0.0.1:8000/graphql \
         -H 'Content-Type: application/json' -d '{"query": "{ greet(name: \"Ada\") }"}'
    ```

    ```json
    {"data": {"greet": "Hello, Ada!"}}
    ```

=== "Invalid input"

    ```sh
    curl -X POST http://127.0.0.1:8000/api/greet -H 'Content-Type: application/json' -d '{}'
    ```

    ```json
    {"error": {"code": "validation_error", "message": "Invalid input",
               "details": {"name": [{"code": "missing", "message": "Field required"}]}}}
    ```

Run it with `panther run` from the project directory. [Installation](get-started/installation.md)
shows how to get `panther`, and the [Quickstart](quickstart.md) runs a complete app with a
database, accounts and organizations.

## What Bast gives you

| | |
|---|---|
| **One definition, two APIs** | Every action and exposed model is served over REST (`/api`) and GraphQL (`/graphql`) with the same rules. See [REST and GraphQL doors](architecture/doors.md). With `mcp` on, the actions you mark are also served to AI agents as tools: see [MCP](features/mcp.md) and [AI safety](ai-safety.md). With `realtime` on, a WebSocket door at `/realtime` runs the same pipeline and pushes live updates to the people allowed to see them: see [Realtime](features/realtime.md). |
| **Opt-in features** | `database`, `auth`, `organizations`, `audit`, `jobs`, `mail`, `storage`, `notifications`, `mcp`, `oauth`, `realtime`, `views`, `rate_limits`, `cache`, `reports`, `search`, `ai` and `observability` are off until you list them. A feature that is off adds no code, routes or tables. See [Features](features/index.md). |
| **Search and AI** | With `search` on, a model that declares what to search is found by the words in it, ranked, with snippets and facets, on the app's own database and scoped as `list` is: see [Search](features/search.md). With `ai` on, your actions and jobs call named language models under a monthly spending limit, with retries and usage records: see [AI](features/ai.md). |
| **Authorization by default** | Every action names a policy, and records are checked before your code runs. See [Policies](policies.md). |
| **Multi-tenancy built in** | With `organizations` on, every record, role, file and job belongs to an organization, and queries are scoped for you. See [Tenant isolation](architecture/tenant-isolation.md). |
| **Fails at start-up, not in production** | Misspelled features, missing settings and missing packages stop the app when it is built, with a message naming the fix. |
| **The Panther CLI** | Project scaffolding, migrations, workers, the scheduler and the server. See [Panther CLI](cli/index.md). |

## When Bast fits, and when it does not

Bast fits an **API-first, multi-tenant business application**: a backend for a web or mobile
front end, where most of the work is "who may do what to which records".

Bast also serves [server-rendered pages](features/views.md) with a [cookie sign-in](features/sign-in.md),
for an admin area or a simple site next to the API. It is probably not the right choice today if you need
GraphQL subscriptions, replay of missed pushes, a frontend build pipeline, or a stable release with
a long support history. [Not in Bast yet](project/not-yet.md) and
[Known limitations](limitations.md) list the details.

## Where to start

<div class="grid cards" markdown>

-   **New to web development**

    ---

    Start with [Web development basics](get-started/web-basics.md), then
    [install Bast](get-started/installation.md) and follow the [Tutorial](tutorial/index.md).

-   **Experienced with another framework**

    ---

    Run the [Quickstart](quickstart.md), read [Concepts](concepts.md), then dip into
    [Features](features/index.md) and the [How-to guides](how-to/index.md).

-   **Evaluating Bast for production**

    ---

    Read the [Architecture](architecture/index.md) section, [Known limitations](limitations.md),
    [Deployment](deploying.md) and [Security](project/security.md).

-   **Looking something up**

    ---

    The [API reference](reference/index.md), [Settings](reference/settings.md),
    [Errors](reference/errors.md) and [Panther commands](cli/commands.md).

</div>

Bast is open source under the MIT license. The code and issues are on
[GitHub](https://github.com/moluwole/Bast).
