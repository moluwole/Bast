# Testing over HTTP

Bast has no test client. To test a route, call the app the way a server would, with
`httpx.AsyncClient` over `httpx.ASGITransport`. The `client` fixture in
[the setup page](index.md#one-database-per-test) does that: it sends requests straight into the
ASGI app, in the same process, with no port and no server. REST (`/api/...`) and GraphQL
(`POST /graphql`) are both served by the same app object, so one client tests both doors.

!!! note "`ASGITransport` does not run the app's lifespan"
    httpx sends requests but not the ASGI start-up and shutdown events. So the start-up check that
    refuses SQL Server without `READ_COMMITTED_SNAPSHOT`, and the shutdown callbacks that close
    disks and the database, do not run in these tests. The `app` fixture disposes the engine itself.
    Bast's own end-to-end tests use the same transport the same way.

## Get a token

Most routes need a signed-in caller. Sign up through the real endpoints, in a helper:

```python
# tests/helpers.py
import httpx

PASSWORD = "a long passphrase here"


async def sign_up(client: httpx.AsyncClient, email: str, organization: str) -> dict[str, str]:
    """Register `email` (this creates the organization too) and return the headers for its calls."""
    response = await client.post(
        "/api/auth/register",
        json={"email": email, "password": PASSWORD, "name": email, "organization_name": organization},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    return {
        "Authorization": f"Bearer {body['access_token']}",
        "X-Organization": str(body["organization_id"]),
    }
```

- `POST /api/auth/register` answers `200` with `access_token`, `refresh_token`, `token_type` and,
  when `organizations` is on, `organization_id`. A password must be at least 12 characters. With
  `organizations` on, registering creates an organization and makes the user its `owner`; without
  it, the body has no `organization_name` and the response no `organization_id`, and the user has no
  roles ([Manage API keys and roles](../how-to/api-keys-and-roles.md)).
- `POST /api/auth/login` takes `email` and `password` and answers with the same three token fields.
- Send the access token as `Authorization: Bearer <token>`. Access tokens last 15 minutes
  (`ACCESS_TOKEN_TTL`), far longer than a test.
- With `organizations` on, also send `X-Organization: <id>` (the header name is
  `ORGANIZATION_HEADER`). Without it, a user acts in no organization.
- An API key goes in `X-API-Key` instead, never together with `Authorization`.

Returning the headers, not just the token, lets every call read `headers=headers`. Create a second
user with a second `sign_up` to test what someone else sees.

## REST

```python
# tests/test_http.py
import httpx

from tests.helpers import PASSWORD, sign_up


async def test_register_then_login(client: httpx.AsyncClient) -> None:
    await sign_up(client, "ada@example.com", "Acme")
    response = await client.post("/api/auth/login", json={"email": "ada@example.com", "password": PASSWORD})
    assert response.status_code == 200
    assert set(response.json()) == {"access_token", "refresh_token", "token_type"}


async def test_create_and_read_a_note_over_rest(client: httpx.AsyncClient) -> None:
    headers = await sign_up(client, "ada@example.com", "Acme")
    notebook = (await client.post("/api/notebooks", json={"name": "Work"}, headers=headers)).json()

    created = await client.post(
        "/api/notes", json={"notebook_id": notebook["id"], "title": "Plan"}, headers=headers
    )
    assert created.status_code == 200
    note = created.json()
    assert note["title"] == "Plan"
    assert note["pinned"] is False

    fetched = await client.get(f"/api/notes/{note['id']}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["id"] == note["id"]
```

The routes are fixed by rules (see [One action, REST and GraphQL](../how-to/rest-and-graphql.md#how-rest-routes-are-chosen)):
`POST /api/notebooks` is the generated `create` (status `201`); `POST /api/notes` is the `CreateNote`
action, which names `path = "/notes"` and answers `200`. A `POST` or `PATCH` takes a JSON object body.
A `GET` or `DELETE` takes query parameters, each at most once, and a `DELETE` answers `204` with an
empty body (`response.json()` would fail on it).

## GraphQL

```python
async def test_the_same_action_over_graphql(client: httpx.AsyncClient) -> None:
    headers = await sign_up(client, "ada@example.com", "Acme")
    await client.post("/api/notebooks", json={"name": "Work"}, headers=headers)

    response = await client.post(
        "/graphql",
        json={
            "query": "mutation($id: Int!, $title: String!) { createNote(notebookId: $id, title: $title) { id title } }",
            "variables": {"id": 1, "title": "Plan"},
        },
        headers=headers,
    )
    assert response.status_code == 200  # GraphQL answers 200 even when a field fails
    assert response.json() == {"data": {"createNote": {"id": 1, "title": "Plan"}}}
```

- GraphQL is `POST /graphql` with a JSON body holding `query` and optionally `variables`. The same
  headers authenticate it.
- Field and argument names are camelCase: `notebook_id` is `notebookId`. Actions that change data
  are `Mutation` fields; reads are `Query` fields.
- **The HTTP status is `200` whatever happens inside.** Look at `errors`, and at `data`, which is
  `null` for the field that failed. A request GraphQL cannot even parse or validate (an unknown field,
  a wrong variable type) is also `200`, with `extensions.code` of `bad_request`.

## The error body

Every refusal has one shape. Over REST it is the response body, with the HTTP status:

```json
{"error": {"code": "validation_error", "message": "Invalid input",
           "details": [{"type": "missing", "loc": ["title"], "msg": "Field required"}]}}
```

Over GraphQL the same `code` is `errors[0].extensions.code`, the `message` is `errors[0].message`, and
`extensions.details` is present for `validation_error`:

```python
async def test_validation_error_over_rest(client: httpx.AsyncClient) -> None:
    headers = await sign_up(client, "ada@example.com", "Acme")
    await client.post("/api/notebooks", json={"name": "Work"}, headers=headers)

    response = await client.post("/api/notes", json={"notebook_id": 1}, headers=headers)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["message"] == "Invalid input"
    assert error["details"] == [{"type": "missing", "loc": ["title"], "msg": "Field required"}]


async def test_validation_error_over_graphql(client: httpx.AsyncClient) -> None:
    headers = await sign_up(client, "ada@example.com", "Acme")
    await client.post("/api/notebooks", json={"name": "Work"}, headers=headers)

    response = await client.post(
        "/graphql",
        json={"query": 'mutation { createNote(notebookId: 1, title: "") { id } }'},
        headers=headers,
    )

    body = response.json()
    assert body["data"] == {"createNote": None}
    extensions = body["errors"][0]["extensions"]
    assert extensions["code"] == "validation_error"
    assert extensions["details"][0]["loc"] == ["title"]


async def test_an_unknown_route_has_the_same_error_body(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/nothing-here")
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Not found", "details": None}}


async def test_not_found_has_the_same_code_over_both_doors(client: httpx.AsyncClient) -> None:
    headers = await sign_up(client, "ada@example.com", "Acme")

    rest = await client.get("/api/notes/99", headers=headers)
    graphql = await client.post("/graphql", json={"query": "{ note(id: 99) { id } }"}, headers=headers)

    assert rest.status_code == 404
    assert graphql.status_code == 200  # the failure is in the body
    assert graphql.json()["data"] == {"note": None}
    assert rest.json()["error"]["code"] == graphql.json()["errors"][0]["extensions"]["code"] == "not_found"
    assert rest.json()["error"]["message"] == graphql.json()["errors"][0]["message"] == "Note not found"
```

The codes, and what produces each:

| `code` | REST status | Raised when |
|---|---|---|
| `unauthenticated` | 401 | Credentials are present but invalid or expired, or the account is inactive |
| `forbidden` | 403 | A policy said no, or the caller is not a member of the organization named by the header |
| `not_found` | 404 | The record does not exist, is in another organization, or a scope hides it; also an unknown route |
| `validation_error` | 422 | The input is invalid, including a body that is not a JSON object and a bad organization header |
| `method_not_allowed` | 405 | The path exists but not for that method (REST only; the response has an `Allow` header) |
| `busy` | 503 | The database could not give a lock in time; `Retry-After: 1`. No `details` |
| `bad_request` | 400 (Starlette's own) or 200 (GraphQL) | A request GraphQL refuses, such as an unknown field or a query that is too deep |
| `internal_error` | 500 | Anything else. The message is always `Internal server error`; the real error is logged |

`details` is `null` unless the error has some: validation errors carry a list (pydantic's `type`,
`loc`, `msg`) or an object keyed by field (`{"email": "Already registered"}`). Your own
`InvalidInput("...", details={...})` fills it. See the [error reference](../reference/errors.md).

!!! warning "Do not assert on the text of a 500"
    A server error never shows its message, so a test that expects the cause in the body will fail by
    design. To see the cause, run the action with `bast.run_action` (see
    [Testing a Bast app](index.md#unit-test-an-action)): there the exception is raised as it is.

## Tips

- **Assert the status and the `code`, and the `message` only when it is part of your contract.**
  Messages can be reworded; codes are stable.
- **Seed through the app, or through `bast.context`.** Sign up and `POST` for the flows a user can
  do, and `async with bast.context(actor=bast.system("seed"), org=1):` for rows no endpoint creates.
  See [Write scripts and seeds](../how-to/scripts-and-seeds.md).
- **IDs start at 1 in a fresh database**, so `notebook_id: 1` is safe in a test that created one
  notebook. Prefer the id from the response when a test creates several.
- **One client, both doors.** To run a test through REST and then GraphQL, parametrize it on the
  door and keep a small table of operations, as `tests/e2e/doors.py` in the repository does. That
  file is Bast's own test helper, not an API; copy the idea, not the import.

## Related

- [Testing a Bast app](index.md)
- [Auth, policies and tenancy](auth-and-tenancy.md)
- [One action, REST and GraphQL](../how-to/rest-and-graphql.md)
