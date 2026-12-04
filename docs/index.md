# Bast

Bast 2 is an async Python framework. You define your models, actions and policies once, and Bast
serves them as a REST API and a GraphQL API through one pipeline (an AI tool surface for agents
is coming). Tenancy, authentication, authorization, audit and events are part of that pipeline, so
every door enforces the same rules without you wiring them up again.

**Status:** `2.0.0.dev0`, under active development. The 1.x series is tagged
[`v1-final`](https://github.com/moluwole/Bast/tree/v1-final).

## Where to start

- [Quickstart](quickstart.md): install Bast, start a project, run the reference shop on SQLite and
  call it with `curl`, about ten minutes.
- [Features](modules.md): the opt-in features (database, auth, organizations, audit, jobs, mail,
  storage), what each needs and gives, and the `panther` commands.
- [The reference shop](https://github.com/moluwole/Bast/tree/master/examples/shop): a complete
  app, with its own README.

Bast is open source under the MIT license. The code and issues are on
[GitHub](https://github.com/moluwole/Bast).
