# The kernel

Import these from `bast`. They are always available; models and queries need the `database` feature at run time, and `AuditEntry`, `ChangeEntry`, `ChangeLogged` and `record_event` the `audit` feature.

::: bast.actions.Action

::: bast._action_chain.ActionCall

::: bast._action_chain.ActionMiddleware

::: bast.actions.ActionSpec

::: bast._context.Actor

::: bast.audit.AuditEntry

::: bast.app.Bast

::: bast.errors.BastError

::: bast._action_chain.CallNext

::: bast.change_log.ChangeEntry

::: bast.models.changes.ChangeLogged

::: bast.errors.ConfigurationError

::: bast._context.Context

::: bast.problems.ErrorCodes

::: bast.models.base.HasMany

::: bast.errors.InvalidInput

::: bast.middleware.Middleware

::: bast.errors.MissingContextError

::: bast.models.base.Model

::: bast.errors.NotFound

::: bast.models.query.Page

::: bast.errors.PolicyDenied

::: bast.problems.Problem

::: bast.models.query.Query

::: bast.errors.RelationNotLoaded

::: bast.settings.Settings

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
