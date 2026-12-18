# API reference

The class and function pages are generated from the docstrings and type hints in Bast's source. They
cover what `bast` and each feature package export (their `__all__`): that is Bast's public API.
Anything else is internal and may change without notice.

- [The kernel](bast.md): `bast`: actions, models and queries, policies, contexts, errors, settings, and the numeric API types of `bast.types` (`BigInt`, `Int32`, `AsString`).
- [Errors](errors.md): every error class, its status and code, the REST and GraphQL error shapes, and the user errors an action returns in its result.
- [Money and validation](money-and-validation.md): `bast.money` and `bast.validation`: amounts in minor units, the currency table, and text and phone checks that return problems.
- [Settings](settings.md): every environment variable, its default and which feature uses it.
- [Auth](auth.md): `bast.auth`
- [Soft delete](soft-delete.md): `SoftDelete`, `TestFlag`, the deleted-row queries, `DELETE_MODE`, the stamps (`CreatedBy`, `UserStamps`) and the built-in models.
- [Organizations](organizations.md): `bast.organizations`
- [Database](database.md): `bast.database`
- [Jobs](jobs.md): `bast.jobs`
- [Mail](mail.md): `bast.mail`
- [AI](ai.md): `bast.ai`
- [Storage](storage.md): `bast.storage`
- [Notifications](notifications.md): `bast.notifications`
- [Reports](reports.md): `bast.reports`
- [MCP](mcp.md): `bast.mcp`
- [Testing](testing.md): `bast.testing` and the pytest plugin `bast.testing.pytest`

For how the pieces fit together, start with the [quickstart](../quickstart.md) and the
[architecture overview](../architecture/index.md).
