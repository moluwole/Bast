# Errors

Every error Bast raises on purpose is a subclass of `BastError`, with a stable `code` and an HTTP
`status`. Import them from `bast.errors`. `Busy`, `RateLimitUnavailable`, `TooLarge`,
`UnsupportedMediaType` and `NotRetryable` are only available there. The others are also exported from `bast`.

Raise one from `handle` to answer a client with that status and code. Anything that is not a `BastError`
is a `500` with a generic message.

## Summary

| Class | Status | Code | When it is raised | Retried by jobs? |
|---|---:|---|---|---|
| `Unauthenticated` | 401 | `unauthenticated` | Missing, bad or expired credentials, or an inactive account | Yes, if raised by `handle`. A stored actor that fails the look-up when the job starts parks the job as `denied` |
| `PolicyDenied` | 403 | `forbidden` | A policy said no, or a user named an organization they are not in. Also the flush checks of [tenant isolation](../architecture/tenant-isolation.md) | No: parked as `denied` |
| `NotFound` | 404 | `not_found` | The record does not exist, or the caller cannot see it. Also a URL id that is malformed | No: parked as `failed` |
| `InvalidInput` | 422 | `validation_error` | Input refused: validation, a body that is not a JSON object, an organization header on an app without `organizations`, a database constraint or a bad value | No: parked as `failed` |
| `TooLarge` | 413 | `too_large` | Bast raises it only in and below the doors: a request body over `REQUEST_MAX_BYTES`, or a multipart body over `REQUEST_UPLOAD_MAX_BYTES` (a REST route whose action takes an `Upload`, or GraphQL). Nothing ran, and it is not audited | Yes, if raised by `handle` |
| `UnsupportedMediaType` | 415 | `unsupported_media_type` | Bast raises it only in the REST door: a body of a content type the action does not take (see [uploads](../features/storage.md#sending-a-file-over-rest)). Nothing ran | Yes, if raised by `handle` |
| `RateLimited` | 429 | `rate_limited` | The caller is over a [rate limit](../features/rate-limiting.md). Nothing ran | Yes. Jobs are never rate limited, so a job meets it only when its own code raises it |
| `Busy` | 503 | `busy` | A database lock wait or statement timed out | Yes |
| `RateLimitUnavailable` | 503 | `busy` | The rate-limit store could not be reached and a limit on the action fails closed. A `Busy`, answered the same way | Yes |
| `AiLimitReached` | 429 | `ai_limit_reached` | The organization has reached its monthly [AI usage limit](../features/ai.md#the-limit). Nothing was sent to a model. No `Retry-After` | Yes |
| `AiUnavailable` | 503 | `ai_unavailable` | The AI model could not answer within its retries and deadline, or, with a limit set, the usage store could not be reached. A `Busy` answered the same way, with `Retry-After` when the provider said how long | Yes |
| `AiRefused` | 422 | `ai_refused` | The AI model declined to answer. The message never carries the provider's reason | Yes |
| `AiInvalidAnswer` | 500 | `internal_error` | A typed answer from `ai.extract` that did not validate, even after its one retry. Every door answers it as its internal error and never shows the model's text | Yes |
| `MissingContextError` | 500 | `internal_error` | Database code ran outside a Bast context | Yes |
| `ConfigurationError` | 500 | `internal_error` | The app is set up wrongly: a feature is off, a setting is missing, a read-only action wrote | No: parked as `failed` |
| `RelationNotLoaded` | 500 | `internal_error` | A relation attribute was read directly instead of through `await obj.related(name)` | Yes |
| Any other exception | 500 | `internal_error` | A bug, or a failure of a service | Yes, until retries run out |
| `BastError` (base) | 500 | `internal_error` | Not raised on its own | Yes |

Also, not raised by actions:

| Where | Status | Code |
|---|---:|---|
| No route matches (REST) | 404 | `not_found` |
| The route exists but not for that method | 405 | `method_not_allowed` |
| Another HTTP error from Starlette | its own | `bad_request` |
| GraphQL: a request that is wrong in itself | 200, in the body | `bad_request` |
| GraphQL: `GET`, or a batched request | 405 or 400 | `method_not_allowed`, `bad_request` |

`NotRetryable` is a marker class, not an error. An exception that subclasses it is parked at once by the
job runner, whatever retries are left. Bast's `PermanentMailError` is one.

The "Retried by jobs?" column is the runner's rule: `PolicyDenied`, `NotFound`, `InvalidInput`,
`ConfigurationError` and any `NotRetryable` error park the job at once, and any other error is retried with
backoff until the job's `retries` run out. See [how jobs are delivered](../architecture/jobs.md#4-the-worker).

## The REST error body

Every error response has the same JSON shape:

```json
{
  "error": {
    "code": "validation_error",
    "message": "Invalid input",
    "details": [
      {"type": "less_than_equal", "loc": ["stars"], "msg": "Input should be less than or equal to 5"}
    ]
  }
}
```

- `code` is stable and meant for programs. Branch on it, not on `message`.
- `message` is for people. It can change between releases. For `5xx`, it is always
  `Internal server error`.
- `details` is `null` except for `validation_error` and `rate_limited`. For a validation error it is a
  list of objects with `type`, `loc` (the path of the field) and `msg`. It never holds the submitted
  values. For `rate_limited` it is `{"retry_after": n}`, the same whole seconds as the `Retry-After`
  header.

Examples, from a running app:

=== "Validation error (422)"

    ```json
    {"error":{"code":"validation_error","message":"Invalid input","details":[{"type":"missing","loc":["name"],"msg":"Field required"}]}}
    ```

=== "Bad JSON body (422)"

    ```json
    {"error":{"code":"validation_error","message":"The request body is not valid JSON","details":null}}
    ```

=== "Forbidden (403)"

    ```json
    {"error":{"code":"forbidden","message":"You are not allowed to do this","details":null}}
    ```

=== "Not found (404)"

    ```json
    {"error":{"code":"not_found","message":"Not found","details":null}}
    ```

=== "Wrong method (405)"

    ```json
    {"error":{"code":"method_not_allowed","message":"Method not allowed","details":null}}
    ```

=== "Rate limited (429)"

    ```json
    {"error":{"code":"rate_limited","message":"Too many requests","details":{"retry_after":42}}}
    ```

=== "Server error (500)"

    ```json
    {"error":{"code":"internal_error","message":"Internal server error","details":null}}
    ```

The message of a `500` is fixed on purpose: exception text can contain table names, values and secrets.
The real error is logged on the `bast.rest` logger with its traceback.

A `503` from `Busy` carries a `Retry-After: 1` header and is logged as a warning, without a traceback.
A `RateLimitUnavailable` is answered the same way, but not logged per request: the limiter logs the store
outage itself, at most once a minute. A `429` from `RateLimited` carries `Retry-After` with the seconds
until the call can succeed.

An empty request body for `POST` or `PATCH` is `{}`. A body that is not valid JSON, or is JSON but not an
object, is a `422`. So is a body nested more than `REQUEST_MAX_JSON_DEPTH` (64) arrays and objects deep,
refused before it is decoded: "The JSON is nested more deeply than allowed (64 levels)".

## A database refusal

A unique, foreign-key, not-null or check violation, or a value the database rejects, is `InvalidInput`.
`save()`, `delete()`, a query and an action all answer it this way. A lock wait that timed out is
`Busy`. The message never quotes the database: it says only that the record conflicts with existing
data or that the value was invalid. The database's error is not chained either, because SQLAlchemy's
error holds every bound value of the statement. Both `__cause__` and `__context__` are `None`.

What an operator needs is on the error as `database`, a `DatabaseRefusal` that names no values:

| Field | What it holds |
|---|---|
| `error` | SQLAlchemy's class: `IntegrityError`, `DataError`, `OperationalError` or `StatementError` |
| `code` | The driver's code: the SQLSTATE on PostgreSQL (such as `23505`) and SQL Server (such as `23000`), the result code's name on SQLite (such as `SQLITE_CONSTRAINT_UNIQUE`), or the error number on MySQL (such as `1062`) |
| `constraint` | The constraint's name (PostgreSQL), or the `table.column` list (SQLite). `None` on MySQL and SQL Server, whose messages quote the row's values beside the name |

`database` is `None` on any error that did not come from the database.

A refusal rolls back the context's transaction. If your code catches the `InvalidInput` from `save()`,
do not go on using the context's session: SQLAlchemy refuses it with a `PendingRollbackError`, whose
message repeats the database's error text. Let the error leave the context, or start a new one.

## The GraphQL error shape

GraphQL answers `200` for a request it could run, even when a field failed. Errors are in the `errors`
array of the body, next to `data`:

```json
{
  "data": {"rate": null},
  "errors": [
    {
      "message": "Invalid input",
      "locations": [{"line": 1, "column": 12}],
      "path": ["rate"],
      "extensions": {
        "code": "validation_error",
        "details": [
          {"type": "less_than_equal", "loc": ["stars"], "msg": "Input should be less than or equal to 5"}
        ]
      }
    }
  ]
}
```

- `extensions.code` is the same code as over REST. `extensions.details` appears for `validation_error`
  only.
- A `5xx` error is `Internal server error` with code `internal_error`. `Busy` (and so
  `RateLimitUnavailable`) is the exception: code `busy`, with its message, no traceback.
- An error that says when to retry (`Busy`, `RateLimited`) also has `extensions.retryAfter`, in whole
  seconds, and the response carries a `Retry-After` header: the largest wait of any field that failed
  that way.
- A problem with the request itself (a syntax error, an unknown field, a missing argument, a value of
  the wrong type, a query that is too deep) has `extensions.code` set to `bad_request` and no `path`.
  The message describes the query.
- Every root field is nullable, so a failed field is `null` and its siblings keep their data.
- When the request is wrong before any field ran, `data` is `null`.

Examples:

=== "Policy denied"

    ```json
    {"data":{"secret":null},"errors":[{"message":"You are not allowed to do this","locations":[{"line":1,"column":12}],"path":["secret"],"extensions":{"code":"forbidden"}}]}
    ```

=== "Unknown field"

    ```json
    {"data":null,"errors":[{"message":"Cannot query field 'nope' on type 'Query'.","locations":[{"line":1,"column":3}],"extensions":{"code":"bad_request"}}]}
    ```

=== "Server error"

    ```json
    {"data":{"boom":null},"errors":[{"message":"Internal server error","locations":[{"line":1,"column":12}],"path":["boom"],"extensions":{"code":"internal_error"}}]}
    ```

A batched request (a JSON array) is answered `400` with the REST error body and code `bad_request`
(`Batching is not enabled`). A `GET` is `405` unless GraphiQL is on (`DEBUG`, or `GRAPHQL_IDE`), and then it serves the GraphiQL page.

## The classes

::: bast.errors.BastError

::: bast.errors.Unauthenticated

::: bast.errors.PolicyDenied

::: bast.errors.NotFound

::: bast.errors.InvalidInput

::: bast.errors.DatabaseRefusal

::: bast.errors.RateLimited

::: bast.errors.Busy

::: bast.errors.RateLimitUnavailable

::: bast.errors.AiLimitReached

::: bast.errors.AiUnavailable

::: bast.errors.AiRefused

::: bast.errors.AiInvalidAnswer

::: bast.errors.MissingContextError

::: bast.errors.ConfigurationError

::: bast.errors.RelationNotLoaded

::: bast.errors.NotRetryable

## Related

- [The request lifecycle](../architecture/request-lifecycle.md#9-the-response): where the body is built.
- [Doors](../architecture/doors.md#status-codes-and-errors).
- [Troubleshooting](../project/troubleshooting.md).
