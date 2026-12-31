# One action, REST and GraphQL

You write an action once. Bast serves it over two doors: REST under `/api` and GraphQL at
`POST /graphql`. Both run the same [pipeline](../architecture/action-pipeline.md), so the same
policy, validation and errors apply. This page shows how to add an action, where it appears on each
door and how to call it from `curl` and from Python.

## Before you start

- An app with `database` and `auth` on, and at least one model. The examples add to a notes app, in
  which a `Notebook` has many `Note`s.
- A running app (`panther run`) and a token: sign in with `POST /api/auth/login` and send the
  `access_token` as `Authorization: Bearer <token>`.

## Steps

1. **Write an action with a typed input.** A pydantic model as a parameter becomes a typed input on
   both doors:

    ```python
    # actions/import_notes.py
    from typing import Annotated

    from pydantic import BaseModel, Field

    from bast import Action, Context

    from models.notes import Note, Notebook


    class NewNote(BaseModel):
        title: Annotated[str, Field(min_length=1, max_length=200)]
        body: str = ""


    class ImportNotes(Action):
        """Add several notes to a notebook in one call."""

        policy = "notes.create"

        async def handle(self, ctx: Context, notebook: Notebook, notes: list[NewNote]) -> dict[str, int]:
            for new in notes:
                await Note(notebook_id=notebook.id, title=new.title, body=new.body, author_id=ctx.actor.id).save()
            return {"imported": len(notes)}
    ```

    Files in `actions/` are imported when the app starts. Nothing registers the route: the action is
    the registration.

