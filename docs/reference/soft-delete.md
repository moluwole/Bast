# Soft delete

Import `SoftDelete` and `TestFlag` from `bast`. They need the `database` feature. Import `CreatedBy` and
`UserStamps` from `bast` or `bast.auth`; they also need `auth`. For the steps, see
[Soft delete and stamps](../how-to/soft-delete-and-stamps.md).

::: bast.models.soft_delete.SoftDelete

::: bast.models.soft_delete.TestFlag

`is_test` is a plain field, so any caller allowed to create or update a row can set it on every door: it is your
app's own marker. If anything depends on it, check it in a policy, or leave `TestFlag` out and declare your own
`is_test: bool = field(default=False, read_only=True)` (a mixin's field cannot be declared again).

## Query methods

`with_deleted()`, `only_deleted()` and `alive()` are also on every `Query` of a `SoftDelete` model. The first two
raise `ConfigurationError` on a model without the mixin. `alive()` changes nothing there.

::: bast.models.query.Query.with_deleted

::: bast.models.query.Query.only_deleted

::: bast.models.query.Query.alive

## DELETE_MODE

`DELETE_MODE` is `hard` (the default, `bast.settings.DEFAULT_DELETE_MODE`) or `soft`. It decides what `delete()` does
to a `SoftDelete` model, and so what the delete every door generates does. Hard by default, so existing apps keep
today's behaviour; set `DELETE_MODE=soft` to make plain deletes soft on opted-in models. A model without the mixin always hard-deletes. `soft_delete()`,
`restore()` and `force_delete()` do what they say under either value. It is read each time `delete()` runs. See
[Settings](settings.md).

## Stamps

`created_by` and `updated_by` are nullable belongs-to fields to Bast's built-in `User`, with
`on_delete="set_null"`. Bast sets them when a row is written; `updated_by` names the last *user* to change the
row, and NULL means a system-queued job, an API key or the system made the last change. A job runs as the actor
that queued it, so a job a user queued is stamped with that user. No door takes either one. Output shows
`created_by_id` and `updated_by_id`. An override of another shape raises `ConfigurationError` when the class is
defined. On a global model every organization's readers see the stamps, so they show user ids across
organizations; give `User` a public id, or hide the stamps' output, if that matters. See
[Stamps](../how-to/soft-delete-and-stamps.md#stamps). For the exact actor of every change, API keys and system
actors included, use the [change log](../how-to/change-log.md).

::: bast.auth.stamps.CreatedBy

::: bast.auth.stamps.UserStamps

## Built-in models

`bast.auth.User`, `bast.organizations.Organization` and `bast.organizations.Membership` are `SoftDelete` models.
They follow `DELETE_MODE` (`hard` by default) like any other, and `soft_delete()`, `restore()` and
`force_delete()` always work. What a soft delete does to each:

| Model | Soft-deleted | Restored |
|---|---|---|
| `User` | Refused wherever an inactive account is, with the same answer, except that a reset token it already holds is spent ("Invalid or expired reset token"). Its browser sessions, refresh tokens, open password resets, email verification links and MCP tokens are revoked at once, the invitations it sent that nobody accepted are deleted, and its realtime connections close. Its email address stays taken until `force_delete()`, which every database but SQLite refuses while a refresh token, password reset, email verification link, role, membership, MCP token, browser session or in-app notification, or any row of your own that references it without an `on_delete`, still references the user (on SQLite, where Bast leaves foreign keys off, those rows are left pointing at a user that is gone). It drops out of member lists, owner counts and notifications | Signs in again with its password. The restore revokes every credential again, so none comes back however the user was deleted |
| `Organization` | Refused on every door with `ORGANIZATION_REFUSAL`, its API keys included; its realtime connections close at once. Its invitations answer "Invalid or expired invitation". The scheduler skips it and the job runner refuses its queued jobs and durable events. A notification sent in it writes and sends nothing. Its slug stays taken until `force_delete()`, which every database but SQLite refuses while a membership, invitation, API key, MCP token, in-app notification or audit entry, or any row of your own that references it without an `on_delete`, still references it: every row of your tenant models does, since their `organization_id` has no ON DELETE (on SQLite those rows are left pointing at an organization that is gone) | Its memberships and API keys act again, as they were. Jobs denied while it was deleted stay denied |
| `Membership` | Refused from the next request. The member's MCP tokens there are deleted, the unaccepted invitations there to and from the member are cancelled, and their realtime connections there close. `remove_member` soft-deletes it under `DELETE_MODE=soft` | Re-adding the member (an accepted invitation, `users:grant --organization`, `add_member`) restores the same row with the new role, an active status and a new join date; a plain new `Membership` save over an existing row, removed or live, is refused with one 422, the same for both: use `add_member`. Any restore deletes the member's MCP tokens and cancels the unaccepted invitations to and from the member there, and sets a new join date, so neither old MCP tokens nor old invitations work again |

A flag set by raw SQL runs no hook: the row is still refused at the next request, but nothing is revoked until a
`restore()`, which revokes what the soft delete would have. See
[The built-in models](../how-to/soft-delete-and-stamps.md#the-built-in-models).
