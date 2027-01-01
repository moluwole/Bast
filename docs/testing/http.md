# Calling actions through every door

An action is served through five doors: REST, GraphQL, the MCP tool door, the WebSocket door, and an internal
call that skips HTTP. The pipeline behind them is the same, so a test of the action should not care which door
it came through. `TestClient.call` makes that true: it runs an action through the door you name and
answers with the same `Result` from each.

This page assumes the setup from [Testing a Bast app](index.md).

## Call an action

```python
result = await client.call("write_memo", {"text": "Order paper"}, via="graphql")
```

- The first argument is the action's name (`write_memo`, `get_note`, `list_notes`). The CRUD actions
  of a model are named from the verb and the model: `create_note`, `get_note`, `list_notes`.
- The inputs are a dict, spelled as REST takes them: snake_case names, and a record as `<param>_id`.
  `get_note` takes `{"note_id": 1}`. The client does the translation for each door: URL and query
  string or JSON body for REST, camelCase arguments and `id` for GraphQL, the tool's arguments for
  the tool door. Values may be Python ones (`Decimal`, `datetime`, `UUID`): they are sent the way JSON
  carries them.
- `via` is `"rest"` (the default; `"graphql"` in an app that [turns the REST door off](../architecture/doors.md#turning-a-door-off)), `"graphql"`, `"tool"`, `"websocket"` or `"internal"`. `bast.testing.ALL_DOORS`
  lists all five.

A test that runs through every door:

```python title="examples/memos/tests/test_doors.py"
--8<-- "examples/memos/tests/test_doors.py:every-door"
```

The imports are `pytest`, `ALL_DOORS`, `TestClient` and `Via` from `bast.testing`. Each of the five
parametrized runs makes the call through a different door and checks the same two lines.

## The same data through every door

`data` is the same whichever door answered: the dict REST's JSON body would be. One difference: a key
that an action leaves out of its `TypedDict` result (`NotRequired`), such as `ok` when `register` answers tokens, is
absent there and `None` through GraphQL.

```python title="examples/memos/tests/test_doors.py"
--8<-- "examples/memos/tests/test_doors.py:same-data"
```

What the client does so that holds:

- **GraphQL answers in the schema's own names** (`author_id`), which are REST's keys, not the camelCase
  of the query (`authorId`). Values inside a JSON scalar are the action's own and are left as they are.
  By default it selects the scalar and enum fields of the action's return type, through a page's
  `items`, and no relations. A [typed result](../how-to/rest-and-graphql.md#typed-results-payloads-value-objects-and-read-models)
  is selected down through its object fields (a type already on the path is only `__typename`), and its
  fields are mapped back to the keys REST sends. A union field is skipped: pass `select=` to read one.
- **A delete gives `data` of `None`** through every door (REST answers 204 with no body).
- **A list gives a page**: `{"items": [...], "next_cursor": ...}`, or for a numbered list (`Meta.pagination =
  "offset"`) `{"items": [...], "total_count": ..., "page": ..., "page_size": ..., "has_next_page": ...}`.
- **The internal door** runs the same pipeline in the process and renders the result as the other doors
  do.

## Result

| Member | Meaning |
|---|---|
| `data` | The answer, on success. |
| `error`, `message`, `details` | On a failure: the error `code` (`forbidden`, `not_found`, `validation_error`, ...), its message, and its `details`. |
| `status` | The HTTP status for REST. `200` for GraphQL and the realtime door, which carry an error in the body. For a tool call, the status of the error's code (see below). For `internal`, the error's own status. |
| `raw` | The `httpx.Response`, for the doors that have one (not `internal`). |
| `via` | The door that answered. |
| `ok()` | The `data`, or an `AssertionError` that names the error code and message. |
| `failed_with(code)` | `True` when the call failed with that `code`. |
| `assert_error(code, details=None)` | Assert the call failed with `code` and, if given, exactly these `details`. |

`failed_with` checks the status the door really uses. Over REST the status must be the code's own:
`not_found` with a 500 is not `failed_with("not_found")`. GraphQL always answers `200`, and so do
tool calls, so there the code in the body is what counts.

A tool call's `status` is not one the server sent: it is inferred from the code
(`bast.testing.result.status_for`). Under an [`ERROR_CODES`](../reference/errors.md) mapping that shows
several of Bast's codes as one, or shows one of Bast's codes as another of Bast's (`forbidden` as
`not_found`), that inference is ambiguous: it answers the status of the first of Bast's codes shown that way.
Do not assert a tool call's `status` under such a mapping; assert its code, or check the status is among
`bast.testing.result.statuses_for(code)`, every status that code may come with.

```python title="examples/memos/tests/test_doors.py"
--8<-- "examples/memos/tests/test_doors.py:status"
```

## Errors are the same, too

An action that fails fails the same way through every door. A refused call:

```python title="examples/memos/tests/test_doors.py"
--8<-- "examples/memos/tests/test_doors.py:errors"
```

Validation errors carry `details`. The notes app's `create_note` refuses a blank and a duplicate title:

```python title="examples/notes/tests/test_notes.py"
--8<-- "examples/notes/tests/test_notes.py:invalid"
```

The codes and statuses are on [Errors](../reference/errors.md). A call that is not an outcome of the app
but a mistake in the test raises instead of returning:

| Raises | When |
|---|---|
| `LookupError` | The app has no such action, or the door does not serve it: an internal-only action (call it with `via="internal"`), an action that is not a tool, an app without `mcp` (or `realtime`, for `via="websocket"`), a door the app turns off (`Bast(doors=...)`), an action with no REST route. |
| `ValueError` | `via` is not one of the five, `select=` without `via="graphql"`, or a REST call missing the input that fills its URL. |
| `RuntimeError` | The client is not running (`async with TestClient(app)`, or the `client` fixture). |

To check which doors serve an action, ask:

```python title="examples/memos/tests/test_doors.py"
--8<-- "examples/memos/tests/test_doors.py:doors-for"
```

`doors_for(app, action)` answers the doors in `ALL_DOORS` order, so you can parametrize over only the
doors that exist.

## GraphQL

Pass `select=` to choose what to read. It is the selection set, for `via="graphql"` only, and it
replaces the default:

```python title="examples/memos/tests/test_doors.py"
--8<-- "examples/memos/tests/test_doors.py:select"
```

To send a document of your own, use `client.graphql(document, variables)`. The variables are sent as you
give them (camelCase names, JSON values), and the answer is the raw response body, with `data` and,
when there are any, `errors`:

```python title="examples/memos/tests/test_doors.py"
--8<-- "examples/memos/tests/test_doors.py:graphql-raw"
```

Here the names are the schema's: `memo`, not `get_memo`, and `memoId` or `id`, not `memo_id`. To find an
action's name in the schema without hardcoding it, ask `bast.graphql.root_field`:

```python title="examples/memos/tests/test_doors.py"
--8<-- "examples/memos/tests/test_doors.py:root-field"
```

It answers a `RootField` with the root (`query` or `mutation`), the field name and the argument names.
It is the rule the schema builder and the client share. An input model field that REST accepts under an
alias is found by that alias; the field's `bast.graphql.INPUT_KEY` metadata carries the key REST accepts.

## The WebSocket door

`client.call(..., via="websocket")` needs the `realtime` feature. It opens a connection, sends `auth` with the
view's credential and organization, makes the call, and closes the connection, so each call counts against
`REALTIME_MAX_CONNECTIONS_PER_USER` only while it runs. Concurrent calls wait their turn to connect and
authenticate, at most `REALTIME_MAX_PENDING_PER_ADDRESS` at once (every test connection comes from one address,
and the door caps those waiting for `auth` per address), then run side by side. If the credential is refused at `auth` it does not
raise: it returns a failed `Result` carrying the error. To make several calls on one connection, or to test
pushes, use `client.websocket()`: see [Realtime](../features/realtime.md#testing).

GraphQL subscriptions have their own helpers: `client.subscribe(document, variables)` opens one and collects its
events, `client.graphql_socket()` holds several on one connection, and
`bast.testing.graphql_docs.subscription_document` writes the document. See [GraphQL
subscriptions](../features/graphql-subscriptions.md#testing).

## The tool door

`client.call(..., via="tool")` finds the tool for the action and calls it. Two methods give you the
door as an MCP client sees it:

- `await client.tools()` is `tools/list`: one definition (`name`, `description`, `inputSchema`, ...) per
  tool.
- `await client.tool(name, arguments)` calls the tool `name` with exactly these arguments, and answers a
  `Result`. It does no lookup: a name the app does not have gets the door's own answer, not a
  `LookupError`. It raises `LookupError` only when the app does not have the `mcp` feature.

```python title="examples/memos/tests/test_doors.py"
--8<-- "examples/memos/tests/test_doors.py:tool"
```

An action is a tool when it says `tool = True`, and a model's CRUD actions are tools when they are in
`Meta.tools`; see [MCP](../features/mcp.md). The tool door takes the same credentials as the other
doors: a user's access token or an API key. It also takes a
[personal MCP token](../features/mcp-tokens.md), which only `/mcp` accepts: to test one, create it
through its action and send it with `client.with_headers({"Authorization": f"Bearer {token}"})` and
`via="tool"`.

## Raw HTTP

`client.rest` is an `httpx.AsyncClient` onto the app, in process. Use it for what is not an action:
a health check, a signed file link, the OpenAPI document, or the exact status line.

```python title="examples/memos/tests/test_doors.py"
--8<-- "examples/memos/tests/test_doors.py:rest"
```

The client sends the caller's credentials and organization on every request. A header you give on one
request wins over the caller's, so a test can send a deliberately wrong token:

```python title="examples/memos/tests/test_acting.py"
--8<-- "examples/memos/tests/test_acting.py:per-call-headers"
```

A system view (`as_system`) has no credentials to send, so `.rest`, `graphql`, `tool` and `tools` on
one raise `ValueError`: it makes internal calls only. See
[Auth, policies and tenancy](auth-and-tenancy.md).

## The app's start-up runs

`TestClient` runs the app's lifespan as a server does: its start-up before the first call, its shutdown
when the client stops. If start-up fails, entering the client (`async with`, or the `client` fixture) raises `RuntimeError` with the reason.
That is the difference from calling the app through a bare `httpx.ASGITransport`, which never runs it.

## Tips

- **Seed with the client** (`client.users`, `client.orgs`, factories) rather than through the doors you
  are not testing. A test that is about pinning a note should not depend on sign-up working. See
  [Factories](factories.md).
- **Seed outside the pipeline with `bast.context`** when you need a row no action creates:
  `async with bast.context(actor=bast.system("seed"), org=1): ...`. See
  [Write scripts and seeds](../how-to/scripts-and-seeds.md).
- **Do not branch on the door inside a test.** If one door behaves differently, that is a finding. Give
  it a test of its own, or leave the door out of the parametrization.

## Related

- [Testing a Bast app](index.md)
- [Auth, policies and tenancy](auth-and-tenancy.md)
- [Errors](../reference/errors.md)
- [REST, GraphQL, MCP and WebSocket doors](../architecture/doors.md)
- [Realtime (WebSockets)](../features/realtime.md#testing)
- [Testing reference](../reference/testing.md)
