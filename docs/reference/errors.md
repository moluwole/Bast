# Errors

Every error Bast raises on purpose is a subclass of `BastError`, with a stable `code` and an HTTP
`status`. Import them from `bast.errors`. `Busy`, `RateLimitUnavailable`, `TooLarge`,
`UnsupportedMediaType`, `OrganizationRequired` and `NotRetryable` are only available there. `OrganizationNotFound` is in `bast.hooks`. The others are also exported from `bast`.

Raise one from `handle` to answer a client with that status and code. Anything that is not a `BastError`
is a `500` with a generic message.

A problem a person can fix in a form (a SKU already taken) can instead be returned in the action's result,
as a user error with an UPPER_CASE code. See [Two kinds of error](#two-kinds-of-error-raise-or-return).

## Summary

| Class | Status | Code | When it is raised | Retried by jobs? |
|---|---:|---|---|---|
| `Unauthenticated` | 401 | `unauthenticated` | Missing or bad credentials, a credential signed out of, or an inactive account | Yes, if raised by `handle`. A stored actor that fails the look-up when the job starts parks the job as `denied` |
| `CredentialExpired` | 401 | `session_expired` | An access token or personal MCP token that was valid and has expired, or an expired session of your own [credential step](../features/auth.md#your-own-credentials). An `Unauthenticated`, so a job treats it the same way | Same as `Unauthenticated` |
| `PolicyDenied` | 403 | `forbidden` | A policy said no, or a user named an organization they are not in. Also the flush checks of [tenant isolation](../architecture/tenant-isolation.md) | No: parked as `denied` |
| `OrganizationRequired` | 403 | `organization_required` | A signed-in call through a door needs an organization and names none. See [Organizations](../features/organizations.md#a-call-that-names-no-organization). A `PolicyDenied`, so code that catches that catches this | No: a job has no door, so it never meets it |
| `NotFound` | 404 | `not_found` | The record does not exist, or the caller cannot see it. Also a URL id that is malformed | No: parked as `failed` |
| `OrganizationNotFound` | 404 | `organization_not_found` | The organization a caller named is not theirs: it does not exist, they are not a member, or it is not their API key's. See [Organizations](../features/organizations.md#one-answer-for-not-yours). A `NotFound`, so a job treats it the same way | No: parked as `failed` |
| `InvalidInput` | 422 | `validation_error` | Input refused: validation, a body that is not a JSON object, an organization header on an app without `organizations`, a database constraint or a bad value | No: parked as `failed` |
| `TooLarge` | 413 | `too_large` | Bast raises it only in and below the doors: a request body over `REQUEST_MAX_BYTES`, or a multipart body over `REQUEST_UPLOAD_MAX_BYTES` (a REST route whose action takes an `Upload`, or GraphQL). Nothing ran, and it is not audited | Yes, if raised by `handle` |
| `UnsupportedMediaType` | 415 | `unsupported_media_type` | Bast raises it only in the REST door: a body of a content type the action does not take (see [uploads](../features/storage.md#sending-a-file-over-rest)). Nothing ran | Yes, if raised by `handle` |
| `RateLimited` | 429 | `rate_limited` | The caller is over a [rate limit](../features/rate-limiting.md). Nothing ran | Yes. Jobs are never rate limited, so a job meets it only when its own code raises it |
| `LoginLocked` | 429 | `login_locked` | Too many password attempts for one email (see [lockout](../features/auth.md#lockout)). A `RateLimited`, with `Retry-After`; nothing was checked, and an address with no account is answered the same | Yes, as `RateLimited` |
| `InvitationMailLimit` | 422 | `invitation_mail_limit` | An invitation mail over `INVITATION_MAILS_PER_ADDRESS_PER_DAY` or `INVITATION_MAILS_PER_ORGANIZATION_PER_DAY` (see [mail caps](../features/organizations.md#mail-caps)). A `DeliveryRefused`: nothing was saved | No: parked as `failed` |
| `Busy` | 503 | `busy` | A database lock wait or statement timed out | Yes |
| `RateLimitUnavailable` | 503 | `busy` | The rate-limit store could not be reached and a limit on the action fails closed. A `Busy`, answered the same way | Yes |
| `AiLimitReached` | 429 | `ai_limit_reached` | The organization has reached its monthly [AI usage limit](../features/ai.md#the-limit). Nothing was sent to a model. No `Retry-After` | Yes |
| `AiUnavailable` | 503 | `ai_unavailable` | The AI model could not answer within its retries and deadline, or, with a limit set, the usage store could not be reached. A `Busy` answered the same way, with `Retry-After` when the provider said how long | Yes |
| `AiRefused` | 422 | `ai_refused` | The AI model declined to answer. The message never carries the provider's reason | Yes |
| `AiInvalidAnswer` | 500 | `internal_error` | A typed answer from `ai.extract` that did not validate, even after its one retry. Every door answers it as its internal error and never shows the model's text | Yes |
| `MissingContextError` | 500 | `internal_error` | Database code ran outside a Bast context | Yes |
| `ConfigurationError` | 500 | `internal_error` | The app is set up wrongly: a feature is off, a setting is missing, a read-only action wrote | No: parked as `failed` |
| `RelationNotLoaded` | 500 | `internal_error` | A relation attribute was read before it was loaded, with `await obj.related(name)` or `with_related(name)` on the query | Yes |
| `TransactionRolledBack` | 500 | `internal_error` | The code went on after a statement in the same context had failed (see [a database refusal](#a-database-refusal)). Nothing was stored | Yes |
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

## Two kinds of error: raise or return

Bast has two kinds of error. A **request-level error** is raised: the call fails, and the client gets an
error instead of a result. A **user error** is returned: the call succeeds, and its result says what a person
should fix, field by field. A form shows a user error next to the input it is about.

| | Request-level error | User error |
|---|---|---|
| How | `raise` a `BastError` subclass | Return `user_errors([Problem(...)])` in a field of a [typed result](../how-to/rest-and-graphql.md#typed-results-payloads-value-objects-and-read-models) |
| Code | Bast's are lowercase (`rate_limited`); [your own](#your-own-codes) are any stable string | UPPER_CASE, declared by a `bast.ErrorCodes` class (`SKU_TAKEN`) |
| The action | Fails. Its transaction rolls back: nothing it wrote is kept | Succeeds. Its transaction **commits**: everything it wrote is kept |
| REST | An error status and the [error body](#the-rest-error-body) | The action's usual success status and its result, with the problems inside it |
| GraphQL | The field is `null`, and the code is in `errors[].extensions.code` | Inside `data`, as `UserError` objects the client selects |
| `ERROR_CODES` | [Renames](#renaming-basts-codes-error_codes) Bast's codes | Never renames a user error's code |
| [Audit](../features/audit.md) | Audited as `failed`, or `denied` for a policy refusal, with the error's class name | Audited as `succeeded`. The problems are not recorded |

Raise when the call cannot go on, or when the client did something no form fixes: a missing token, a
policy that says no, a record that does not exist, a body that is not JSON. Return when a person can fix
it in the form: a SKU already taken, a password too short, a file too large. Raise a refusal you need in
the audit trail, such as a failed sign-in, a wrong one-time code or a permission refusal: a returned problem
leaves no trace there.

!!! warning "A returned problem does not roll anything back"
    An action that returns user errors has succeeded, so its transaction commits. Anything it wrote before
    it decided to return the problem is kept, and the events it emitted are delivered. Check first and
    return the problem before you write. If a write must not be kept, raise instead.

### Declare your codes: a subclass of `bast.ErrorCodes`

`bast.ErrorCodes` holds the codes Bast itself uses. Subclass it to add your own. The subclass has every
shared code and its own:

```python
import bast


class ErrorCode(bast.ErrorCodes):
    SKU_TAKEN = "SKU_TAKEN"
    OUT_OF_STOCK = "OUT_OF_STOCK"


assert ErrorCode.SKU_TAKEN == "SKU_TAKEN"
assert ErrorCode.RATE_LIMITED == "RATE_LIMITED"  # one of Bast's shared codes
assert "SKU_TAKEN" in ErrorCode
assert "SKU_TAKEN" not in bast.ErrorCodes
assert len(ErrorCode) == len(bast.ErrorCodes) + 2
assert list(ErrorCode)[-2:] == ["SKU_TAKEN", "OUT_OF_STOCK"]
```

- **A code is a plain string.** `ErrorCode.SKU_TAKEN` is the `str` `"SKU_TAKEN"`, so it compares equal to the
  string a client sends back.
- **Iterating lists every code.** The inherited codes come first, base class before subclass, then the
  class's own in the order they are written. `in` and `len` work too.
- **Several bases are allowed.** A class may extend more than one `ErrorCodes` class. A code they share is
  one code.
- **The class is fixed.** Setting or deleting an attribute raises `AttributeError`. Calling the class, as if
  to make an object of it, raises `TypeError`: use `ErrorCode.SKU_TAKEN`.
- **A code is a contract.** Clients switch on it. Never rename one.

The class body is checked when the class is defined, so a mistake stops the app at import with a
`ConfigurationError`. Every name that does not start with `_` is a code, and each must be:

- UPPER_CASE with underscores, such as `SKU_TAKEN`. A lowercase name is refused with a message that says
  lowercase codes are Bast's request-level codes, which are raised, not returned.
- The string of its own name: `SKU_TAKEN = "SKU_TAKEN"`. Another value, or a value that is not a `str`, is
  refused.
- Given a value. An annotation alone (`SKU_TAKEN: str`) is refused.
- Not a function, method or property. Name a helper with a leading `_`.
- Not an inherited code with another value. Listing an inherited code again with the same value is allowed.

A base that is not an `ErrorCodes` class is refused too. Names that start with `_` are left alone and are
not codes.

```python
from bast.errors import ConfigurationError

try:

    class Broken(bast.ErrorCodes):
        sku_taken = "sku_taken"

except ConfigurationError as error:
    print(error)
```

```text
Broken.sku_taken: an error code is UPPER_CASE, such as SKU_TAKEN. Lowercase codes are Bast's request-level codes (BastError.code, renamed with ERROR_CODES), which are raised, not returned
```

`bast.ErrorCodes` holds only the codes Bast itself uses, in this order:

| Code | Returned by |
|---|---|
| `INVALID_INPUT` | `clean_text`, `clean_amount` and `Currencies.clean` |
| `INVALID_EMAIL` | `clean_email` |
| `INVALID_PHONE_NUMBER` | `clean_phone_number` |
| `RATE_LIMITED` | Nothing in Bast: it is for your action when it answers a [pass-mode rate limit](../features/rate-limiting.md) itself, from `ctx.rate_limited` |

Every other code is your app's. Declare each one in your subclass, such as `EMAIL_TAKEN = "EMAIL_TAKEN"` or
`INVITE_EXPIRED = "INVITE_EXPIRED"`.

`RATE_LIMITED` here is a user error's code, for a form to show ("try again in 30 seconds"). It is not
Bast's request-level `rate_limited`, and `ERROR_CODES` never touches it. Mapping a Bast code to the same
UPPER_CASE text, such as `ERROR_CODES='{"rate_limited":"RATE_LIMITED"}'`, is allowed: the two appear in
different places of a response, a raised code in the error and a returned one inside the result.

Bast raises a locked sign-in as `login_locked` (a `LoginLocked`, 429 with `Retry-After`), not as a returned
code. A client that expects the UPPER_CASE name gets it with `ERROR_CODES='{"login_locked":"LOGIN_LOCKED"}'`.

A code of your own for a choice in a form that the caller may not make, such as giving someone a role they
cannot grant, is not a way to refuse the call: a policy that says no raises `PolicyDenied`, and a record outside
the caller's organization raises `NotFound`.

!!! warning "Some codes tell a caller whether an account exists"
    A code that says an address is registered or invited, such as an `EMAIL_TAKEN` of your own, tells the
    caller the account exists. So do Bast's own `Register` and email change, which answer a registered
    address with `invalid_input` ("Already registered"), and a lockout, if only real accounts are ever locked.
    Put a [rate limit](../features/rate-limiting.md) on any action that answers so. Answer an unknown account
    and a wrong password with the same code and the same message. Lock on the submitted email or the caller's
    IP, whether or not the account exists. Or raise `Unauthenticated` for a failed sign-in, as Bast's own
    `Login` does.

### A problem: `Problem`

`bast.Problem(code, message, field=None, retry_after_seconds=None)` is one problem, a frozen value:

| Field | What it holds |
|---|---|
| `code` | A code some `ErrorCodes` class declares. Always a constant from your class, such as `ErrorCode.SKU_TAKEN`, never built from request data: a refused code is written to the server log |
| `message` | Text for a person. It can change; clients branch on `code` |
| `field` | The input it is about, as GraphQL names it (`notebookId`), or `None` for the whole call. Bast sends it unchanged on every door |
| `retry_after_seconds` | When trying again may work, in whole seconds from 0 to 2147483647 (GraphQL's largest `Int`), or `None` |

`user_errors(problems)` turns any iterable of `Problem` into the list of `UserError` a result carries, in
order. An empty iterable is an empty list, which is what a result holds when nothing went wrong.

```python
from bast import Problem, user_errors

errors = user_errors([Problem(ErrorCode.SKU_TAKEN, "That SKU is already used", field="sku")])
assert errors[0].model_dump() == {
    "code": "SKU_TAKEN",
    "field": "sku",
    "message": "That SKU is already used",
    "retry_after_seconds": None,
}
assert user_errors([]) == []
```

A typo never reaches a client. "Declared" means declared by any `ErrorCodes` class the app has defined.
`Problem` refuses a code no class declares, a `message` that is not a `str`, a `field` that is neither a
`str` nor `None`, and a `retry_after_seconds` that is not `None` or an `int` in range (`True` is refused),
with a `ConfigurationError`. `user_errors` refuses anything in its iterable that is not a `Problem` the same
way. `UserError` checks its code on every way Bast offers to build one: the constructor, `from_problem`,
`user_errors`, `model_construct`, `model_copy` and Pydantic's deprecated `copy`. Built by hand with an
undeclared code, it fails Pydantic's validation; `model_construct`, `model_copy(update=...)` and
`copy(update=...)`, which skip validation, refuse it with a
`ConfigurationError`. Each is an app bug: the call fails as `internal_error` on every door, and the code is
never shown.

```python
try:
    Problem("SKU_TAKNE", "That SKU is already used")
except ConfigurationError as error:
    print(error)
```

```text
Problem code 'SKU_TAKNE' is not declared by any ErrorCodes class: add it to your subclass of bast.ErrorCodes
```

### A user error on every door: `UserError`

`bast.UserError` is a typed result object. Put `list[UserError]` in your payload:

```python
from pydantic import BaseModel

from bast import UserError


class CreateProductPayload(BaseModel):
    product_id: int | None
    errors: list[UserError]
```

GraphQL has the `UserError` type, with `code` as a `String`, not an enum:

```graphql
type UserError {
  code: String!
  field: String
  message: String!
  retryAfterSeconds: Int
}

type CreateProductPayload {
  productId: Int
  errors: [UserError!]!
}
```

A client selects the fields it wants:

```graphql
mutation {
  createProduct(sku: "A-1") {
    productId
    errors { code field message retryAfterSeconds }
  }
}
```

```json
{"data":{"createProduct":{"productId":null,"errors":[{"code":"SKU_TAKEN","field":"sku","message":"That SKU is already used","retryAfterSeconds":null}]}}}
```

REST, MCP and the realtime WebSocket send the same four fields with the same values, with snake_case keys
as every typed result field on those doors. MCP sends them in the tool's `structuredContent` and in its
text item:

```json
{"product_id":null,"errors":[{"code":"SKU_TAKEN","field":"sku","message":"That SKU is already used","retry_after_seconds":null}]}
```

Bast's `UserError` is pinned to the GraphQL name `UserError`. An app that also returns a type of its own
named `UserError` stops at start-up with `GraphQL type name clash: UserError`. Use Bast's, or rename yours
with `bast.graphql_name`.

## Your own codes

A code of your own is a subclass with its own `code`. Raise it from `handle`, from a policy or from a
[credential step](../features/auth.md#your-own-credentials), and every door sends it as it is. Subclass the
error that already has the right status: `Unauthenticated` for 401, `PolicyDenied` for 403, `NotFound` for
404, `InvalidInput` for 422, or `BastError` and set `status` yourself.

```python
from bast.errors import PolicyDenied


class EmailNotVerified(PolicyDenied):
    code = "EMAIL_NOT_VERIFIED"
    default_message = "Verify your email address first"
```

- The code, the status and the message reach REST, GraphQL, MCP and the realtime doors unchanged. A code
  of your own is never renamed by [`ERROR_CODES`](#renaming-basts-codes-error_codes).
- A policy refuses this way by raising the subclass. It is audited as `denied`, with the class name as the
  error. A job is parked as `denied` (not retried), and a GraphQL subscription push is not delivered. See
  [Refusing with your own code](../policies.md#refusing-with-your-own-code).
- Pick a code that is not one of Bast's. The `code` is for programs, so keep it stable.

## Renaming Bast's codes: `ERROR_CODES`

A client written for another API may expect other names for the same refusals. The `ERROR_CODES` setting
maps Bast's own code to the one clients see. It is a JSON object in the environment:

```sh
ERROR_CODES='{"unauthenticated":"UNAUTHENTICATED","session_expired":"SESSION_EXPIRED","forbidden":"FORBIDDEN","organization_not_found":"ORGANIZATION_NOT_FOUND","not_found":"NOT_FOUND","validation_error":"BAD_USER_INPUT"}'
```

With that, a validation error is `BAD_USER_INPUT` and an expired access token is `SESSION_EXPIRED`, on every
door:

```json
{"error":{"code":"BAD_USER_INPUT","message":"Invalid input","details":{"name":[{"code":"missing","message":"Field required"}]}}}
```

- **Keys** are Bast's own error codes; the [detail codes](#detail-codes) in `details` are never renamed. These are all of them: `unauthenticated`, `session_expired`, `forbidden`,
  `not_found`, `organization_not_found`, `organization_required`, `validation_error`, `too_large`, `unsupported_media_type`, `busy`,
  `rate_limited`, `login_locked`, `invitation_mail_limit`, `ai_limit_reached`, `ai_unavailable`, `ai_refused`, `ai_invalid_answer`, `internal_error`,
  `bad_request`, `method_not_allowed`, `unavailable`, `too_many_connections`, `conflict` and
  `request_timeout`. Any other key stops the app at start-up, with a message that names the codes it can
  take (`bast.errors.BAST_ERROR_CODES` holds the set). `ai_invalid_answer` is never shown: it is a server
  error, and every door answers a 500 or more as `internal_error`, so map `internal_error` instead. Some
  codes come from one door or place only: `conflict` and `request_timeout` from
  [storage upload links](../features/storage.md), `too_many_connections` from the realtime door,
  `method_not_allowed` from routing (a wrong method on a route, GraphQL over GET, a storage link) and
  `unavailable` from the MCP door.
- **Values** start with a letter, then take letters, digits and `_ . : -`, up to 64 characters in all. Anything
  else stops the app at start-up. Several codes may share one value (`unauthenticated` and `session_expired`
  both shown as `UNAUTHENTICATED`, say).
- **A code of your own is never mapped.** Only Bast's codes are keys: a code you set on an error of your own
  that is not one of Bast's is never renamed. A subclass of Bast's errors that keeps its parent's code is
  renamed as the parent's is (a `PolicyDenied` of your own without a `code` of its own is renamed as
  `forbidden` is).
- **It is applied once, where each door writes the code:** REST and MCP error bodies, GraphQL
  `extensions.code`, the `data.code` of an MCP JSON-RPC error, the error frames of the realtime door and of
  `graphql-ws`, and the refusals that never reach an action: an unknown route (404), a wrong method (405), a
  body over the cap, CORS, CSRF and `Origin` refusals, storage links and GraphQL syntax errors.
- **Nothing else changes.** Statuses, messages, `details`, WebSocket close codes and audit entries keep
  Bast's own values: the audit log records what happened, not what clients are shown. Over REST a status
  never moves with the name.
- **Tests see the shown code.** Results from [`bast.testing`](../testing/index.md) carry the code a client
  would see, and `assert_error` takes it. Under a mapping that shows several of Bast's codes as one,
  `bast.testing.result.statuses_for(code)` answers every status that code may come with.

!!! note "The docs elsewhere name Bast's codes"
    The rest of these docs write Bast's own codes (`not_found`, `forbidden`). With `ERROR_CODES` set, read
    each as the code you mapped it to.

## The REST error body

Every error response has the same JSON shape:

```json
{
  "error": {
    "code": "validation_error",
    "message": "Invalid input",
    "details": {"stars": [{"code": "less_than_equal", "message": "Input should be less than or equal to 5"}]}
  }
}
```

- `code` is stable and meant for programs. Branch on it, not on `message`.
- `message` is for people. It can change between releases. For `5xx`, it is always
  `Internal server error`.
- `details` is `null` except for `validation_error` and `rate_limited`. For `rate_limited` it is
  `{"retry_after": n}`, the same whole seconds as the `Retry-After` header. For a validation error, see
  [Validation error details](#validation-error-details).

### Validation error details

A `validation_error` has one shape of `details` on every door (REST, GraphQL's `extensions.details`, an MCP
tool's error, the WebSocket and `bast.testing`), whatever refused the input: Bast's input check, one of Bast's
own rules (an email already registered, the password policy) or your action's `InvalidInput`. It is an object
from field path to a list of entries, each a stable `code` and a readable `message`:

```json
{
  "name": [{"code": "string_too_short", "message": "String should have at least 1 character"}],
  "items.1.label": [{"code": "missing", "message": "Field required"}]
}
```

- **The path** is the field as the client sent it: snake_case input names (or a field's alias), and list
  indexes and dict keys joined with `.` (`items.1.label`). A field that may hold more than one type is named
  once, with each type's entry. A dict key or input name with a `.` in it reads like a deeper path.
  A key the caller chose (a key of a `dict` field, or a key the input does not take, `extra_forbidden`) is in the
  path only when it is a GraphQL-style name (letters, digits and `_`, not starting with a digit) of at most 64
  characters; any other could be data, such as an email, so the problem is under the key's parent (or
  `__root__`). A number or UUID used as a key is under its parent too (`by_day`, not `by_day.5`). The input's own
  field names and aliases, nested ones included, are always shown as they are. A repeated query parameter or
  multipart part is named the same way: `A query parameter was sent more than once`, under `__root__`, when its
  name is not a name.
  `__root__` (`bast.errors.ROOT_FIELD`) is a problem with the input as a
  whole rather than one field.
- **The code** is for programs: branch on it, or look up your own translation of the message by it. It is
  snake_case and stable. For a type check it is Pydantic's error type (`missing`, `string_too_short`,
  `extra_forbidden`, `int_parsing`, ...; see Pydantic's list of validation errors). For one of Bast's own
  refusals it is one of the [detail codes](#detail-codes) below. A `ValueError` raised in your validator is
  `value_error` (an `AssertionError`, `assertion_error`); to give it a code of your own, raise Pydantic's
  `PydanticCustomError("out_of_stock", "Not enough stock")` instead, and its type is the code. A model's
  `Decimal` field answers a value that does not fit its [digits and places](../orm/reference-fields.md#decimal)
  with Pydantic's `decimal_max_places`, `decimal_whole_digits` or `decimal_max_digits`, on every door.
- **The message** is for people, in the order found; a field can have several entries (each password policy
  rule that fails, say). It is Pydantic's (without its `Value error, ` prefix) or your own, and can change
  between releases. A message from validating the input never repeats what the caller sent: where Pydantic's
  own message would quote part of the input (the character a UUID stops at, a type tag that matches no option, the length of a list, a date parser's
  note, a time zone or byte unit that is not known, an email validator's reason), Bast sends the rule alone
  (`Input should be a valid UUID`, `List should have at least 2 items after validation`, `Input should be a valid
  IANA time zone`, `value is not a valid email address`). The code stays Pydantic's. A validator's `ValueError` text is yours and passed on as written:
  never put the value in it (`raise ValueError("Not a known coupon")`, not `f"{code} is not a known coupon"`),
  since a password or an email sent in the wrong field would come back to the client, and into its logs.
- **At most 100 problems** (`bast.errors.MAX_DETAILED_ERRORS`) are named; past that, `__root__` adds one entry,
  code `too_many_errors`, message `"…and N more problems"`, for the rest.
- **`details` is `null`** when the request as a whole is refused rather than a field: a JSON body that is not
  valid JSON, not an object, or nested too deeply. (A multipart form field nested too deeply names that field.)
- **GraphQL** refuses a value its schema types cannot hold (a wrong scalar, a missing non-null argument,
  an unknown field) before the action runs, as `bad_request` with no `details`, and never with the value; see
  [the GraphQL error shape](#the-graphql-error-shape).

Raise `InvalidInput(message, details=...)` with, for each field, a message, an entry or a list of them:

```python
from bast.errors import FieldError, InvalidInput


def name_taken() -> InvalidInput:
    return InvalidInput("That name is taken", details={"name": FieldError(code="name_taken", message="Already taken")})


def name_taken_without_a_code() -> InvalidInput:
    return InvalidInput("That name is taken", details={"name": "Already taken"})  # code "invalid"


assert name_taken().details == {"name": [{"code": "name_taken", "message": "Already taken"}]}
assert name_taken_without_a_code().details == {"name": [{"code": "invalid", "message": "Already taken"}]}
```

`raise name_taken()` in an action answers it. A plain dict (`{"code": ..., "message": ...}`) works as well as
`FieldError(...)`.

A bare message gets the code `invalid` (`bast.errors.DEFAULT_CODE`). An entry is a `bast.errors.FieldError`:
exactly the keys `code` and `message`, both non-empty strings. Any other shape (a list, a nested object, a
value that is not a message, an empty message, an entry with another key) is a `TypeError` where the error is built, which the
doors answer as `500 internal_error`. `exc.details` in your own code (a hook, a test, a job) has the same
shape the client sees.

Examples, from a running app:

=== "Validation error (422)"

    ```json
    {"error":{"code":"validation_error","message":"Invalid input","details":{"name":[{"code":"missing","message":"Field required"}]}}}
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

### Detail codes

The codes Bast's own refusals put in `details`, besides Pydantic's error types. They are part of Bast's
contract with clients: a code is not renamed or reused for another meaning, and
[`ERROR_CODES`](#renaming-basts-codes-error_codes) never touches one (it renames error codes only, so a detail
code such as `not_found` stays as it is when the `not_found` error code is renamed). Every refusal from your own
code is yours to name; `DeliveryRefused(reason)` carries your hook's `reason` as its code. Bast does not check the
codes you give (only that each is a non-empty string): keep them stable and snake_case, as Bast's are, since
clients branch on them.

| Code | Meaning |
| --- | --- |
| `invalid` | A refusal given as a bare message, with no code of its own. |
| `too_many_errors` | Under `__root__`: how many problems past the first 100 were not named. |
| `missing` | A required value was not sent, or a record was saved without one (also Pydantic's type), such as the password and name that create an account from an invitation. |
| `decimal_too_long` | A `Decimal` longer, written out, than Bast takes. |
| `decimal_whole_digits` | More whole digits than a model's `Decimal` field holds (also Pydantic's type); Bast writes it when a record is saved, and for a field of only places, such as `NUMERIC(3, 3)`, which holds zero. |
| `string_type` | Not text, saved to a text field (this code and the ones down to `dict_type` are Pydantic's types or named like them; Bast writes them when a record is saved, see [What `save()` checks](../models.md#what-save-checks)). |
| `string_too_long` | Text longer than the field's `max_length` (also Pydantic's type). |
| `string_unicode` | Text that is not valid Unicode: it holds a lone surrogate (also Pydantic's type). |
| `nul_character` | Text holding a NUL character, which PostgreSQL cannot store. |
| `literal_error` | Not one of the field's `Literal` values (also Pydantic's type). |
| `int_type` | Not a whole number (also Pydantic's type). |
| `float_type` | Not a number (also Pydantic's type). |
| `finite_number` | NaN or an infinity (also Pydantic's type). |
| `decimal_type` | Neither a `Decimal` nor a whole number (also Pydantic's type). |
| `decimal_max_places` | More decimal places than the field holds (also Pydantic's type). |
| `bool_type` | Not a boolean (also Pydantic's type). |
| `datetime_type` | Not a `datetime` (also Pydantic's type). |
| `date_type` | Not a `date`, or a `datetime` (also Pydantic's type). |
| `uuid_type` | Not a `UUID` (also Pydantic's type). |
| `dict_type` | Not a `dict` (also Pydantic's type). |
| `bigint_type` | Not a `BigInt`: a boolean, a float, or a string that is not base-10 digits. |
| `bigint_range` | A `BigInt`, or a whole number saved to an `int` or `float` field, outside 64 bits, as a signed integer. |
| `int32_range` | An `Int32` outside 32 bits, as a signed integer. |
| `sent_more_than_once` | A query parameter or multipart part was sent more than once. |
| `given_by_url` | The record's id is in the URL, so the body must not send it. |
| `duplicate_header` | A header that is read once was sent more than once. |
| `organizations_disabled` | The organization header was sent to an app without organizations. |
| `not_an_organization_id` | The organization header or argument is not an organization id. |
| `organization_mismatch` | The organization argument is not the organization the header names. |
| `uuid_parsing` | A public id that should be a UUID is not one (also Pydantic's type). |
| `public_id` | Not a valid public id of the model, or a primary key where a public id is shown. |
| `not_found` | No record of the model with this id. |
| `not_an_email` | Not an email address. |
| `not_printable` | A name holding a control character or a line break. |
| `not_a_role_name` | Not a role name: a letter, then letters, digits, `_` or `-`, at most 64. |
| `already_registered` | An account with this email address exists. |
| `invalid_or_expired` | The token (a reset, verification or invitation token) is not valid or has expired. |
| `wrong_password` | The password given is not the account's. |
| `unchanged` | The new email address is the account's current one. |
| `password_invalid_character` | The new password holds a control character (NUL, a tab, a newline, DEL, a C1 control) or a lone surrogate. Checked before, and whatever, the password policy. |
| `password_too_short` | The password is shorter than the policy's minimum. |
| `password_too_long` | The password is longer than the policy's maximum. |
| `password_too_similar` | The password is too similar to the account's email or name. |
| `password_too_common` | The password is on the list of common passwords. |
| `password_entirely_numeric` | The password is only digits. |
| `name_taken` | You already have an MCP token with this name. |
| `already_member` | The address or user is already a member of the organization. |
| `invitation_open` | An invitation to this address is already open. |
| `proof_required` | The invitation is for an existing account: sign in as it, or send its password. |
| `account_disabled` | The invited account is disabled. |
| `already_accepted` | The invitation has been accepted. |
| `cancelled` | The invitation has been cancelled. |
| `not_open` | The invitation has been accepted or cancelled. |
| `limit` | An invitation's mail was refused by the invitation mail cap (`invitation_mail_limit`). |
| `held` | The invitation, or one with this role, is held until the app releases it. |
| `last_owner` | The organization's last owner cannot be removed. |
| `cannot_remove_self` | You cannot remove yourself. |
| `owner_not_suspendable` | An owner cannot be suspended. |
| `owner_taken` | The organization already has an owner (`ORGANIZATION_OWNERS=one`). |
| `cannot_suspend_self` | You cannot suspend yourself. |
| `not_orderable` | The field cannot be ordered by. |
| `unknown_field` | The model has no field of this name. |
| `unknown_relation` | The model has no relation of this name. |
| `invalid_value` | The value cannot be used for this filter or field. The only code a hidden field gets when a record is saved. |
| `cannot_be_updated` | The field cannot be set by a bulk update. |
| `relation_mismatch` | The id disagrees with the related record given. |
| `mixed_models` | The records are not all of one model. |
| `must_be_non_negative` | Must be zero or more. |
| `must_be_positive` | Must be one or more. |
| `above_maximum` | Larger than the most allowed. |
| `too_many_decimal_places` | More decimal places than allowed. |
| `not_an_aggregate_output` | Not an output of this aggregate. |
| `not_a_date_field` | Not a date or datetime field. |
| `invalid_cursor` | Not a cursor for this list or search. |
| `cursor` | Not a valid cursor for this connection. |
| `cursor_mismatch` | The cursor belongs to a different search. |
| `cursor_too_deep` | The cursor goes past the hits a search shows. |
| `prices_missing` | Every AI model needs a price before a cost limit can be set. |
| `cache_prices_missing` | Every AI model whose driver reports cache tokens needs cache prices first. |
| `concurrent_change` | Changed at the same time by another call: try again. |
| `empty_query` | The search text is empty. |
| `query_too_long` | The search text is longer than allowed. |
| `no_words` | The search text has no letter or digit. |
| `too_many_terms` | The search text has more words and phrases than allowed. |
| `unknown_filter` | Not a search filter of the model. |
| `unknown_facet` | Not a facet of the model. |
| `no_models` | A search across models names none. |
| `not_supported` | Not available yet. |
| `invalid_choice` | Not one of the values this input takes. |
| `upload` | An upload input is not an upload reference. |
| `upload_reference` | Not a valid upload reference. |
| `invalid_reference` | The upload reference is not valid. |
| `not_arrived` | The upload has not arrived. |
| `not_available` | The stored upload is not available to this job. |
| `not_accepted` | The upload's content type is not accepted. |
| `too_large` | The upload or form field is larger than allowed. |
| `not_an_upload_field` | A file was sent for a field that is not an upload. |
| `invalid_content_type` | The file part's content type is not valid. |
| `filename_required` | The file part sends only `filename*`, not `filename`. |
| `filename_too_long` | The file name is longer than allowed. |
| `nested_too_deeply` | The form field's JSON is nested more deeply than allowed. |
| `too_many_values` | The form field's JSON holds more values than allowed. |
| `not_a_json_object` | The form's base part is not a JSON object. |

## A database refusal

Bast checks a record's values itself [before it saves them](../models.md#what-save-checks), so most wrong values never
reach the database, and the error names the field.

What the database still refuses is `InvalidInput` as well, on every database: a unique, foreign-key, not-null or check
violation, or a value it cannot store. `save()`, `delete()`, `update()`, a query and an action all answer it this way.
So does the end of a `bast.context()`, for a change you made without calling `save()`. A lock wait that timed out is
`Busy`: an action answers it so, while a `bast.context()` of your own raises the driver's error, as it does for a lost
connection. The message never quotes the database: it says only that the record conflicts with existing
data or that the value was invalid. The database's error is not chained either, because SQLAlchemy's
error holds every bound value of the statement. Both `__cause__` and `__context__` are `None`.

What an operator needs is on the error as `database`, a `DatabaseRefusal` that names no values:

| Field | What it holds |
|---|---|
| `error` | SQLAlchemy's class. It differs by driver for the same mistake, so branch on `code` instead: `IntegrityError`, `DataError`, `OperationalError`, `ProgrammingError`, `DBAPIError` or `StatementError` |
| `code` | The driver's code: the SQLSTATE on PostgreSQL (such as `23505`) and SQL Server (such as `23000`), the result code's name on SQLite (such as `SQLITE_CONSTRAINT_UNIQUE`), or the error number on MySQL (such as `1062`) |
| `constraint` | The constraint's name (PostgreSQL), or the `table.column` list (SQLite). `None` on MySQL and SQL Server, whose messages quote the row's values beside the name |

`database` is `None` on any error that did not come from the database.

### After a refusal, the context is finished

Any statement the database refuses rolls back everything the context did, on every database: a `save()`, a `delete()`, an
`update()`, a query, a lock that was not free (`for_update(nowait=True)`), or SQL of your own on `ctx.session`. A value
Bast's own check refuses does not: it never reached the database, and the context stays usable.

What was committed before stays: the [chunks](../features/jobs.md) a job finished, or work before your own
`ctx.session.commit()`.

Let the error leave the context, or open a new one. If your code catches it and goes on, the next use of the
context raises `TransactionRolledBack`. So does the end of the context, even if nothing used it in between, so a refusal
that was caught never looks like a success:

- An **action** answers `500`, is audited as `failed`, and sends no events.
- A **job** fails with `TransactionRolledBack` and is retried until its `retries` run out.

The error's `database` says what the first refusal was. It is `None` when nothing was refused: a statement that was
[cancelled](../features/database.md#cancelled-statements), or a record that was gone when it was saved. The error never
quotes a value, and chains nothing.

Your own `await ctx.session.rollback()` makes the context usable again. The work before it is gone, but events emitted
before it are still sent, so prefer a savepoint.

To try something and go on when it is refused, run it in a savepoint. Only what is inside the block is undone:

```python
try:
    async with ctx.session.begin_nested():
        await Tag(name="new").save()
except InvalidInput:
    pass  # the tag exists already, and the context goes on
```

Put the `try` around the block, not inside it. If your code catches the refusal inside, the block raises
`TransactionRolledBack` as it ends, because its work is gone, and so is what the block added, changed or
deleted in the context after the refusal. Read a record changed or deleted in such a block again before you use it. Emit
events after the block: one emitted inside it is still sent when the block is undone. On SQLite, keep the
context short after a savepoint: even one that only reads holds a lock until the context ends, and others wait to write.

A deadlock is the exception: MySQL, MariaDB and SQL Server
undo the whole transaction then, savepoints included, so the context is finished. SQL Server does the same for some
errors in the SQL itself, such as text it cannot convert to a number.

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
        "details": {"stars": [{"code": "less_than_equal", "message": "Input should be less than or equal to 5"}]}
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
- **A value of the wrong type never comes back.** A variable, a variable's default or a literal the schema
  refuses is answered `<where>[ at <path>]: <rule>`: the variable or argument it came in, the field path inside
  it (spelled as REST spells `details` paths, `items.0.qty`) and the rule it broke, such as
  `Variable '$flag': a Boolean is true or false`, `Variable '$invite' at items.0.qty: an Int is a whole number
  from -2147483648 to 2147483647`, `Argument 'invite': InviteInput needs the field 'email'` or
  `Variable '$invite' at role: not one of Role's values`. The rules: `a Boolean is true or false`, `a String is a
  string`, `a Float is a number`, `an ID is a string or an integer`, `an <Type> is an object`, `<Type> needs the
  field '<field>'`, `<Type> has no field '<key>'`, `must not be null`, `a value is required`, graphql-core's OneOf
  rule (`Within OneOf Input Object type '<Type>', exactly one field must be specified, ...`), and Bast's own
  scalars' and enums' rules; anything else is `not a valid <Type>` or `not a valid value`.
- **A key the input does not take** is named only when it is a GraphQL-style name (letters, digits and `_`, not
  starting with a digit) of at most 64 characters: `InviteInput has no field 'nickname'`. Any other key could be
  data (an email used as a key), so it is `InviteInput has no such field`.
- **A syntax error** stops before any string, number or character of the document it would quote:
  `Syntax Error: Expected Name, found String.`; a quoted punctuator is the document's syntax and stays
  (`Syntax Error: Expected ':', found Name.`); `locations` still says where.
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

::: bast.errors.CredentialExpired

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

::: bast.errors.TransactionRolledBack

::: bast.errors.NotRetryable

::: bast.problems.ErrorCodes

::: bast.problems.Problem

::: bast.problems.UserError

::: bast.problems.user_errors

## Related

- [The request lifecycle](../architecture/request-lifecycle.md#9-the-response): where the body is built.
- [Doors](../architecture/doors.md#status-codes-and-errors).
- [Troubleshooting](../project/troubleshooting.md).