2. **Restart the app.** Both routes now exist. Over REST, the record is in the path and the rest is
   the JSON body:

    ```sh
    curl -s -X POST localhost:8000/api/notebooks/1/import-notes \
      -H "Authorization: Bearer $TOKEN" \
      -d '{"notes": [{"title": "One"}, {"title": "Two", "body": "hello"}]}'
    ```

    ```json
    {"imported": 2}
    ```

    Over GraphQL, the name is camelCase and the typed input is `NewNoteInput`:

    ```sh
    curl -s localhost:8000/graphql -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
      -d '{"query": "mutation($id: Int!, $notes: [NewNoteInput!]!) { importNotes(notebookId: $id, notes: $notes) }",
           "variables": {"id": 1, "notes": [{"title": "One"}, {"title": "Two", "body": "hello"}]}}'
    ```

    ```json
    {"data": {"importNotes": {"imported": 2}}}
    ```

    A `dict` result is the `JSON` scalar, so it takes no sub-selection. To select fields of a result, return a
    model: see [typed results](#typed-results-payloads-value-objects-and-read-models).

3. **Call it from Python.** `httpx` is enough for either door:

    <!-- skip: next "needs the notes app running on localhost:8000" -->
    ```python
    # try_httpx.py
    import httpx

    BASE = "http://localhost:8000"
    login = httpx.post(f"{BASE}/api/auth/login", json={"email": "ada@example.com", "password": "a long passphrase here"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    notes = [{"title": "One"}, {"title": "Two", "body": "hello"}]

    rest = httpx.post(f"{BASE}/api/notebooks/1/import-notes", json={"notes": notes}, headers=headers)
    print(rest.status_code, rest.json())

    query = """
    mutation($id: Int!, $notes: [NewNoteInput!]!) {
      importNotes(notebookId: $id, notes: $notes)
    }
    """
    graphql = httpx.post(f"{BASE}/graphql", json={"query": query, "variables": {"id": 1, "notes": notes}}, headers=headers)
    print(graphql.status_code, graphql.json())
    ```

    ```text
    200 {'imported': 2}
    200 {'data': {'importNotes': {'imported': 2}}}
    ```

## How REST routes are chosen

Routes follow fixed rules. There is no router to configure. `{plural}` is the model's plural, in
kebab-case (`order_items` becomes `order-items`).

| What it is | Method and path | Success |
|---|---|---|
| Exposed `list` | `GET /api/{plural}` | 200 |
| Exposed `get` | `GET /api/{plural}/{id}` | 200 |
| Exposed `create` | `POST /api/{plural}` | 201 |
| Exposed `update` | `PATCH /api/{plural}/{id}` | 200 |
| Exposed `delete` | `DELETE /api/{plural}/{id}` | 204, empty body |
| An action with a record parameter | `POST /api/{plural}/{id}/{verb}` | 200 |
| An action with `path = "/x"` | `POST /api/x` | 200 |
| Any other action | `POST /api/{action-name}` | 200 |

- **The verb** is the action's class name minus the words of the resource's name: `PinNote` on `Note`
  is `pin`, so `POST /api/notes/{id}/pin`. `ImportNotes` on `Notebook` is `import-notes`.
- **`path`** must be a literal like `"/auth/login"`: no `{}` and no `//`.
- **The id** in the URL fills the action's first record parameter, `<param>_id`. It must be a
  non-negative integer of at most 18 digits. Anything else is `404 not_found`. Sending the same id
  in the body too is a `422` (`note_id is given by the URL and may not be sent again`).
- **Input:** `POST` and `PATCH` take a JSON object body (an empty body is `{}`). `GET` and `DELETE` take
  query parameters, each at most once. A name the action does not take is a `422`.
- **Every action is a `POST`**, including one that only reads (`mutates = False`). To read
  with `GET`, expose the model's `list` or `get`.
- A wrong method on a known path is `405 method_not_allowed` with an `Allow` header. An unknown
  path is `404 not_found`. Both use the standard error body.
- Lists are paginated: `GET /api/notes?first=2` returns `{"items": [...], "next_cursor": "..."}`, and
  `?after=<next_cursor>` gives the next page. `next_cursor` is `null` on the last page. A model with
  `Meta.pagination = "offset"` takes `?page=2&page_size=25` instead and returns the page with `total_count`,
  `page`, `page_size` and `has_next_page` ([numbered pages](../orm/long-lists.md)).

## How GraphQL fields are chosen

- Names are camelCase: `notebook_id` is `notebookId`, `import_notes` is `importNotes`.
- An action that changes data (`mutates`, the default) is a `Mutation` field. One with
  `mutates = False` is a `Query` field.
- An exposed model has a `Query` field for the list (`notes(first: 1) { items { id } nextCursor }`) and
  one for a record (`note(id: 1) { id }`), and a `Mutation` field for each write.
- A pydantic or `TypedDict` parameter becomes an input type named `<ClassName>Input`.
- A pydantic model, dataclass or `TypedDict` result becomes an object type named after the class, so the query
  selects its fields. A `dict` result is the `JSON` scalar. See [typed results](#typed-results-payloads-value-objects-and-read-models).
- A Python `Enum` of strings in a parameter, an input class or a result is a GraphQL `enum`, its values the
  members' names. See [Enums](#enums).
- A record parameter becomes `<param>Id` on an action (`pinNote(noteId: 1)`) and `id` on a model's `get`.
- A string is `String`. One typed `bast.Id` (`member_id: Id`) is `ID`, and stays a string on REST and MCP. See
  [Identifiers](../orm/reference-fields.md#id).
- A `Decimal` is the `Decimal` scalar, sent as a decimal string (`"12.50"`); a variable for one is declared
  `Decimal!`, and a float is refused. A `BigInt` is the `BigInt` scalar, a string of digits. An `int` is `Int`,
  32 bits. See [Numbers on each door](../architecture/doors.md#numbers-on-each-door).
- The query is `POST /graphql` with a JSON body holding `query` and optionally `variables`.
- With the `realtime` feature, a model that sets `Meta.subscriptions` also has `Subscription` fields
  (`noteCreated`, `noteUpdated(id)`, `noteDeleted(id)`), served over a WebSocket at `/graphql`. See below.

## Typed results: payloads, value objects and read models

An action can return more than a record. A Pydantic model, a dataclass or a `TypedDict` in the return
annotation is a named GraphQL object type, so a client selects exactly the fields it wants. REST, MCP and the
WebSocket answer the same declared shape. This is how a mutation returns a payload that holds a record and a
list of errors:

```python
# actions/create_project.py
from pydantic import BaseModel

import bast
from bast import Action, Context, Problem, UserError, user_errors

from models.projects import Project


class ErrorCode(bast.ErrorCodes):
    NAME_TAKEN = "NAME_TAKEN"


class CreateProjectPayload(BaseModel):
    project: Project | None
    errors: list[UserError]


class CreateProject(Action):
    """Create a project, or say what is wrong with the name."""

    policy = "projects.create"

    async def handle(self, ctx: Context, name: str) -> CreateProjectPayload:
        if name.strip().lower() == "main":
            problem = Problem(ErrorCode.NAME_TAKEN, "Name taken", field="name")
            return CreateProjectPayload(project=None, errors=user_errors([problem]))
        project = Project(name=name)
        await project.save()
        return CreateProjectPayload(project=project, errors=[])
```

`Project` is a Bast model, so it can sit inside the payload. `UserError` is Bast's: the GraphQL type
`UserError { code field message retryAfterSeconds }`, with codes from a subclass of `bast.ErrorCodes` (see
[Two kinds of error](../reference/errors.md#two-kinds-of-error-raise-or-return), which also says what is
audited and when to raise instead). The schema has:

```graphql
type CreateProjectPayload {
  project: Project
  errors: [UserError!]!
}
```

A client selects into both fields:

```graphql
mutation {
  createProject(name: "Website") {
    project { id name }
    errors { code field message }
  }
}
```

```json
{"data": {"createProject": {"project": {"id": 1, "name": "Website"}, "errors": []}}}
```

Over REST the same action answers `{"project": {...}, "errors": [...]}`, with snake_case keys. Put the
problems a client can fix in `errors`, and raise a `BastError` when the call itself must fail. A returned
problem does not roll back: the action succeeded, so whatever it wrote is kept.

### How a class becomes a type

- **The type is named after the class.** `UserError` is `UserError`. One class is one type, however many
  actions use it. The class docstring is the type's description.
- **A field is camelCase.** The fields of a model and its computed fields, every field of a dataclass and every
  key of a `TypedDict` are fields of the type, except a field marked `exclude=True` (`Field(exclude=True)`,
  as a default or in `Annotated`), which REST leaves out too. See [hide a field](#hide-a-field).
- **`list[X]` is a list.** `errors: list[UserError]` is `[UserError!]!`.
- **The class can be the whole result,** or sit behind `| None` or in a `list[...]`. Behind `| None` the
  action may answer `null`.
- **A class used as an input and as a result is two types.** The input is `UserErrorInput` and the result
  is `UserError`.

```python
from dataclasses import dataclass
from typing import NotRequired, TypedDict


@dataclass
class Count:
    total: int
    note: str | None = None


class Summary(TypedDict):
    """Totals."""

    count: Count
    label: NotRequired[str]
    tags: list[str]
```

```graphql
type Count {
  total: Int!
  note: String
}

"""Totals."""
type Summary {
  count: Count!
  label: String
  tags: [String!]!
}
```

### Nullability

A field of a result class is non-null unless its type says otherwise:

- `project: Project | None` is nullable. `errors: list[UserError]` is `[UserError!]!`.
- So is a field whose type allows `None` in any other way: `Any`, `object`, `int | str | None`, `Literal["a", None]`,
  a type alias of one, such as Pydantic's `JsonValue`, a `RootModel` of one, or an enum with a `None` value. It is `JSON`, not `JSON!`. A list item follows the same rule:
  `list[Any]` is `[JSON]!`. Arguments and input fields do not: there, only `X | None` is nullable.
  A `None` the type does not allow is refused on every door, as a result that does not match its type. In a generic
  dataclass or `TypedDict`, or a `NamedTuple`, it is sent as `null`.
- A `TypedDict` key marked `NotRequired`, or any key of a `total=False` class, is nullable. A key the action
  leaves out is `null`. This holds under `from __future__ import annotations` too: Bast reads `NotRequired` and
  `Required` from the resolved annotations.
- **Root fields stay nullable,** as for every other action. If the action fails, the field is `null`, its
  siblings keep their data and the error is in `errors`.

### A record inside a result

A Bast model inside a result is its usual object type. It keeps its output fields: a hidden field never
appears, and a public id is an `ID`. Its relations are loaded under the caller's policies, as at the top
level, so a related record the caller may not read is `null` with its own `forbidden` error and the rest of the
result is unaffected. It is the same on every door: REST, MCP and the WebSocket dump the record through its
output model, so a hidden field never leaves in a payload either.

The other way does not work: a Bast model cannot be a field of an input class, because no client can send a
record. Such an action is refused at start with a `ConfigurationError` that says to take the record's id.

### Recursion

A class may refer to itself, or to another result class that refers back. GraphQL allows cycles in output
types, and the value is finite:

```python
class Treenode(BaseModel):
    label: str
    children: list["Treenode"] = []
```

```graphql
type Treenode {
  label: String!
  children: [Treenode!]!
}
```

A value that holds itself (`node.children = [node]`) is refused, see [the value must match its
type](#the-value-must-match-its-declared-type).

### A page of rows

`Page[Row]` and `OffsetPage[Row]`, where `Row` is a Pydantic model, a dataclass or a `TypedDict`, are typed too. Make
one from a page of records with [`page.map`](../orm/long-lists.md#turn-a-page-of-records-into-something-else):

<!-- skip: next "shown, not run" -->
```python
class MemberRow(BaseModel):
    member_id: int
    team: str


class ListMembers(Action):
    """Members with their team."""

    policy = "members.list"
    mutates = False

    async def handle(self, ctx: Context, page: int = 1) -> OffsetPage[MemberRow]:
        ...
```

```graphql
type MemberRowOffsetPage {
  items: [MemberRow!]!
  totalCount: Int!
  page: Int!
  pageSize: Int!
  hasNextPage: Boolean!
}
```

`Page[MemberRow]` is `MemberRowPage { items nextCursor }`. REST, MCP and the WebSocket send the same body as for a
page of records, and each row is checked and written as in `list[MemberRow]`. The page's own fields are checked too:
`items` must be a `list`.

This holds when the page is the action's whole result, or that `| None`. A page inside a list or another result
class is `JSON`, and so is a page of plain values, of `Row | None` or of a union. If GraphQL cannot follow the row
class ([what stays `JSON`](#what-stays-json)), the page is typed and its `items` are `[JSON!]!`. A generic row class
(`Page[Box[int]]`) has no GraphQL name of its own, so its page is `JSON`, whatever `graphql_name` says: name a
subclass (`class IntBox(Box[int])`) and return a page of that.

GraphQL's `Int` is 32 bits, so a `total_count` or an `int` in a row beyond that fails on GraphQL only. In a mutation
[nothing is saved then](#when-graphql-cannot-send-a-mutations-result). Declare such a row field `BigInt`.

### Hide a field

Mark the whole field with `exclude=True`, in the class that declares it:

```python
from typing import Annotated, TypedDict

from pydantic import Field


class CardRow(TypedDict):
    label: str
    token: Annotated[str | None, Field(exclude=True)]
```

Where the return type names the class, REST, GraphQL, MCP, the WebSocket and page templates then leave `token` out. The class
can be a Pydantic model, a dataclass or a `TypedDict`, in a list, in a page or behind a type alias. If it is generic, make it
a Pydantic model: a generic `TypedDict` is sure to hide the field
[only beside plain types](../limitations.md#what-hides-the-key-of-a-generic-typeddict).

`Field(exclude_if=...)` hides the field only when the function you give says so of its value.

**Name the class wherever you return it.** Under an open type, such as `Any`, `dict` or `dict[str, Any]`, a class does not
always hide or mask its fields, and the value can be sent: write `details: CardRow`, not `details: Any`. An event, the details
of an error and a cached value have no declared type, so put only values there that the receiver may see. See
[where no type names the class](../limitations.md#where-no-type-names-the-class).

**Put the mark around the whole type.** Pydantic ignores it anywhere else and the value is sent, with no error: with
`Hidden = Annotated[str, Field(exclude=True)]`, `token: Hidden | None` sends the token. See
[the forms that still send a hidden field](../limitations.md#hidden-fields).

### Naming a type

`bast.graphql_name` is a class decorator. It renames the type, not the class:

```python
import bast


@bast.graphql_name("CreateProjectResult")
class CreateProjectPayload(BaseModel):
    project: Project | None
    errors: list[UserError]
```

The name is not inherited: a subclass is named after itself unless it is decorated too. The name must be a
valid GraphQL name (letters, digits and underscores, not starting with a digit nor with `__`):
`graphql_name("bad-name")` is a `ConfigurationError`.

A result class names its pages too. Each name is optional, and none is inherited:

<!-- skip: next "shown, not run" -->
```python
@bast.graphql_name("Member", page="MemberFeed", offset_page="MemberList")
class MemberRow(BaseModel):
    ...
```

Without them the pages are named after the row's type: `MemberPage` and `MemberOffsetPage`. The names are for result
classes: `page=` or `offset_page=` on a Bast model or an enum is a `ConfigurationError`.

Two types with one name are a `ConfigurationError` when the app starts. That covers two classes with the
same name, a class and a model, a class and a generated name such as `OrderPage`, `MemberRowPage` or `NewNoteInput`, and a
reserved name such as `Query`. Rename one with `bast.graphql_name`.

### What the built-in actions answer

Bast's own actions are typed the same way, so a client selects their fields:

```graphql
mutation {
  login(email: "ada@example.com", password: "correct-horse-battery") { accessToken refreshToken }
}
```

| Type | Fields | Answered by |
|---|---|---|
| `AuthTokens` | `accessToken refreshToken tokenType` | `login`, `refresh` |
| `RegisterResult` | `accessToken refreshToken tokenType ok verification`, each may be `null` | `register` without a new organization |
| `RegisterOrganizationResult` | the same, and `organizationId` | `register` |
| `OkResult` | `ok` | `logout`, `requestPasswordReset`, `resetPassword`, `changePassword`, `signOutEverywhere`, `confirmEmail`, `requestEmailVerification`, `changeEmail`, `revokeApiKey`, `cancelInvitation`, `revokeMcpToken` |
| `IssuedApiKey` | `id name prefix role apiKey` | `createApiKey`, `rotateApiKey` |
| `ApiKeyOut` | `id name prefix role lastUsedAt createdAt organizationId` | `listApiKeys` (a list) |
| `AssignRoleResult` | `userId role` | `assignRole` |
| `InviteMemberResult` | `id email role expiresAt` | `inviteMember` |
| `AcceptInvitationResult` | `ok organizationId` | `acceptInvitation` |
| `LookupInvitationResult` | `organization email role expiresAt hasAccount details` | `lookupInvitation` |
| `ResendInvitationResult` | `ok expiresAt` | `resendInvitation` |
| `EditInvitationResult` | `ok role` | `editInvitation` |
| `InvitationOut` | `id email role deliveryStatus deliveryFailure sentAt expiresAt acceptedAt cancelledAt invitedBy` | `listInvitations` (a list) |
| `MemberOut` | `userId name email role status joinedAt` | `listMembers` (a list) |
| `RemoveMemberResult` | `ok userId` | `removeMember` |
| `MemberStatusResult` | `ok userId status` | `suspendMember`, `reinstateMember` |
| `CreateMcpTokenResult` | `id name prefix expiresAt organizationId token` | `createMcpToken` |
| `McpTokenOut` | `id name prefix createdAt expiresAt` | `listMcpTokens` (a list) |
| `SetAiLimitResult` | `limit` | `setAiLimit` |

- **`register` answers one of two things.** Normally the tokens, with `ok` and `verification` `null`. With
  `EMAIL_VERIFICATION=required`, `ok: true` and `verification: "sent"`, with the tokens `null`. Select both and check
  which came. Over REST the keys that do not apply are absent.
- **`organizationId`** on an API key or an MCP token is `null` in an app without the `organizations` feature, and absent
  over REST.
- **Ids are `Int`**, or `ID` with [public ids](../models.md#public-ids).
- **An app class with one of these names** is the clash above: rename yours with `bast.graphql_name`.

### What stays `JSON`

Where GraphQL cannot follow a class, it stays the `JSON` scalar, dumped as REST dumps it, and takes no
sub-selection. A `JSON` result is whole: the client cannot choose its fields.

- A class with a custom serializer: a `model_serializer` or a `field_serializer`, its own or from a parent or a
  mix-in, or a `PlainSerializer` or `WrapSerializer` in the type of a field or a computed field. This holds for a model,
  a dataclass and a `TypedDict`. The class is `JSON` as a whole. When the serializer sits behind a generic or recursive
  `type` alias or a `NewType`, only that field is `JSON`.

  Every door sends the same values for such a class, except that MCP refuses a result that a `model_serializer` writes as
  text. What a `field_serializer`, or a `model_serializer` that does not wrap,
  returns is sent as returned. A `model_serializer(mode="wrap")` returns Bast's values and your own in one dict, and
  Bast cannot tell them apart. So a declared field that no
  `field_serializer` writes follows its type: a `BigInt` is a string of digits, and your
  own `5` under it is sent as `"5"`. A number past 64 bits there is an `internal_error`. Text such as `"***"`, `None` and
  undeclared keys are sent as returned.
- A result with a serializer in its return type, outside a class: `Annotated[str, PlainSerializer(mask)]`,
  `list[Annotated[Note, PlainSerializer(public)]]`, `Page[Annotated[Card, PlainSerializer(public)]]`, or the same behind a
  `type` alias or a `NewType`. The whole result is `JSON`, also around a Bast model. See
  [a serializer in the return type](#a-serializer-in-the-return-type).
- A result with `SerializeAsAny` in its return type, when the type holds a result class or a `BigInt`. The whole result is
  `JSON`.
- A class with `polymorphic_serialization=True` in its config: REST sends a child of it by the child's own class. The class
  is `JSON` as a whole.
- A class with a field name that is not a valid GraphQL name, or two fields that are one name in camelCase
  (`unit_price` and `unitPrice`).
- A class with a field that uses `exclude_if`, which REST sends for some values only. The class is `JSON` as a
  whole, so the field is present on GraphQL exactly when REST sends it.
- A class with no fields (an empty acknowledgement): GraphQL has no object type without fields.
- A field or a computed field typed with `SerializeAsAny` (`SerializeAsAny[Base]`, `list[SerializeAsAny[Base]]`), for that field only.
  REST sends each value's own fields, a subclass's included, which no GraphQL type can follow, so the field is
  `JSON` with REST's value.
- A union of two or more object classes (`UserError | Count`).
- A dataclass or `TypedDict` that renames a field by an alias. The key REST sends cannot be known there.
- A `dict` result, and any other result that is not a model, a page, an object class or a scalar.

A field whose type has no GraphQL shape is `JSON` for that field only, and the rest of the class is typed:
`meta: dict[str, Any]` is `meta: JSON!`. A field of a Pydantic model whose annotation cannot be resolved is
`JSON` the same way. A dataclass, a `TypedDict` or a `NamedTuple` with a field whose type cannot be resolved stops the app at
start-up.

### The value must match its declared type

The annotation is the contract, and every door holds the action to it:

- Where a Pydantic model or a dataclass is declared, the action must return an instance of it. An instance of
  a subclass is fine, and only the declared fields leave.
- Where a `TypedDict` is declared, the action returns a `dict`. Only the declared keys leave: an undeclared
  key is dropped.
- A leaf must match its annotation: a `str` for `str`, an `int` for `int`, a `list` for `list[...]`, and one
  of the values for a `Literal` (`"open"` or a `StrEnum` member equal to it for `Literal["open", "shut"]`,
  never `"ajar"`; `True` is not `1`).
- `None` only where the type is optional, and every required key of a `TypedDict`.

Anything else, such as a plain `dict` returned for a model, is refused on every door as `internal_error`: a
`500` over REST, a `null` root field with that code over GraphQL, a tool error over MCP. The value is never
sent. The check runs in the pipeline, before the action commits, so the action's writes roll back and its
audit entry says "failed", whichever door it came through. The log names the action and the types and never the values. Bast does not build the
model from the dict, because that would run its validators while the answer is written. Return the model.

### REST, MCP and the WebSocket

REST sends the JSON of the declared type, so the body has the declared fields and nothing else: snake_case
keys, a `Decimal` as a string without an exponent, a `BigInt` as a string of digits, datetimes in ISO 8601. A datetime is spelled as in any other result, on every
door: a naive one is taken as UTC and written with `Z` (`2026-01-01T00:00:00Z`), an aware one in UTC with `Z`,
any other offset as it is. GraphQL's `DateTime` fields and `JSON` leaves use the same spelling.

The result is dumped once by its declared type in Python mode, then written as JSON by Bast's rules. So a
serializer that Pydantic runs only in JSON mode cannot apply, and the app refuses to start when a result class
or a return type has one, naming the action:

- a `field_serializer`, `model_serializer`, `PlainSerializer` or `WrapSerializer` with `when_used="json"` or
  `"json-unless-none"`. Use the default, `when_used="always"`, or `"unless-none"`;
- a `ser_json_*` setting other than the default in a model's, dataclass's or `TypedDict`'s config
  (`ser_json_timedelta`, `ser_json_temporal`, `ser_json_bytes`, `ser_json_inf_nan`);
- a serializer of yours, or of a library you use, that takes `info` and looks at `info.mode` or `info.mode_is_json()`. In a typed
  result it is never told that the answer is JSON. Let it do the same in every mode: to mask a value, mask it always. If the class
  comes from a library, return the values you need in a class of your own;
- a `field_serializer` for `"*"`, or for a name that the class does not declare, in a Pydantic model or a `TypedDict` that takes
  extra fields (`extra="allow"`, `extra_items=`). Pydantic does not run it on an extra field. For a name, declare the
  field. For `"*"`, name the declared fields in the serializer, and give the extra ones a type with a serializer:
  `__pydantic_extra__: dict[str, Masked]` in a model, `extra_items=Masked` in a `TypedDict` (from `typing_extensions` before
  Python 3.15). **`"*"` also covers each field that a child class adds, and a list of names does not:** give each of those a mask
  of its own (`ssn: Masked`). A field with an alias takes only the alias: a value sent under the field's own name is an extra one, so give
  the extra ones a mask there too.

**Bast only sees a check written as `info.mode` or `info.mode_is_json()` in the serializer's own code**, whatever the argument
is called. It does not see a check in a helper that the serializer calls, under a decorator, in a `functools.partial`, or written in
another way, such as `getattr(info, "mode")` or after `other = info`. The app then starts and what is done for JSON is skipped: a value
masked for JSON is sent as it is. Pydantic's own types,
such as `SecretStr` and `HttpUrl`, work as usual.

MCP does the same, and tells the client the shape. A tool whose action returns an object class declares an
`outputSchema`, the JSON Schema of that class, and every result carries `structuredContent` with the same
JSON as the text item. This holds when the return type is one object class. A tool that returns `X | None`,
`list[X]`, a page, a model, a `dict`, a scalar or a class inside a serializer declares no output schema and sends text only. See [MCP](../features/mcp.md#what-a-tool-returns).

### A serializer in the return type

A serializer of yours anywhere in the return type applies on every door, in a page template and in a cached answer: around a
value, a Bast model or a page, inside a `list` or another container, or in a generic class that you fill in
(`Box[Annotated[str, PlainSerializer(mask)]]`). Such a result is written by its declared type, so it must match it: a value of
the wrong type is `internal_error`, and a mutation saves nothing. The value that a `PlainSerializer` is given is not
checked: your function gets it as it is.

**The app starts only if every type beside the serializer is on this list.** Bast can be sure of these: the value that you
declare is written by its type, and any other object is refused.

- `str`, `int`, `float`, `bool`, `bytes`, `None`, `Decimal`, `UUID`, `date`, `datetime`, `time` and `timedelta`, a `Literal`,
  and an `Enum` whose values are plain;
- `list`, `dict`, `Mapping`, `tuple`, `set` and `frozenset`, each with its types given; a `Page` and an `OffsetPage`; a union whose value says which member it is;
- a Bast model;
- a Pydantic model, a dataclass and a `TypedDict`, if the type of every field that is sent is on the list;
- `Annotated` with one `PlainSerializer` or `WrapSerializer`, a `Field(...)`, a limit (`annotated_types`, `Strict`,
  `StringConstraints`), an `AfterValidator` or a `BeforeValidator`;
- Bast's `Id`, `Int32` and `AsString`, on the type each belongs to (`Id`, `Annotated[int, Int32]`, `Annotated[Decimal, AsString]`);
- Pydantic's `conint`, `confloat`, `condecimal`, `condate`, `FiniteFloat` and `UUID4` (and its other versions), which only limit
  a number, a date or a `UUID`;
- a `type` alias and a `NewType` of a type on the list.

**An ordinary class with a masked field is not affected.** `-> Card`, `Page[Card]`, `Sequence[Card]` and `Envelope[Card]` start
whatever the types of the other fields are, because `Card` masks its own field wherever the type names `Card`
([not under `Any`](../limitations.md#where-no-type-names-the-class)). So where a type is
refused in a generic class that you fill in with a mask, such as `Envelope[Masked]` with a field typed `HttpUrl`, put the
masked value in a class:

```python
class Card(BaseModel):
    token: Masked

async def handle(self, ctx: Context) -> Envelope[Card]: ...
```

For any type that is not on the list, the error names the return type, the refused type, where it is, and what to write in
its place:

| Refused | Write instead |
|---|---|
| `Any`, `object`, `JsonValue`, or a bare `list` or `dict` | The type of the value, or a class that declares its fields |
| `Sequence`, `Iterable`, a `deque`, `Collection` or another container | `list[Masked]` |
| A `NamedTuple`, or a tuple with an unpacked one in it: `tuple[int, *tuple[Masked, ...]]` | A dataclass, or a tuple with each item written out |
| `BigInt` | `Annotated[BigInt, PlainSerializer(str)]` |
| `AwareDatetime`, `NaiveDatetime`, `PastDate` or `FutureDate` | `datetime` or `date` |
| A `SecretStr`, a URL, a path, an IP address, a `Flag` or another type with its own way of being written | `str`, or the type with a `PlainSerializer(str)` on it |
| A type variable, also one bound to `Masked`, and a generic class used bare beside a mask | `list[Masked]`, `Box[Masked]` |
| `SerializeAsAny[...]`, a `Tag`, a `Discriminator` or a mark of your own that sets the schema | The type without it, or a `PlainSerializer` |
| A class that sets its own Pydantic schema, a `RootModel`, or a class with `extra="allow"` | A class that declares its fields |
| A class or a list in a `set` or in the key of a `dict` | `list[...]` |
| A serializer on one member of a union: `int \| Masked`, `Annotated[Note, PlainSerializer(public)] \| str`. Only `Masked \| None` is fine | A class with the masked field: `int \| Card` |
| A class or a `TypedDict` with a `@model_serializer`, its own or inherited, as one member of a union: `Card \| str` where `Card` has one. Only `Card \| None` is fine | A class that masks by its field (`token: Masked`) |
| A validator on a member that holds a mask: `Annotated[list[Masked], AfterValidator(check)] \| str` | The same |
| A union in which two members take the same value and one holds a mask: `list[str] \| list[Masked]` | A class for each |
| Two serializers for one value, one around the other | One serializer that does both |
| A serializer inside a type that a `PlainSerializer` writes, where it never runs | A `WrapSerializer` around it |
| A serializer with `when_used="json"` or `"json-unless-none"` | `when_used="always"` |
| An alias or a class that fills itself in with more each time | A class |

What a serializer says that it returns must be on the list too (`-> dict[str, int]`). There, `Any`, a bare `dict` and no type at
all are allowed: what it returns is then sent as a result with no declared type is.

**Return the class that you declare: a child of it is refused there.** In this example `Box[...]` is written by the fields
of `Box`, which would show the `token` that `PrivateBox` hides:

```python
type Masked = Annotated[str, PlainSerializer(lambda value: "***")]

@dataclass
class Box(Generic[T]):
    item: T
    token: str

@dataclass
class PrivateBox(Box[T], Generic[T]):
    token: Annotated[str, Field(exclude=True)]

async def handle(self, ctx: Context) -> Box[Masked]:
    return PrivateBox("a", "secret")  # internal_error, nothing saved
```

The log names both classes. Declare the class you return: `-> PrivateBox[Masked]`. Bast does not compare the two classes, so a
child that hides nothing is refused too, also in a list, in a page, inside another class or under a `WrapSerializer`. So is an
object of any other class, and one where a record or a `Literal` is declared. The one exception is a child of a class with
`polymorphic_serialization=True`: Pydantic writes it by its own class. A generator or another iterator is `internal_error`:
return a `list`.

A union sends the value by the first member that can write it. So a masked value whose type had changed on the way, in a
validator or by `use_enum_values=True`, would be sent by another member, without the mask. And the `@model_serializer` of a
`TypedDict` would be given the object of another member. This is why no member may have a serializer of its own there, on the
type or in the class: `tuple[Masked, Card | str]` does not start if `Card` has a `@model_serializer`. These start:

- `Card | None`, also where `Card` has one;
- `Card | Note`, `Card | str` and `Box[Masked] | int`, where the classes mask by their fields;
- `-> Card | str` where nothing else in the return type has a serializer.

Two things are not covered. A `model_dump()` that you override is not called, so a field it leaves out is sent. And a
generic class whose type variable has a mask as its default (`class Box[T = Masked]`), used bare (`-> Box`), counts as an
ordinary class: the mask applies, but neither the list nor the check of the returned class does. Write `Box[Masked]`. See
[the limitations](../limitations.md#hidden-fields).

Bast must be able to read the return type to know. An alias or a `NewType` of a name in quotes that says nothing at run time
(imported under `TYPE_CHECKING` only) is refused, also where there is no serializer.

Neither rule applies where no serializer stands outside an ordinary class (`-> Card`, `list[Card]`, `Card | None`,
`Page[Card]`, `Box[int]`), also if a field of `Card` has a serializer, which applies as always. There a child is not refused:
it is sent with its parent's fields. See [the limitations](../limitations.md#hidden-fields).

### When GraphQL cannot send a mutation's result

Bast builds a mutation's answer before the action commits. If GraphQL cannot send a value the client selected (an
`int` past 32 bits in an `Int` field, a `None` where the type has no null, a `NaN` in a `Float`), the action fails:

- nothing it wrote is saved, its events are not sent, and it is audited as `failed`. What it did outside the database
  (an email sent, a card charged) is not undone: do that in an event handler or a job. Work it had already committed in
  chunks stays, as after any error;
- the whole mutation field is `null`, with one `internal_error` naming the first such value, also when there are more.

A field the client did not select is not checked. The answer shows each record as it was just before the commit, as
REST's does, so a change an event handler makes to the returned object is not in it.

A client chooses what it selects, so it also chooses whether such a value is met. If an action must record something
whatever the client does (a failed attempt, a quota), return only values GraphQL can send:

- no `int` past 32 bits in an `Int` field: if a number can grow past that, declare it `BigInt`;
- no `NaN` or infinity in a `float` or a `Decimal`: return `None` in a field declared `float | None` instead;
- no custom serializer that turns a whole object into `None`, unless the field is declared `X | None`.

A variable used in an `@skip` or `@include` of a mutation's selection must not be `null`. Such a mutation is refused
with `bad_request` ("Variable '$yes': must not be null") before its action runs, even if the part it guards would have
been empty. Other mutations in the request still run. (On the mutation itself, as in `pay @include(if: $yes)`, GraphQL
refuses the whole request, and none of it runs.)

**Relations are the exception.** A relation field loads after the commit, so a value in it that GraphQL cannot send
is `null` with an error while the mutation stays saved. A query has nothing to undo: its failing field is `null` and
the rest of the object is answered.

### Known gaps

- A Pydantic model with `extra="allow"` sends its extra fields over REST, but they cannot be selected on
  GraphQL: the type has the declared fields only.
- GraphQL's `Int` is 32 bits, as it is for a model's fields. An `int` field beyond that range fails over
  GraphQL (`internal_error`, "The value of Count.total does not fit Int"). REST, MCP and the WebSocket send it
  as a number, of any size (beyond 64 bits too). Declare a field that can grow past 2,147,483,647 `BigInt`.
- A Pydantic model or a dataclass returned inside the result of an action declared **`-> Any` or `-> dict`** is
  written as Pydantic writes it, not by a declared type, so a `Decimal` in it may keep an exponent
  (`"1E+3"`). Declare the return type (`-> Invoice`) and it is written as `"1000"`, as on every other path.
- A `BigInt` in a union, a dict or a tuple is sent as a string on every door, GraphQL included, where such a
  value is `JSON` (`-> BigInt | str`, `-> dict[str, BigInt]`, or a field of a result class typed so). An
  exception, on every door alike: a `BigInt` inside one of two union members that both dump to an object. Bast
  cannot tell which member the value is, and a `BigInt` there may be sent as a number.
- These also send a `BigInt` as a number, on every door: a dataclass or a `TypedDict` that renames its keys with an alias,
  and a field that only the child has, when a class with `polymorphic_serialization=True` or `SerializeAsAny` returns a child.
  `-> SerializeAsAny[BigInt]` is a number on every door but GraphQL.
- A serializer that runs only in JSON mode or looks at `info.mode`, one for extra fields, and a `ser_json_*` setting are refused in a
  result class (see above), not applied.

## Enums

An `Enum` whose members' values are all strings (a `StrEnum`, a `str` mixin, or a plain `Enum` of strings) is a
GraphQL `enum` wherever an action uses it: a parameter, a field of an input class, a field of a result class, the
result itself, or a `list[...]` of any of these.

```python
import enum


class Role(enum.Enum):
    """What a member may do."""

    ADMINISTRATOR = "admin"
    MEMBER = "member"


class AddMember(Action):
    """Add a member."""

    async def handle(self, ctx: Context, email: str, role: Role = Role.MEMBER) -> Role:
        ...
```

```graphql
"""What a member may do."""
enum Role {
  ADMINISTRATOR
  MEMBER
}

type Mutation {
  """Add a member."""
  addMember(email: String!, role: Role): Role
}
```

- **The GraphQL values are the members' names; the stored values are the members' values.** A client writes
  `addMember(email: "a@example.com", role: ADMINISTRATOR)`, or sends `"ADMINISTRATOR"` in a variable. The action
  receives `Role.ADMINISTRATOR`, and a result `Role.ADMINISTRATOR` (or its value, `"admin"`) is sent as
  `ADMINISTRATOR`.
- **REST, MCP and the WebSocket are unchanged.** They take and send the value (`"admin"`), and the JSON Schema
  of the input lists the values (`"enum": ["admin", "member"]`).
- **One class is one type,** named after the class and described by its docstring. `bast.graphql_name` renames
  it, as for a result class. Two types with one name are a `ConfigurationError` when the app starts, and so is a
  member named something GraphQL cannot take as a value (`true`, `false`, `null`, or a name starting with `__`).
  The names of GraphQL's and Bast's own types (`String`, `JSON`, `Decimal`, `BigInt`, `Upload` and the like) are
  taken. An alias (a second name for a value, `TOP = "high"` beside `HIGH = "high"`) is not a value of its own:
  the type has `HIGH` only.
- **An unknown value is refused before the action runs,** as `bad_request`, with the argument or variable it came
  in, the field inside it, and never the value: `Argument 'role': not one of Role's values`, `Variable '$invite' at
  role: not one of Role's values`. REST answers the same value with `validation_error`.
- **A result that is not one of the values** fails its field as `internal_error`, "The value of Query.myRole does
  not fit Role", logged with that coordinate only.
- **What stays as it was:** an `IntEnum` or an enum with any value that is not a string is `JSON`, and a
  `Literal` is `String`. A model field cannot be an `Enum` (see [Models](../orm/reference-fields.md#field-types)).

## Subscribe to changes over GraphQL

Queries and mutations answer once. To have a screen update when a note changes, subscribe.

1. **Turn on `realtime`** in `config/app.py` and set up its broker (`REDIS_URL`, or `REALTIME_BROKER=memory` for
   one process). See [Realtime](../features/realtime.md#turning-it-on).

2. **Opt the model in.** It needs `list` and `get` exposed: subscribing is checked with the `list` policy, and
   each event with the `get` policy.

    ```python title="models/notes.py"
    from bast import Model


    class Note(Model):
        title: str
        body: str = ""
        # ... the other fields stay as they are

        class Meta:
            expose = ["list", "get", "update"]
            subscriptions = True  # noteCreated, noteUpdated, noteDeleted
    ```

3. **Restart the app and subscribe** from the client with the `graphql-ws` library (Apollo Client's
   `GraphQLWsLink` and urql use it). The credential goes in `connectionParams`, never in the URL:

    ```js
    import { createClient } from "graphql-ws";

    const client = createClient({
      url: "ws://localhost:8000/graphql",
      connectionParams: () => ({ token: accessToken }),
    });

    client.subscribe(
      { query: "subscription { noteCreated { id title } }" },
      { next: (event) => console.log(event.data), error: console.error, complete: () => {} },
    );
    ```

4. **Verify.** Create a note through either door (the `importNotes` call above). The subscriber receives
   it, read as itself:

    ```json
    {"noteCreated": {"id": 3, "title": "One"}}
    ```

    A subscriber that may not read the note receives nothing. A subscription the `list` policy refuses gets
    `data: null` and the error a refused query gets, then ends.

Every `save()` and `delete()` of the model publishes after its transaction commits, whichever action made it.
Events you raise yourself can be subscriptions too (`graphql.subscription("note.pinned", model=Note)`). The
protocol, the guarantees, the close codes and the test helpers are in [GraphQL
subscriptions](../features/graphql-subscriptions.md).

## The same error over both doors

A failure has one shape. Over REST it is the body, with its HTTP status. Over GraphQL the HTTP status
is `200` and the same `code` is in `errors[0].extensions.code`:

```json
{"error":{"code":"validation_error","message":"Invalid input","details":{"page_size":[{"code":"extra_forbidden","message":"Extra inputs are not permitted"}]}}}
```

That is the reply to `GET /api/notes?page_size=2`. Sending an empty title through both doors returned `validation_error` from each. The codes are
`unauthenticated` (401), `forbidden` (403), `not_found` (404), `validation_error` (422),
`method_not_allowed` (405), `too_large` (413), `unsupported_media_type` (415), `busy` (503) and
`internal_error` (500). `too_large` and `unsupported_media_type` come only from requests that can
carry a file (see [uploads](../features/storage.md#uploads-in-actions)). A GraphQL request that cannot be
parsed or validated, such as a field that does not exist, is `bad_request`. See the
[error reference](../reference/errors.md).

## Verify

Both calls above answer `imported: 2` and the notes appear in `GET /api/notes`.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `404 not_found` on a path you expect | The verb or the plural is not what you think. Work it out from the table above, or check `app.specs` |
| `405 method_not_allowed` | The path exists but not for that method. An action is always `POST`; the `Allow` header lists what works |
| `422` with `extra_forbidden` | A parameter the action does not take. Check the name and spelling |
| `422` `... is given by the URL and may not be sent again` | Take the id out of the body |
| GraphQL `bad_request`: `Field ... must have a selection of subfields` | The action returns a model, dataclass or `TypedDict`, which is an object type. Select its fields: `jobStatus(jobId: "...") { state }` |
| GraphQL `bad_request`: `Variable '$x' of type 'String!' used in position expecting type 'Decimal!'` | The argument is a `Decimal`. Declare the variable `Decimal!` and send a decimal string |
| GraphQL `bad_request`: `Argument 'x': a Decimal is a decimal string or an integer` | A float was sent for a `Decimal`. Send `"12.50"`, not `12.50` |
| GraphQL `internal_error`: `The value of Type.field does not fit Int` | An `int` result is past 32 bits. Declare it `BigInt`. In a mutation, [nothing was saved](#when-graphql-cannot-send-a-mutations-result) |
| GraphQL `bad_request`: `Cannot query field ...` | The field is not in the schema. Names are camelCase, and a write is under `mutation` |
| GraphQL `200` but `data` is `null` | The field failed. Read `errors[0].extensions.code` |
| A subscription WebSocket closes `4406`, or fails at once in a browser | The client did not offer `graphql-transport-ws`. Use the `graphql-ws` library, not `subscriptions-transport-ws` |
| A subscription WebSocket is refused with HTTP `403` | The page's origin is not `APP_URL` or in `CORS_ALLOWED_ORIGINS` |
| Subscribed, but nothing arrives | `realtime` is off, the model has no `Meta.subscriptions`, the change was rolled back or made with raw SQL, or the subscriber may not read the record |

## Related

- [Actions](../actions.md) and [Policies](../policies.md)
- [REST and GraphQL doors](../architecture/doors.md): how the two are built
- [GraphQL subscriptions](../features/graphql-subscriptions.md): live updates over `/graphql`
- [Calling actions through every door](../testing/http.md): the same two calls as tests
- [Protect an action](protect-an-action.md)
