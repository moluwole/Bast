# Tutorial: build a notes app

You will build a small but real API, **notes**, from an empty folder to something you could deploy.
Each chapter adds one idea and ends with the app working. Nothing is hidden: every file you need is
shown, and every command prints what you will see.

## What you build

People sign in and keep **notes** in **notebooks**. Pinned notes are locked, and a notebook holds at
most three pinned notes per author. Several people can share an organization: they share notebooks and
never see each other's notes. Pinning a note mails you a digest, notes can carry files, and the whole
app has tests and production settings.

The same definitions serve REST under `/api` and GraphQL at `/graphql`, so the chapters show both,
in tabs, wherever the two differ.

## The chapters

| | Chapter | You add | Bast idea |
|---|---|---|---|
| 1 | [Your project](../project-structure.md) | A project from `panther new`, and a first endpoint | Project layout, the request path |
| 2 | [Configuration](../configuration.md) | SQLite and sign-in | Features, settings, `.env` |
| 3 | [Models](../models.md) | Notebook and Note | Models, the generated API, migrations |
| 4 | [Actions](../actions.md) | Create, pin and count notes | Actions, the context, events |
| 5 | [Policies](../policies.md) | Notes private to their author, pinned notes locked | Policies, scopes, the actor |
| 6 | [Validation and errors](validation-and-errors.md) | Trimmed titles, field-level errors, the three-pin rule | Input checks, `InvalidInput` |
| 7 | [Teams](organizations.md) | Organizations, roles, invitations | Organizations, mail |
| 8 | [Background work](background-work.md) | A digest mailed when you pin | Jobs, a worker, event handlers |
| 9 | [Attachments](attachments.md) | Files by signed link | Storage disks |
| 10 | [Testing](testing.md) | 15 tests | `bast.testing`: the test client, memory drivers, the pytest plugin |
| 11 | [Shipping](shipping.md) | PostgreSQL, SMTP, a scheduled clean-up | Scheduler, production settings |

Chapters 1 to 5 are in the main part of the documentation, because they are also the reference for
projects, configuration, models, actions and policies. Chapters 6 to 11 are in this section.

## Before you start

- [Installation](../get-started/installation.md) done: `panther --help` prints the command list.
- Python 3.12 or newer, `curl`, and [`jq`](https://jqlang.org/) for picking values out of JSON.
- New to APIs? [Web development basics](../get-started/web-basics.md) takes 15 minutes and explains
  every word the chapters use.
- Chapter 8 needs Redis (or Valkey), which you can start with Docker. Chapter 11 mentions PostgreSQL.
  Everything else runs with Python alone.

Any editor and any terminal will do. Where a command depends on your system, the page says so.

## How each chapter works

Every chapter opens with a box, **Where we are in the notes app**, that states the **start state** (what
must be true before you begin) and the **end state** (what will be true after). If you skipped ahead,
or something went wrong, the start state tells you what to fix first. Every chapter ends with
**The notes app so far**: the files that changed.

Code blocks have the file's path as a title. Where the code is long, the page includes the real file from the
finished app, so what you read is what the tests ran. Commands are shown with their output in a
separate block. Your ids and timestamps will differ.

Access tokens last 15 minutes. If a call that used to work answers `401`, run the sign-in lines from
chapter 2 again.

## If you get stuck

Compare your files with the finished app in
[`examples/notes`](https://github.com/moluwole/Bast/tree/main/examples/notes): it is the end state
of chapter 11, with its own README. Copy it, run `python -m pytest`, and you have a working
reference. The start-up errors in [Configuration](../configuration.md#start-up-errors) cover the usual
mistakes.

## Start

[Chapter 1: Your project](../project-structure.md)
