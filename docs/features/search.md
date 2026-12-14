# Search

The `search` feature finds records by the words in them, on the app's own database. It is off until you list it in
`features` in `config/app.py`, and it needs `database`.

This page covers turning it on and its settings; the declarations and queries are added with the feature's later
parts.

## Settings

- `SEARCH_BACKEND`: `database` (the default; the database's own full-text search), `memory` (this process only:
  tests, development; a change is searchable once it commits), or a backend a package installs. It wins over
  `backend` in `config/search.py`. An unknown name stops startup with an error that lists the installed ones.
- `config/search.py` may set `backend` and `language`. `language` is `english` by default; the others are `simple`,
  `danish`, `dutch`, `finnish`, `french`, `german`, `hungarian`, `italian`, `norwegian`, `portuguese`, `romanian`,
  `russian`, `spanish`, `swedish` and `turkish`. Any other name stops startup with an error that lists them.

## Backends

A backend other than `database` keeps its own index. What it finds is re-loaded through the model's scoped query
(organization first, then the policy scopes), so it never shows a record the caller cannot see; on a model with
policy scopes a page can come back shorter than asked, with a cursor for the rest. Such a backend counts facets in
its own index, so a model that declares both `facets` and a policy scope stops startup on it.

A package adds a backend by naming a driver factory in the `bast.search.drivers` entry-point group (or calling
`bast.search.drivers.register_driver`), and proves it with the driver test suite:

```python
from bast.testing.search import DriverSuite


class TestMyBackend(DriverSuite):
    backend = "mine"
```
