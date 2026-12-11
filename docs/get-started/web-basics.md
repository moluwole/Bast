# Web development basics

This page is for you if you have not built a web API before, or have used one only from the
outside. It explains the ideas the rest of the documentation takes for granted. Each one ends with
where Bast deals with it. If you have built APIs before, skip to [Concepts](../concepts.md).

## Requests and responses

A web **client** (a browser, a phone app, another program) sends an **HTTP request** to a
**server**. The server sends back one **response**. That is all HTTP is. A request has:

- a **method**, the kind of thing you want (below);
- a **path**, which thing: `/api/notes/1`;
- **headers**, small labelled facts about the request, such as who you are (`Authorization`) and what
  format you are sending (`Content-Type`);
- an optional **body**, the data you send.

A response has a **status code**, headers and a body.

```http
POST /api/notes HTTP/1.1
Authorization: Bearer eyJ...
Content-Type: application/json

{"notebook_id": 1, "title": "Plan the week"}
```

```http
HTTP/1.1 200 OK
Content-Type: application/json

{"id": 1, "title": "Plan the week", "pinned": false}
```

The server never starts the conversation, and it does not remember the last request. Each request
carries everything needed to answer it, including who is asking.

### Methods

| Method | Means | Example |
|---|---|---|
| `GET` | Read. Changes nothing | `GET /api/notes/1` |
| `POST` | Make something, or do something | `POST /api/notes`, `POST /api/notes/1/pin` |
| `PATCH` | Change some fields of something | `PATCH /api/notes/1` |
| `DELETE` | Remove something | `DELETE /api/notes/1` |

In Bast, a model lists which of these it offers (`expose`), and an [action](../actions.md) is a
`POST` to a path named after it.

### Status codes

The first digit is the story: `2` worked, `4` your request was wrong, `5` the server broke.

| Code | Name | Meaning in Bast |
|---|---|---|
| 200, 201 | OK, Created | It worked. Creating a model through the generated API answers 201 |
| 401 | Unauthorized | Who you are is missing or wrong: no token, or an invalid or expired one |
| 403 | Forbidden | We know who you are, and a policy says no |
| 404 | Not found | No such record, or one you are not allowed to see (Bast does not tell you which) |
| 405 | Method not allowed | The path exists but not with that method |
| 413 | Too large | An upload over its limit |
| 422 | Unprocessable | Your input did not pass the rules (a missing field, a wrong type, a rule of yours) |
| 500 | Server error | A bug in the app. The details go to the log, not to the caller |

Bast always sends an error as the same JSON shape, with a `code`, a `message` and `details`. See
[Validation and errors](../tutorial/validation-and-errors.md) for all of them.

## JSON

**JSON** is the text format that APIs use to send data: objects (`{"title": "Plan"}`), lists
(`[1, 2, 3]`), strings, numbers, `true`, `false` and `null`. Every body in these docs is JSON.
Bast reads JSON in and writes JSON out, checking what comes in against the types you declared
([Models](../models.md), [Actions](../actions.md#inputs)).

## APIs, REST and GraphQL

An **API** is how programs use your app, as opposed to people clicking in a page. There are two common
styles, and Bast serves both from the same code:

- **REST** has one path for each kind of thing and uses the method to say what to do: `GET /api/notes`
  lists notes, `POST /api/notes` creates one. The server decides what each response contains. Bast
  serves REST under `/api`.
- **GraphQL** has one path (`/graphql`), and the client sends a *query* naming the fields it wants:
  `{ notes { items { id title } } }`. The client decides what it gets back, so a screen can fetch
  exactly what it shows in one call. Reads are *queries*, changes are *mutations*.

You write a model or an action once, and Bast gives you both
([One action, REST and GraphQL](../how-to/rest-and-graphql.md), [the two doors](../architecture/doors.md)).
Bast has no GraphQL subscriptions. For live updates it has a separate WebSocket door ([Realtime](../features/realtime.md)).

## Databases and migrations

A **database** keeps your data after the program stops. Most apps use a *relational* database
(PostgreSQL, MySQL, SQLite and others): data lives in **tables** with typed **columns**, one **row**
for each record, and tables point at each other by id (a note's `notebook_id`).

You do not write SQL in Bast. A model is a Python class, and each of its fields is a column
([Models](../models.md)). SQLite stores everything in one file and needs no server, so the tutorial
uses it. Production uses a server such as PostgreSQL ([Database](../features/database.md)).

When you change a model, the database table has to change too. A **migration** is a small file that
says how: "add the column `pinned`". You write one with a command, apply them with another, and keep them
in version control. That way every environment, from your laptop to production, gets the same
tables in the same order ([Migrations](../models.md#migrations)).

## Who you are, and what you may do

**Authentication** is proving who you are: an email and a password. The server answers with a
**token**, a signed string. You send it back in the `Authorization` header on every request, and the
server knows who is asking without asking again. Tokens expire, so a longer-lived **refresh token**
gets a new one. Passwords are never stored: Bast stores a hash.

**Authorization** is deciding what that person may do. Being signed in does not mean you may read
anyone's notes. In Bast this is a **policy**: a small named function that gets the caller and the
record and answers yes or no, plus **scopes** that narrow every query to what the caller may see.

Remember the two apart, because the status codes differ: unknown caller is `401`, known caller who
may not is `403`.

Where Bast does each: [Auth](../features/auth.md) (accounts, tokens, API keys),
[Policies](../policies.md) (authorization), and the
[architecture of both](../architecture/auth-and-policies.md).

## Many customers, one app

Software that serves many companies from one deployment is **multi-tenant**: each company is a
*tenant*. Bast calls a tenant an **organization**. The rule is that Company A must never see Company
B's data, even when a developer forgets a check. With the `organizations` feature on, Bast adds the
organization to every row and every query for you, the client names its organization in an
`X-Organization` header, and another organization's records answer `404`
([Organizations](../features/organizations.md), [Teams](../tutorial/organizations.md),
[how isolation works](../architecture/tenant-isolation.md)).

## Slow work in the background

Some work is too slow to do while a person waits: sending email, making a report, resizing an
image. An **asynchronous** (async) system answers at once and does the slow part later. In Bast there are two
different things called async:

- Bast itself is built on Python's `async` and `await`, so one process can serve many requests while
  each waits on the database. Your action's `handle` method is `async def`.
- **Jobs** are work you queue. A separate **worker** process runs them, with retries, and a
  **scheduler** queues the recurring ones ([Jobs](../features/jobs.md),
  [Background work](../tutorial/background-work.md)).

## Next

- [Installation](installation.md): get Bast onto your machine.
- [Quickstart](../quickstart.md): see it run.
- [Tutorial](../tutorial/index.md): build a notes app.
