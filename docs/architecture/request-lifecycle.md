# Request lifecycle

This page follows one REST request from the socket to the response. GraphQL takes the same path from
"resolve the caller" onward; the [doors page](doors.md#graphql) says where it differs.

Source: [`app.py`](https://github.com/moluwole/Bast/blob/main/src/bast/app.py),
[`rest.py`](https://github.com/moluwole/Bast/blob/main/src/bast/rest.py),
[`doors.py`](https://github.com/moluwole/Bast/blob/main/src/bast/doors.py),
[`auth/request.py`](https://github.com/moluwole/Bast/blob/main/src/bast/auth/request.py),
[`organizations/request.py`](https://github.com/moluwole/Bast/blob/main/src/bast/organizations/request.py).

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as Granian
    participant S as Starlette router
    participant R as rest.handle
    participant Q as Request session<br/>(database feature)
    participant D as doors.resolve_caller
    participant A as run_action<br/>(pipeline)

    C->>G: HTTP request
    G->>S: ASGI scope, receive, send
    S->>R: route matched on path and method
    alt POST or PATCH
        R->>R: read the whole body
    end
    R->>Q: open request session (no connection yet)
    R->>R: parse {id} from the URL (404 if malformed)
    R->>D: resolve_caller(spec, headers)
    D->>D: auth step, then organization step<br/>(one shared read-only lookup)
    D-->>R: Caller(actor, organization_id), or an error
    R->>R: read input: JSON body or query parameters
    R->>A: run_action(spec, input, actor, organization, via="rest", render=dumps)
    A-->>R: JSON bytes, rendered before the commit
    R->>Q: close request session
    R-->>C: response (200, 201 or 204)
    Note over R,C: A BastError becomes the error body and status.<br/>Anything else becomes a generic 500.
```

## 1. Granian and Starlette

[Granian](https://github.com/emmett-framework/granian) is the ASGI server (`panther run` starts it
with `interface=ASGI`). It calls the `Bast` object, which forwards the scope to its Starlette
application. Starlette matches the path. Bast builds one Starlette `Route` per path and dispatches on
the method itself, so `GET /api/notes` and `POST /api/notes` share a route. A `HEAD` request is
served as `GET`.

A path or method that matches nothing never reaches an action. Starlette's 404 and 405 are rewritten
into Bast's error body (`not_found`, `method_not_allowed`).

## 2. The body is read first

For `POST` and `PATCH`, the door reads the whole request body before it opens the request session
([`handle`](https://github.com/moluwole/Bast/blob/main/src/bast/rest.py)). A client that sends its
body slowly then holds no database connection while it does. The body is parsed later, after the
caller is resolved, so a refused caller is refused before its input is looked at.

The cost is that an unauthenticated request's body is read before it is refused. So every body is
capped first, below every door and every middleware
([`bast.body_limit`](https://github.com/moluwole/Bast/blob/main/src/bast/body_limit.py)): at
`REQUEST_MAX_BYTES` (1 MiB), or `REQUEST_UPLOAD_MAX_BYTES` for a multipart body to a route whose action takes an `Upload`.
A `Content-Length` over the cap is refused before a byte is read, and a streamed body the moment it
passes it, with `413 too_large`. An oversized body is not audited: it is refused before the caller is
known (see [limitations](../limitations.md#operations)).

## 3. The request session

With the `database` feature on, the door opens a request session around everything that follows. It
holds no connection yet. The caller lookup and the action share it and its one transaction, and the
audit entry, when there is one, is written on it afterwards. [Transactions and
events](transactions-and-events.md) has the detail. Without `database`, no session exists and this
step does nothing.

## 4. Parse the URL id

If the route has an `{id}` (`GET /api/notes/{id}`, `POST /api/notes/{id}/pin`), it must match
`[0-9]{1,18}`. Anything else is `not_found`, not a validation error: a route never reveals what an
id is supposed to look like.

## 5. Resolve the caller

`resolve_caller` turns headers into a `Caller`: an actor and an organization id
([`doors.py`](https://github.com/moluwole/Bast/blob/main/src/bast/doors.py)).

1. An organization header (`X-Organization` by default) on an app without `organizations` is refused
   with `422 validation_error`, for every action. A client that expects tenancy must not silently get
   unscoped data.
2. With no caller step installed (no `auth`), the caller is anonymous, in no organization.
3. For an action whose policy is exactly `"public"`, the organization header is stripped before the
   steps run. Credentials are still resolved, but the action runs in no organization.
4. Otherwise the installed steps run in order over the headers, each given the previous step's
   result: first `auth`, then `organizations`. They share one read-only lookup (one session, one
   transaction), so they do not each open their own.

### The auth step

[`AuthStep`](https://github.com/moluwole/Bast/blob/main/src/bast/auth/request.py) reads one of two
headers:

- `Authorization: Bearer <access token>`: decodes the HS256 JWT (signature, expiry, token type, the
  `sub` and `gen` claims). The token alone proves nothing about the account, so the step then checks
  the user exists, is active and still in the token's session generation. Without `organizations`,
  that check and the user's app-wide roles are one query. With `organizations`, the check is
  deferred to the next step (below).
- `X-API-Key: bast_<prefix>_<secret>`: looks the key up by its prefix and compares the SHA-256 of the
  presented key with the stored hash in constant time.
- Neither: the caller as it was given (anonymous).

Both headers at once, or either sent twice, is `422`. A bad, expired or inactive-user token is
`401`.

### The organization step

[`OrganizationStep`](https://github.com/moluwole/Bast/blob/main/src/bast/organizations/request.py)
reads the organization header:

- **No header:** the caller as `auth` left it, with the user's account checked. The pipeline then refuses the call
  (`403` `organization_required`) if it needs an organization: before anything is looked up when the action shows it,
  else when its code first reaches an organization's records. See
  [A call that names no organization](../features/organizations.md#a-call-that-names-no-organization).
- **A user:** must be an active member of that organization, and gets that membership's role as their
  only role. The account check and the membership come back in one query (user left-joined to
  `memberships`, the status part of the join). A non-member, or a suspended member, is refused with `403`
  (`CallerDenied`). The app's `membership_check`, if it has one, is then asked about the active
  membership; a refusal there is the same `403`.
- **An API key:** the header must name the key's own organization, else `403`.
- **No credentials:** `401`, because you cannot act in an organization anonymously.
- A header that is not an integer, or sent twice, is `422`.
- **An action with `organization_argument`:** the door reads the input first and the step reads that
  argument as the header (a header that names another organization is `422`). A non-member, an
  organization that does not exist and another organization's API key are all `404`
  "Organization not found" (`OrganizationNotFound`, code `organization_not_found`); with `ORGANIZATION_REFUSAL=not_found` the header's
  refusals are too. See [the organization as an argument](../features/organizations.md#the-organization-as-an-argument).

**A deferred check is never lost.** The fold remembers every user a step left unchecked, with the
token's session generation, and once every step has run it checks the account of any whose check it
did not see pass. A caller step installed between `auth` and `organizations` (or among the steps another
step runs itself, as the MCP door's personal-token step does) that rebuilds the caller and drops the
pending user therefore cannot let a deactivated or signed-out user through: the request is still
`401`. With the built-in steps the organization step's check is seen, so this costs no query.

**Which error wins.** The order is fixed, and a test pins it: a bad or expired token, or a user who
is gone or inactive, is `401` before the organization header is even looked at. Then a malformed
header is `422`. Then a non-member is `403`. Run against a small SQLite app with `database`, `auth` and `organizations` on, a bad token with a
malformed organization header answered `401`; a valid token naming an organization it does not
belong to answered `403`; an organization header with no credentials answered `401`.

### A refused caller is audited

If the caller step raises, the door writes an audit entry for mutating actions (and actions with
`audit_reads`) before it answers, with outcome `denied`: for a `PolicyDenied` (a non-member), and for
an `Unauthenticated` when credentials were presented. The entry has no organization, because none
was entered, and its inputs hold only the organization the header claimed. The request's own input
is never read. Unauthenticated requests with no credentials at all are not audited.

## 6. Read the input

`POST` and `PATCH` take a JSON object body (an empty body is `{}`; anything else that is not a JSON
object is `422`). `GET` and `DELETE` take query parameters, each at most once. The `{id}` of the URL
fills the action's first record parameter (`<param>_id`); sending the same field in the body or query
is `422`. Parsing is pydantic_core's `from_json`, through `bast._json`. Unknown fields are refused later, at validation, because input models
forbid extra fields.

## 7. Run the action

The door calls `run_action(...)` with `via="rest"` and, unless the route answers `204`, a `render`
function. The [action pipeline](action-pipeline.md) validates the input, runs the policy and
`handle`, and then renders the result to JSON inside the action's transaction, before it commits.

## 8. Serialization

`render` is [`serialization.dumps`](https://github.com/moluwole/Bast/blob/main/src/bast/serialization.py).
A record, or a page of records of one model, is written straight to JSON bytes by the model's output
model (Pydantic's Rust-backed `dump_json`). Anything else (a dict, a list, a Pydantic model, a scalar)
is converted to plain values and encoded with pydantic_core's `to_json`, through `bast._json`. The bytes are
the same as `bast._json.dumps(to_jsonable(value))`; a test pins that. `Decimal` is a string, never with an exponent, datetimes are ISO 8601 with
`Z` for UTC, and a value Bast does not know how to show is a `TypeError`, which fails the action
rather than guessing with `repr`.

Rendering before the commit is a deliberate trade, [explained in the performance
page](performance.md#what-the-measurements-changed): the rows are dropped before the commit round
trip, at the price of holding the transaction a few tens of microseconds longer.

## 9. The response

Success: the status is `200`, `201` (create) or `204` (delete, empty body), `Content-Type:
application/json`.

Failure is rendered by `error_response`:

- A `BastError` below 500 becomes `{"error": {"code", "message", "details"}}` with its status.
- A `BastError` of 500 or above, or any other exception, is logged on the `bast.rest` logger with its
  traceback and answered `500` with the fixed message `Internal server error` and code
  `internal_error`. **The message of a 5xx is never shown**, because exception text can hold table
  names, values and secrets. Checked with an action that raised a `RuntimeError` whose text held a
  password: the client saw only the generic message.
- `Busy` (a database lock wait that timed out) is the exception: it answers `503`, with a
  `Retry-After` header, without a traceback.

The error body is documented, with examples, in the [errors reference](../reference/errors.md).

## Related

- [The action pipeline](action-pipeline.md), the part between steps 7 and 8.
- [Authentication and policies](auth-and-policies.md) for the tokens and keys in step 5.
- [Tenant isolation](tenant-isolation.md) for what the organization does after step 5.
