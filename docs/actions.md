# Actions

!!! note "Where we are in the notes app"
    **Start:** the end of [Models](models.md): notebooks and notes are in the database, exposed for
    listing, reading and updating, and every policy lets any signed-in user through. **End of this
    page:** notes are created through a `CreateNote` action that records the author; `PinNote` pins
    a note and emits an event; `CountNotes` answers a read-only question. Arriving here first? The
    start state is `models/notes.py` from [Defining a model](models.md#defining-a-model) and
    `policies/notes.py` from [Exposing a model](models.md#exposing-a-model-over-the-api), on top of
    [Configuration](configuration.md#turning-on-the-database-and-sign-in).

!!! tip "A `401` on a call that used to work?"
    Access tokens last 15 minutes. Run the `TOKEN=` and `AUTH=` lines from
    [Configuration](configuration.md#turning-on-the-database-and-sign-in) again for a fresh one.

An **action** is one thing your API can do, such as "create a note", "pin a note" or "check out a
basket". You write it once, as a class with a `handle` method. Bast then:

- serves it over REST and GraphQL,
- validates its input from the method's parameters,
- loads any records it takes,
- checks its policy,
- runs it in a transaction,
- audits it, and
- delivers its events after the commit.

These are the steps from [How a request reaches your code](project-structure.md#how-a-request-reaches-your-code).

The model operations from the last guide (`list`, `get`, `create`, ...) are actions too: Bast
generates them from `expose`. You write your own actions for everything else, which in a real app
is most of the interesting work.

## Generating an action

```sh
panther create:action PinNote
```

```text
Created actions/pin_note.py
Created policies/pin_note.py
```

The command writes the action, and a policy for it named from the class name. The first word is
the verb, and the rest is the noun made plural: `PinNote` → `notes.pin`. The generated policy lets
any signed-in caller through:

```python
# policies/pin_note.py
"""The "notes.pin" policy: who may do what. Registered when the app starts."""

from typing import Any

from bast import Actor, policy


@policy("notes.pin")
def pin_note(actor: Actor, record: Any | None = None) -> bool:
    """Allow any signed-in caller; tighten this (roles, ownership of `record`) before shipping."""
    return actor.type != "anonymous"
```

If `policies/pin_note.py` already exists, the command keeps it and says so. Now replace the
generated action with the real one:

```python
# actions/pin_note.py
from bast import Action, Context

from models.notes import Note


class PinNote(Action):
    """Pin a note to the top of its notebook."""

    policy = "notes.pin"

    async def handle(self, ctx: Context, note: Note) -> Note:
        note.pinned = True
        await note.save()
        ctx.emit("note.pinned", note)
        return note
```

## Anatomy of an action

Every action has three parts. Bast checks all three when the app starts:

1. **A docstring.** It becomes the action's description in the API, and it is required.
2. **`policy`**, the name of the rule that decides who may run it. It can be one of your own,
   or the built-in `"public"` (anyone) or `"authenticated"` (anyone signed in). Every name must be
   registered; see [Policies](policies.md).
3. **`async def handle(self, ctx: Context, ...) -> ReturnType`.** It must be `async`. The first
   parameter after `self` receives the context; call it `ctx`. Every other parameter, and the
   return, must have a type annotation.

Here are the notes app's other two actions. Both live in `actions/notes.py`:

```python
# actions/notes.py
import logging
from typing import Annotated

from pydantic import Field

import bast
from bast import Action, Context, InvalidInput

from models.notes import Note, Notebook

log = logging.getLogger("notes")


class CreateNote(Action):
    """Write a new note in a notebook. The caller becomes its author."""

    policy = "notes.create"
    path = "/notes"

    async def handle(
        self,
        ctx: Context,
        notebook: Notebook,
        title: Annotated[str, Field(min_length=1, max_length=200)],
        body: str = "",
    ) -> Note:
        if await Note.where(notebook_id=notebook.id, title=title).count():
            raise InvalidInput("This notebook already has a note with that title")
        note = Note(notebook_id=notebook.id, title=title, body=body, author_id=ctx.actor.id)
        await note.save()
        return note


class CountNotes(Action):
    """How many notes the caller can see."""

    policy = "notes.count"
    mutates = False

    async def handle(self, ctx: Context) -> dict[str, int]:
        return {"notes": await Note.query().count()}


@bast.on("note.pinned")
async def log_pin(note: Note) -> None:
    log.warning("note %s was pinned", note.id)
```

Register the two new policy names the same way as the others, at the end of `policies/notes.py`:

```python
policy("notes.create")(signed_in)
policy("notes.count")(signed_in)
```

These are still placeholders: any signed-in caller can create, read, edit and pin any note. Do not
deploy the app until [Policies](policies.md) replaces them.

Why a `CreateNote` action rather than `"create"` in `Note`'s `expose`? A generated `create` fills a
note only from the request body. It cannot set `author_id` from the caller, and it cannot check for
a duplicate title. An action can do both. Because `create` is not exposed, the action can take the
path `POST /api/notes` for itself.

Restart the server and use them:

!!! tip "Stop the old server first"
    Press ++ctrl+c++ in the terminal where `panther run` is running before you start it again. If the port
    is busy, `panther run` does not refuse to start: a second server can listen on the same port, and
    your calls may reach the old one. See [troubleshooting](project/troubleshooting.md#a-stale-server-still-answers).


```sh
curl -s localhost:8000/api/notes "${AUTH[@]}" -d '{"notebook_id":1,"title":"Plan the week","body":"Mon: write docs"}'
```

```json
{"id":1,"notebook_id":1,"title":"Plan the week","body":"Mon: write docs","pinned":false,"author_id":"1","created_at":"...","updated_at":"..."}
```

```sh
curl -s -X POST localhost:8000/api/notes/1/pin "${AUTH[@]}"
```

```json
{"id":1,"notebook_id":1,"title":"Plan the week","body":"Mon: write docs","pinned":true,"author_id":"1","created_at":"...","updated_at":"..."}
```

The server log shows the event handler ran after the pin was committed:

```text
note 1 was pinned
```

```sh
curl -s -X POST localhost:8000/api/count-notes "${AUTH[@]}"
```

```json
{"notes":1}
```

## Inputs

Every parameter of `handle` after `ctx` is an input. Bast builds a pydantic model from them, and
validates each request against it before your code runs:

- **The type is the rule.** `str`, `int`, `bool`, `Decimal`, `datetime`, `Literal[...]`,
  `list[...]`, a pydantic `BaseModel` for nested objects, and anything else pydantic can validate.
- **Extra limits use `Annotated`.** For example
  `title: Annotated[str, Field(min_length=1, max_length=200)]`.
- **A default makes the input optional.** `body: str = ""`.
- **Unknown fields are refused**, so a client cannot slip in `"pinned": true`:

```json
{"error":{"code":"validation_error","message":"Invalid input","details":{"pinned":[{"code":"extra_forbidden","message":"Extra inputs are not permitted"}]}}}
```

```json
{"error":{"code":"validation_error","message":"Invalid input","details":{"title":[{"code":"string_too_short","message":"String should have at least 1 character"}]}}}
```

`details` maps each field path to its entries, each a `code` and a `message`, the same shape on every door and for your own
`InvalidInput` (see [Validation error details](reference/errors.md#validation-error-details)). The error never
echoes back the values that were sent.

### Record parameters

A parameter typed as a model, such as `notebook: Notebook`, is a **record parameter**:

- **Clients send its id**, as `notebook_id`.
- **Bast loads the row** before the policy runs, and passes your code the loaded object.
- **A missing id is a 404.** The same goes for an id in another organization (also for a
  [global model whose rows belong to one](#records-that-belong-to-an-organization)), or one a scope
  hides. Your code never runs:
  ```json
  {"error":{"code":"not_found","message":"Notebook not found","details":null}}
  ```
- **`notebook: Notebook | None = None` makes the record optional.**

The **first** record parameter is the record the policy receives, so `notes.pin` gets the note
being pinned. Bast loads any further record parameters with the same organization and scope rules,
but does not check a policy for them. When a second record needs its own rule, check it yourself:

```python
from bast import policies

await policies.check("notebooks.get", ctx.actor, other_notebook)   # raises PolicyDenied if refused
```

#### Records that belong to an organization

With the `organizations` feature, a record parameter is loaded in the caller's organization. That holds for a
tenant model, and for a **global model whose rows each belong to an organization**: one that declares an
`organization_id` or a belongs-to `Organization`. Bast's `Membership`, `Invitation`, `ApiKey` and `AuditEntry` are
such models, and so is one of yours with `Meta.global_model = True` and either of the two.
Any field named `organization_id` counts, whatever it holds.

For such a model, all of these are the same `404 not_found` as an id that does not exist, on every door and in jobs:

- another organization's row;
- a row whose organization is `NULL`;
- any row, when the call acts in no organization.

The generated `get`, `update` and `delete` follow the same rule, and so does subscribing to one record. The generated
`list` holds the rows of the caller's organization only, and a call that names no organization is refused with
`organization_required`. [Search](features/search.md#scoping) follows the list. The generated
`create` puts the new row in the caller's organization. A client cannot choose the organization of a row: it is not an input
of `create` or `update`. With two belongs-to `Organization` and no `organization_id`, the first one declared is set from the
call, and the second is still an input. Do not put the owner behind an optional feature (`field(requires=...)`): with
that feature off, the column does not exist, and the rows belong to no organization.
A link that `create` or `update` sets [stays inside the row's organization](models.md#linking-to-an-organizations-records).

An action that must reach other organizations' records, such as a support tool, names those parameters in
`across_organizations`:

```python
from typing import Any

from bast import Action, Context
from bast.organizations import Invitation


class ReviewInvitation(Action):
    """Show support staff an invitation of any organization."""

    policy = "support.staff"
    mutates = False
    across_organizations = ("invitation",)

    async def handle(self, ctx: Context, invitation: Invitation) -> dict[str, Any]:
        return {"email": invitation.email, "organization_id": invitation.organization_id}
```

- **Your action then decides who may see the record.** Bast no longer checks its organization, and the policy sees
  the first record parameter only. A parameter you do not name is still held to the caller's organization.
- **A `public` action must name every such parameter,** optional ones too, or the app refuses to start. A public
  action runs in no organization, so the record could never be found. A job or an `internal` action needs no such
  line: it runs in the organization of the code that starts it.
- **It is not inherited,** unlike `policy`, `mutates` or `organization_argument`. A subclass of an action that names
  a parameter is held to the caller's organization until it sets `across_organizations` itself, and a `public` one
  refuses to start. Setting it on an abstract base class does nothing.
- **It is refused where it would do nothing:** on a tenant model, whose records never load from another
  organization, and on a model that belongs to none.

What this rule does not cover:

- **`User` and `Organization` belong to no organization**, so a parameter typed as either loads any row. Check in the
  policy or in `handle` that the caller may act on it. To act in an organization the client names, use
  [`organization_argument`](features/organizations.md) instead.
- **Queries in your code** get no organization filter on a global model. Filter by `ctx.organization_id` yourself.
- **A model with two belongs-to `Organization`** is held through the first one declared.

#### A list that every organization shares

A public catalogue shows rows of every organization. Write that list as an action: the query in it is yours, so it is not
filtered, and you choose what it shows and who may call it. Leave `list` out of the model's `expose`. This is a whole app:

```python title="app.py"
from typing import Any

from bast import Action, Actor, Bast, Context, Model, Page, field, policy


class Listing(Model):
    title: str = field(max_length=100)
    published: bool = False
    organization_id: int

    class Meta:
        global_model = True


class BrowseListings(Action):
    """List the published listings of every organization."""

    policy = "listings.browse"
    mutates = False
    needs_organization = False
    path = "/listings/browse"

    async def handle(self, ctx: Context, first: int | None = None, after: str | None = None) -> Page[Listing]:
        return await Listing.where(published=True).paginate(first=first, after=after)


@policy("listings.browse")
def signed_in(actor: Actor, record: Any | None) -> bool:
    return actor.type == "user"


app = Bast(modules=[__name__], features=["database", "auth", "organizations"])
```

It needs `APP_KEY` and `DATABASE_URL`, and `APP_ENV=local` on your own machine. Clients call `POST /api/listings/browse`, or
`browseListings` in GraphQL. The answer has every field of `Listing` that is not hidden, `organization_id` too: return a
class of your own to show less.

## What an action returns

The return annotation is part of the API: GraphQL uses it for the field's type, and every door sends
the declared shape. Bast turns the returned value into JSON like this:

| Return | JSON |
|---|---|
| a model | the record, without hidden fields |
| a list of models, or a `Page` (`await query.paginate(...)`) | a list, or `{"items": [...], "next_cursor": ...}` |
| an `OffsetPage` (`await query.page(...)`) | `{"items": [...], "total_count": ..., "page": ..., "page_size": ..., "has_next_page": ...}`; GraphQL `<Type>OffsetPage` |
| a page of your own rows, `Page[Row]` or `OffsetPage[Row]` (`page.map(...)`) | the same bodies, each row its declared fields; GraphQL `<Row>Page` and `<Row>OffsetPage` ([a page of rows](how-to/rest-and-graphql.md#a-page-of-rows)) |
| `dict`, `list`, `str`, `int`, `bool` | as is |
| a pydantic `BaseModel`, a dataclass or a `TypedDict` | its declared fields as JSON. GraphQL makes it an object type you select fields from ([typed results](how-to/rest-and-graphql.md#typed-results-payloads-value-objects-and-read-models)) |
| `Decimal`, `datetime`, `date` | `"13.50"`, `"2026-12-04T21:57:06.657121Z"`, `"2026-12-04"` |
| `None` | REST: `null`; GraphQL: `true` |

Anything else is a programming error: the call fails with a 500, and the transaction rolls back. So is a value
that does not match its declared class, such as a `dict` returned where a model is declared, `None` in a field
that is not optional, or a `TypedDict` without one of its required keys. The pipeline checks the result before
the commit, on every door (REST, GraphQL, MCP, the WebSocket and calls from code), so the write is rolled back
and the audit entry says "failed".

## Routes

Every action that is not `internal` gets a REST route and a GraphQL field. Bast picks them from the
class:

| The action | REST route | Example |
|---|---|---|
| sets `path` | `POST /api<path>` | `CreateNote`, `path = "/notes"` → `POST /api/notes` |
| has a record parameter | `POST /api/<plural>/{id}/<verb>` | `PinNote(note: Note)` → `POST /api/notes/{id}/pin` |
| anything else | `POST /api/<kebab-name>` | `CountNotes` → `POST /api/count-notes` |

- **The name** is the class name in `snake_case` (`count_notes`) unless you set `name`.
- **The verb** is the class name with the model's name taken out: `PinNote` → `pin`,
  `CreateOrderNote` → `create-note`.
- **The id is in the URL.** For a record route, `{id}` fills the first record parameter.
- **The body** is a JSON object with the other inputs. An empty body counts as `{}`.

Over GraphQL, the field name is the action name in camelCase, and arguments are camelCase too.
Record parameters become `noteId`, `notebookId` and so on:

```sh
curl -s localhost:8000/graphql "${AUTH[@]}" -d '{"query":"mutation { pinNote(noteId: 1) { id title pinned } }"}'
```

```json
{"data":{"pinNote":{"id":1,"title":"Plan the week","pinned":true}}}
```

An action is a **mutation** unless it sets `mutates = False`; then it is a **query**:

```sh
curl -s localhost:8000/graphql "${AUTH[@]}" -d '{"query":"{ countNotes }"}'
```

```json
{"data":{"countNotes":{"notes":1}}}
```

If two actions would answer the same method and path, the app refuses to start and names both.

### `mutates = False`

Set `mutates = False` on an action that only reads. Then:

- it runs in a read-only context, and any write fails;
- it is a GraphQL query, not a mutation;
- it is not audited, unless you also set `audit_reads = True` (for reads you must be able to
  account for, such as downloading an invoice).

REST still calls it with `POST`.

## Action attributes

| Attribute | Default | Meaning |
|---|---|---|
| `policy` | required | The policy name that guards the action |
| `mutates` | `True` | `False` for a read-only action: read-only context, GraphQL query, not audited |
| `audit_reads` | `False` | Audit a `mutates = False` action anyway |
| `path` | none | A fixed REST path: `POST /api<path>`. No `{}` placeholders |
| `name` | `snake_case` of the class | The action's name: REST path, GraphQL field and audit log |
| `graphql_name` | camelCase of `name` | The GraphQL field name |
| `internal` | `False` | No REST route and no GraphQL field. Callable only from your code, so it cannot also be a tool |
| `tool` | `False` | `True` to offer the action as a tool to AI agents over MCP at `/mcp`, through the same pipeline as REST (needs the `mcp` feature; see [mcp](features/mcp.md)) |
| `tool_description` | none | The tool's description for the agent (default: the action's docstring) |
| `requires` | `()` | Features the action needs; without them it is not served |
| `excluded_by` | `()` | Features that switch the action off |
| `across_organizations` | `()` | The record parameters that may be any organization's, for a [global model whose rows belong to one](#records-that-belong-to-an-organization) |
| `needs_organization` | `None` | What a call that names no organization gets: `None`, Bast works it out; `True`, always `403` `organization_required`; `False`, never, and the policy's own refusal is kept (use it for "staff only" actions). Inherited. See [A call that names no organization](features/organizations.md#a-call-that-names-no-organization) |

Marking is not inherited: a subclass of an action marked `tool = True` is not a tool unless it sets
`tool = True` itself, and it does not take its parent's `tool_description` (it falls back to its own
docstring). Every tool is an explicit choice on its own class, like `name`.

To share code between actions, write a base class with `abstract=True`. It is not served itself:

```python
class NoteAction(Action, abstract=True):
    """Shared helpers for note actions."""
```

## The context object

`ctx`, the first argument of `handle`, describes the call:

| Member | What it is |
|---|---|
| `ctx.actor` | Who is calling: an `Actor` with `type`, `id` and `has_role(...)`. See [The actor](policies.md#the-actor) |
| `ctx.organization_id` | The organization the call acts in, or `None` without the `organizations` feature |
| `ctx.via` | How the call arrived: `"rest"`, `"graphql"`, `"job"`, `"internal"`, `"tool"` or `"websocket"` |
| `ctx.label` | The action's name |
| `ctx.client_address` | The caller's address after `TRUSTED_PROXIES`: the peer, or behind a trusted proxy the client it forwarded. `None` when there is no network caller: a job (even one a request queued), a `bast.context()` block, a system actor, a report. A policy does not see it (a policy gets the actor and the record only): to allow or deny by address, use [action middleware](features/middleware.md#the-rules) (`call.client_address`). It is personal data. See [Reverse proxy and HTTPS](deployment/reverse-proxy.md) |
| `ctx.features` | The features that are on |
| `ctx.emit(name, payload)` | Queue an event, delivered after the commit |
| `ctx.session` | The SQLAlchemy `AsyncSession`, for queries the model API cannot express |
| `await ctx.progress(done, total, note)` | Report progress, inside a [job](features/jobs.md#progress-and-status) only |

Models use the current context automatically, so you never pass `ctx` to `Note.where(...)`.

## Errors

Raise one of Bast's errors to refuse a call. The transaction rolls back, the call is audited as
failed or denied, and the caller gets the matching response:

| Raise | Status | `code` |
|---|---|---|
| `InvalidInput("message", details={"field": "why"})` | 422 | `validation_error` |
| `NotFound("message")` | 404 | `not_found` |
| `PolicyDenied("message")` | 403 | `forbidden` |
| `Unauthenticated("message")` | 401 | `unauthenticated` |
| `CredentialExpired()` | 401 | `session_expired` |

All five import from `bast`. To refuse with a code of your own, raise a subclass; see [Errors](reference/errors.md#your-own-codes). Over REST the body is always the same shape:

```json
{"error":{"code":"validation_error","message":"This notebook already has a note with that title","details":null}}
```

Over GraphQL the HTTP status is 200. The failed field is `null`, and the error carries the code.
Other fields in the same request still answer:

```json
{"data":{"pinNote":null},"errors":[{"message":"Note not found","locations":[{"line":1,"column":12}],"path":["pinNote"],"extensions":{"code":"not_found"}}]}
```

Any other exception is a bug as far as the caller is concerned. They get `500 internal_error` with
the message `Internal server error`, and the details go to your server log, never to the client.
One more status comes from the database: when a statement waits for a lock longer than
`DATABASE_LOCK_TIMEOUT`, or SQLite is busy, the caller gets `503 busy` with `Retry-After: 1`.

## Transactions and events

Each call runs in **one transaction**. If `handle` returns, everything it wrote commits together.
If it raises, nothing it wrote is kept.

`ctx.emit("note.pinned", note)` queues an event. Events are delivered **only after the transaction
commits**, so a handler never sees work that is rolled back. Subscribe with `@bast.on`:

```python
@bast.on("note.pinned")
async def log_pin(note: Note) -> None:
    log.warning("note %s was pinned", note.id)
```

- Handlers must be `async`. They run one at a time, in the order they were registered.
- A handler that raises is logged on the `bast.events` logger, and does not affect the caller.
- A handler runs **after** the call's context has closed. To read or write the database, open one
  with `bast.context(...)`, as in [Contexts](orm/contexts.md). Relations on the
  payload are not loaded, except those the action's query named in `with_related()`.
- Put handlers in a package listed in `Bast(modules=[...])`, such as `actions/`, or they are never
  registered.

For slow work, such as sending email, resizing images or calling another service, do not do it in
the request. Queue a [job](features/jobs.md) instead. A job is an action that runs later, in a
worker, with retries.

## After-action hooks

Some work belongs to every call rather than to one action: stamping when a member was last active, say.
Middleware cannot do it, because it [has no database](features/middleware.md#the-database-connection),
and a read-only action cannot write. An **after-action hook** can. You register it once, and Bast runs it
after each call a door serves, read-only actions included if you ask:

```python title="actions/activity.py"
from datetime import UTC, datetime

from bast import Context, Finished

from models import Member


async def stamp_active(ctx: Context, finished: Finished) -> None:
    if ctx.actor.type != "user":  # an API key or an agent: its id is not a user's
        return
    member = await Member.query().where(user_id=int(ctx.actor.id)).first()
    if member is not None:
        member.last_active_at = datetime.now(UTC)
        await member.save()
```

```python title="config/app.py"
from datetime import timedelta

from bast import AfterAction

from actions.activity import stamp_active

features = ["database", "auth", "organizations", "audit"]
after_actions = [AfterAction(stamp_active, reads=True, every=timedelta(minutes=5))]
```

Or pass the same list to `Bast(after_actions=[...])`. The `database` feature must be on.

`work(ctx, finished)` gets a context of its own and a `Finished`: the action's name, the door (`via`),
the actor, the organization and whether the action `mutates`.

When it runs:

- After a call through a door: REST, GraphQL (each root field is a call of its own), an MCP tool, the
  `/realtime` WebSocket or a page. Never after a call from your own code (`run_action`, an action run from
  another's `handle`) or a job.
- Only after the action **succeeded**. A refused or failed call does not run it, and neither does a
  read-only action that tried to write and caught the refusal (it is audited `failed`). Nor does a call that was
  cancelled, even when its change was saved.
- After mutating actions only, unless `reads=True`.
- For a caller who is someone (a user, an API key, an agent), unless `anonymous=True`. Check
  `ctx.actor.type` before you treat `ctx.actor.id` as a user's id, as the example does.
- After the action has committed, been audited and given its request connection back, and before its
  events are dispatched. Hooks run in the order listed, inline: the caller's answer waits for them.
- As the caller resolved before the action ran. After `Logout`, a hook still runs once as the caller who
  just signed out.

How it runs:

- In a writable context, whatever the action was, as the call's actor in the call's organization: a
  query on an organization-scoped model sees only that organization's rows. `ctx.client_address` and
  `ctx.user_agent` are the call's. What it writes commits when it returns. Events it emits are
  dispatched after the action's.
- It is [audited](features/audit.md) under its name (the function's name, or `name=`): `succeeded` when it
  wrote, nothing when it wrote nothing, `failed` with the error class when it raised. The entry is written
  after the hook commits; if writing it fails, that is logged, and the hook's write stands.
- If it raises, its writes are rolled back and the error is logged on the `bast.after_actions` logger.
  The next hook still runs, and the caller gets the action's answer unchanged.
- All the hooks of one call share 5 seconds. A hook still running then is cancelled, rolled back and
  audited `failed` (`TimeoutError`), and the hooks after it are skipped and logged.
- If the request is cancelled while a hook runs (the client went away), the hook is audited `failed`
  (`CancelledError`), or as the database answers if the hook
  [was being committed](features/database.md#cancelled-during-the-commit), and the events of the action and of the hooks that committed are still dispatched.

`every=` runs a hook at most once per actor and organization within the window, so a read does not
become a write every time. A run that raises uses its turn too, so a hook that fails every time is not
tried on every call; only a cancelled run gives its turn back. The window is kept in memory, per process:
with four worker processes, a hook can run up to four times per window for one actor. That is fine for a
stamp like the one above, which writes the same thing however often it runs. Every anonymous caller counts
as one actor: with `anonymous=True`, one anonymous call per window runs the hook. The memory is bounded
(10,000 actors per hook, the least recently run forgotten first), so a forgotten actor can run again early.
The windows belong to the `AfterAction` object, so build one for each app.

A hook adds a write to the calls it follows, so keep it small and use `every=` on reads. For slow work,
queue a [job](features/jobs.md) from it.

| Message | Cause | Fix |
|---|---|---|
| `AfterAction work ... is not an async function (or an object with an async __call__)` | a plain `def` | make it `async def` |
| `AfterAction work ... must accept two positional arguments: (ctx, finished)` | the wrong signature | take `(ctx, finished)` |
| `AfterAction every= must be a positive timedelta, got ...` | `every=0`, or a number | `every=timedelta(minutes=5)` |
| `AfterAction needs name= for ...: the name its runs are audited under` | work with no `__name__` (a `functools.partial`) | pass `name=` |
| `An AfterAction name is at most 200 characters (the audit log's), got ...` | a long `name=` | shorten it |
| `after_actions must be a list of AfterAction, got ...: wrap it, AfterAction(work)` | a bare function in the list | `AfterAction(work)` |
| `after_actions must be a list of AfterAction, got ...` | a single entry, not a list (`after_actions = AfterAction(...)`) | wrap it in a list |
| `after_actions needs the 'database' feature: ...` | hooks on an app without `database` | turn `database` on |

## The notes app so far

```text
notes/
├── models/notes.py        Notebook, Note (from Models)
├── actions/notes.py       CreateNote, CountNotes, log_pin (above)
├── actions/pin_note.py    PinNote (above)
├── actions/ping.py        from Your project
├── policies/notes.py      signed_in for notebooks.*, notes.list/get/update/create/count
└── policies/pin_note.py   notes.pin (generated)
```

**Next:** [Policies](policies.md) replaces "anyone signed in" with real rules. Ada sees and edits
only her own notes, and a pinned note is locked.
