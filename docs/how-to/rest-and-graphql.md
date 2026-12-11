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

    A `dict` result is the `JSON` scalar, so it takes no sub-selection.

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
  `?after=<next_cursor>` gives the next page. `next_cursor` is `null` on the last page.

## How GraphQL fields are chosen

- Names are camelCase: `notebook_id` is `notebookId`, `import_notes` is `importNotes`.
- An action that changes data (`mutates`, the default) is a `Mutation` field. One with
  `mutates = False` is a `Query` field.
- An exposed model has a `Query` field for the list (`notes(first: 1) { items { id } nextCursor }`) and
  one for a record (`note(id: 1) { id }`), and a `Mutation` field for each write.
- A pydantic or `TypedDict` parameter becomes an input type named `<ClassName>Input`.
- A record parameter becomes `<param>Id` on an action (`pinNote(noteId: 1)`) and `id` on a model's `get`.
- The query is `POST /graphql` with a JSON body holding `query` and optionally `variables`.
- With the `realtime` feature, a model that sets `Meta.subscriptions` also has `Subscription` fields
  (`noteCreated`, `noteUpdated(id)`, `noteDeleted(id)`), served over a WebSocket at `/graphql`. See below.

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
{"error":{"code":"validation_error","message":"Invalid input","details":[{"type":"extra_forbidden","loc":["page_size"],"msg":"Extra inputs are not permitted"}]}}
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
