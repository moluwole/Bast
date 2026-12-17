# Soft delete

Import `SoftDelete` and `TestFlag` from `bast`. They need the `database` feature. For the steps, see
[Soft delete and stamps](../how-to/soft-delete-and-stamps.md).

::: bast.models.soft_delete.SoftDelete

::: bast.models.soft_delete.TestFlag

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
