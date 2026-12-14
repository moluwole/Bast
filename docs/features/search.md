# Search

The `search` feature finds records by the words in them, on the app's own database. It is off until you list it in
`features` in `config/app.py`, and it needs `database`.

This page covers turning it on and its settings; the declarations and queries are added with the feature's later
parts.

## Settings

- `SEARCH_BACKEND`: `database` (the default; the database's own full-text search) or `memory` (this process only:
  tests, development). It wins over `backend` in `config/search.py`.
- `config/search.py` may set `backend` and `language`. `language` is `english` by default; the others are `simple`,
  `danish`, `dutch`, `finnish`, `french`, `german`, `hungarian`, `italian`, `norwegian`, `portuguese`, `romanian`,
  `russian`, `spanish`, `swedish` and `turkish`. Any other name stops startup with an error that lists them.
