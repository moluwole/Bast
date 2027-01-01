# The kernel

Import these from `bast`. They are always available; models and queries need the `database` feature at run time, and `AuditEntry`, `ChangeEntry`, `ChangeLogged` and `record_event` the `audit` feature.

::: bast.actions.Action

::: bast._action_chain.ActionCall

::: bast._action_chain.ActionMiddleware

::: bast.actions.ActionSpec

::: bast._after_actions.AfterAction

::: bast._context.Actor

::: bast.models.changes.AppendOnly

::: bast.models.append_only.append_only_lifted

::: bast.audit.AuditEntry

::: bast.hooks.audit_record

::: bast.hooks.AuditRecord

::: bast.app.Bast

::: bast.errors.BastError

::: bast._action_chain.CallNext

::: bast.change_log.ChangeEntry

::: bast.models.changes.ChangeLogged

::: bast._redaction.DEFAULT_AUDIT_REDACTION

::: bast.errors.ConfigurationError

::: bast._context.Context

::: bast.problems.ErrorCodes

::: bast._after_actions.Finished

::: bast.models.base.HasMany

::: bast.errors.InvalidInput

::: bast.middleware.Middleware

::: bast.errors.MissingContextError

::: bast.models.base.Model

::: bast.errors.NotFound

::: bast.models.query.OffsetPage

::: bast.models.query.Page

::: bast.errors.PolicyDenied

::: bast.problems.Problem

::: bast.models.query.Q

::: bast.models.query.Query

::: bast.errors.RelationNotLoaded

::: bast.settings.Settings

::: bast.errors.TransactionRolledBack

::: bast.errors.Unauthenticated

::: bast.problems.UserError

::: bast._context.context

::: bast.models.fields.field

::: bast.events.on

::: bast.policies.policy

::: bast.change_log.record_event

::: bast.pipeline.run_action

::: bast.policies.scope

::: bast._context.system

::: bast.problems.user_errors

`ErrorCodes`, `Problem`, `UserError` and `user_errors` are for problems an action returns in its result; [Errors](errors.md#two-kinds-of-error-raise-or-return) explains them beside the errors it raises.

`Job`, `Schedule` and the schedule helpers (`daily`, `weekly`, `hourly`, `monthly`, `every_minutes`) are on the [Jobs](jobs.md) page.

## Error reporting

`bast.report_error` is always there; import the rest from `bast.error_reports`. Described, with examples, in
[Error reporting](../deployment/error-reporting.md).

::: bast.error_reports.handler.report_error

::: bast.error_reports.event.ErrorEvent

::: bast.error_reports.event.ErrorException

::: bast.error_reports.event.ErrorFrame

::: bast.error_reports.reporter.ErrorReporter

::: bast.error_reports.reporter.register_error_reporter

::: bast.error_reports.reporters.memory.MemoryReporter

::: bast.error_reports.handler.flush

## API types (`bast.types`)

`bast.types` names how a number or an identifier is shown on the API. Its column never changes. [Numbers](../orm/reference-fields.md#bigint)
on the models page shows them in use, and [Numbers on each door](../architecture/doors.md#numbers-on-each-door)
what each door sends and takes.

- **`BigInt`** (also `bast.BigInt`): `Annotated[int, ...]`, a Python `int` from -2^63 to 2^63 - 1. It takes
  an `int` or a string of base-10 digits with an optional leading `-` (`parse_bigint`), and in JSON mode it is
  written as that string. Leading zeros are allowed and not counted; past them, a string of more than 20 digits
  is refused ("A BigInt fits 64 bits, as a signed integer") on its length, before it is read. Its JSON Schema
  is `{"type": "string", "format": "int64", "pattern": "^-?[0-9]+$"}`, and on GraphQL it is the `BigInt`
  scalar.
- **`Id`** (also `bast.Id`): `Annotated[str, ...]`, a Python `str` that GraphQL shows as `ID`. Every other door
  treats it as a `str`, in what it takes, refuses, sends and describes, and it adds no check. See
  [Identifiers](../orm/reference-fields.md#id).
- **`Int32`**: a marker, `Annotated[int, Int32]`. The value stays a GraphQL `Int` and a JSON number; the
  marker records that the field fits 32 bits, so the start-up warning about plain `int` fields leaves it out,
  and Pydantic refuses a value outside 32 bits on the way in (`INT32_RULE`, repeating no value): sent through
  REST, MCP, the WebSocket or a job, or passed to an action. GraphQL refuses it first, at its `Int` type
  (`bad_request`). A value the app sets on a model and saves itself is not checked.
- **`AsString`**: a marker, `Annotated[Decimal, AsString]`. The value is a GraphQL `String`, not the
  `Decimal` scalar, in a model's field, its create and update arguments and its list filter; REST, MCP and the
  WebSocket send it as any `Decimal`. It is the one explicit conversion of a number to a
  string. On any type but `Decimal` it is a `ConfigurationError`, on a model field and on an action's parameter
  or result alike.

The names `Int32` and `AsString` are provisional and may change before 2.0.0. An annotation carries at most one
of the four: `api_marker` raises `ConfigurationError` for two.

::: bast.types.parse_bigint

::: bast.types.api_marker

::: bast.types.ApiMarker
