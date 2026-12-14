# Search

Import `search`, `SearchResults` and `CrossHit` from `bast.search` (the `search` feature); `bast` does not export
them. `Model.search` returns a `SearchPage`. See [Search](../features/search.md).

::: bast.models.base.Model.search

::: bast.search.across.search

::: bast.search.across.SearchResults

::: bast.search.across.CrossHit

::: bast.search.results.SearchPage

::: bast.search.results.SearchHit

::: bast.search.results.PassageHit

::: bast.search.runtime

## Backends

A package adds a backend with a driver: an in-database one (`InDatabaseDriver`) or one that keeps its own index
(`ExternalDriver`). Import these from `bast.search.drivers`.

::: bast.search.drivers.register_driver

::: bast.search.drivers.InDatabaseDriver

::: bast.search.drivers.ExternalDriver

::: bast.search.drivers.Entry

::: bast.search.drivers.EntryKey

::: bast.search.drivers.RankedEntry

::: bast.search.drivers.Candidate

## Testing

Import `DriverSuite` from `bast.testing.search`. `wait_for_full_text`, for SQL Server's background index, is with
the [test database helpers](testing.md#the-test-database).

::: bast.testing.search.DriverSuite
