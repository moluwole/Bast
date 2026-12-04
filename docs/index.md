---
title: Bast
---

<h1 class="bast-hero">
  <img src="assets/brand/bast-horizontal-full-color.svg#only-light" alt="Bast">
  <img src="assets/brand/bast-horizontal-dark-background.svg#only-dark" alt="Bast">
</h1>

Bast 2 is an async Python framework. You define your models, actions and policies once, and Bast
serves them as a REST API, a GraphQL API and AI tools (MCP) through one pipeline. Tenancy, authentication, authorization, audit and events are part of that pipeline, so
every door enforces the same rules without you wiring them up again.

**Status:** `2.0.0.dev0`, under active development. The 1.x series is tagged
[`v1-final`](https://github.com/moluwole/Bast/tree/v1-final).

## Where to start

- [Quickstart](quickstart.md): install Bast, start a project, run the reference shop on SQLite and
  call it with `curl`, about ten minutes.
- [Concepts](concepts.md): how one definition serves every door, and the rules every action runs
  under.
- **Building an app**, a guide that grows one small notes app from `panther new` to a working API:
  [Your project](project-structure.md) (what `panther new` writes, file by file),
  [Configuration](configuration.md), [Models](models.md), [Actions](actions.md) and
  [Policies](policies.md).
- [Features](modules.md): the opt-in features (database, auth, organizations, audit, jobs, mail,
  storage, mcp), what each needs and gives, and the `panther` commands.
- [AI safety](ai-safety.md): what an agent can do through the tool door, and which actions to keep off it.
- [Known limitations](limitations.md): what Bast does not do yet.
- [The reference shop](https://github.com/moluwole/Bast/tree/main/examples/shop): a complete
  app, with its own README.

Bast is open source under the MIT license. The code and issues are on
[GitHub](https://github.com/moluwole/Bast).
