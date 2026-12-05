# The kernel

Import these from `bast`. They are always available; models and queries need the `database` feature at run time, and `AuditEntry` the `audit` feature.

::: bast.actions.Action

::: bast._action_chain.ActionCall

::: bast._action_chain.ActionMiddleware

::: bast.actions.ActionSpec

::: bast._context.Actor

::: bast.audit.AuditEntry

::: bast.app.Bast

::: bast.errors.BastError

::: bast._action_chain.CallNext

::: bast.errors.ConfigurationError

::: bast._context.Context

::: bast.models.base.HasMany

::: bast.errors.InvalidInput

::: bast.middleware.Middleware

::: bast.errors.MissingContextError

::: bast.models.base.Model

::: bast.errors.NotFound

::: bast.models.query.Page

::: bast.errors.PolicyDenied

::: bast.models.query.Query

::: bast.errors.RelationNotLoaded

::: bast.settings.Settings

::: bast.errors.Unauthenticated

::: bast._context.context

::: bast.models.fields.field

::: bast.events.on

::: bast.policies.policy

::: bast.pipeline.run_action

::: bast.policies.scope

::: bast._context.system

`Job`, `Schedule` and the schedule helpers (`daily`, `weekly`, `hourly`, `monthly`, `every_minutes`) are on the [Jobs](jobs.md) page.
