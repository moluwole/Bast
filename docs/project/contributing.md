# Contributing

Thank you for helping. This page is a summary to get you started. The full guide, which is the
authority, is
[`CONTRIBUTING.md`](https://github.com/moluwole/Bast/blob/main/CONTRIBUTING.md) in the repository.

Bast is MIT-licensed: a contribution is released under the same
[license](https://github.com/moluwole/Bast/blob/main/LICENSE). Please follow the
[Code of Conduct](https://github.com/moluwole/Bast/blob/main/CODE_OF_CONDUCT.md) in issues, pull
requests and discussions.

## Report a bug

1. Check the open issues. If the bug is reported, add your details there.
2. Otherwise open an issue with a short, specific title.
3. Say what you ran, what you expected and what happened.
4. Include the smallest code that reproduces it, the full traceback, your Python version and OS, and
   which database you used.

Do not paste secrets: `APP_KEY`, database URLs with passwords, or tokens. A security problem does not
go in a public issue; see [Security](security.md).

## Suggest a feature

Open an issue that describes the problem first, not the solution: who hits it, how often, what you do
today and how other frameworks handle it. A large change, such as a new feature or a change to what
Bast guarantees, needs agreement on its design before you build it.

## Set up a checkout

You need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/). A server database is optional:
the tests use SQLite by default.

```sh
git clone https://github.com/moluwole/Bast.git
cd Bast
uv sync --extra dev --extra postgres
```

This creates `.venv` from the committed `uv.lock`. If you change dependencies in `pyproject.toml`, run
`uv lock` and commit the new `uv.lock`: CI fails when it is out of date.

## Run the checks

CI runs these on every pull request. Nine checks are required to merge: `test-sqlite (3.12)`,
`test-sqlite (3.13)`, `test-sqlite (3.14)`, `test-postgres (3.12)` and `test-postgres (3.14)` with the second half of
each Postgres one (`shard 2/2`), `typecheck` and `json-cost`. They report on every pull request, and a skipped required check
counts as passing. SQLite's suite runs in three parts, and its check passes only when every part did, or
when the pull request does not run that Python. `checks` (the lockfile, the architecture
rules, the docs build and its examples, known advisories), `integration` (S3, the Docker image and the
mail rules), MySQL, MariaDB and SQL Server also run, but they are not required.

```sh
uv run pytest -q          # the test suite, on a throwaway SQLite database
uv run pytest -n auto     # the same, across every CPU
uv run pyright            # strict type checking: 0 errors
uv run zensical build --strict   # the docs site: fails on any warning
```

The `zensical` command needs the docs extra: `uv sync --extra docs`. The docs-only tests are fast:

```sh
uv run pytest tests/docs -q
```

CI runs the suite on every supported database: PostgreSQL 16, MySQL 8.4, MariaDB 11.4, SQL Server 2022
and SQLite. A pull request runs each database on one Python: SQLite and MariaDB on 3.14, the others on
3.12. A push to `main`, the Sunday schedule and a manual run (Actions > CI > Run workflow, on any branch)
run SQLite on 3.12, 3.13 and 3.14, and every other database on 3.12 and 3.14.

A pull request that changes only `docs/`, `bench/`, `overrides/`, `mkdocs.yml` or Markdown files
(outside `src/` and `tests/`, where Markdown can be package data or a test fixture) runs the suite on
SQLite alone and skips the other databases. A change to the benchmark's code (`bench/`, not Markdown) also
runs PostgreSQL, where the benchmark's parity tests run. Any other change runs them all. The list of
Pythons and light paths lives in
[`scripts/ci_plan.py`](https://github.com/moluwole/Bast/blob/main/scripts/ci_plan.py). CI plans a pull
request with the base branch's copy of that script, so a change to it takes effect once merged; its unit
tests prove it before then.

A running CI on `main` is never cancelled, but GitHub keeps only one pending run per concurrency group: a
queued `main` run is replaced by a newer push. So `main` tests its latest commit, and a commit squeezed
between two quick merges may only be tested as part of the next one.

The Release dry run is not a required check. A pull request runs it only when it changes the package
(`src/`, `pyproject.toml`, `uv.lock`, the packaged text files, the smoke script or the workflow). A newer
push to a pull request cancels its older CI, Release and Bench runs.

To run the suite against one of them locally, `scripts/test-db`
starts a throwaway Docker container and prints the URL to use:

```sh
eval "$(scripts/test-db start mysql)"   # or postgres, mariadb, mssql
uv run pytest -q
scripts/test-db stop mysql              # removes the container and its data
```

Add `-oldest` to the database name (`mysql-oldest`) to run the oldest version Bast supports: PostgreSQL 12,
MySQL 8.0.24, MariaDB 10.6 or SQL Server 2017. A weekly workflow runs the suite on those.

The jobs tests also run on Redis when `TEST_REDIS_URL` is set. The full guide covers `scripts/test-db test`, a
second set of containers with `BAST_TEST_PREFIX`, SQL Server's ODBC driver and Redis.

## Make a change

- One change per pull request, so it can be reviewed and reverted on its own.
- Branch from `main` and keep the branch up to date with it.
- Tests come with the code. A fix includes a test that fails without it.
- Keep Bast's guarantees: every action goes through one pipeline, data never crosses organizations,
  every change is audited. If you touch the pipeline, policies, tenancy or audit, say in the pull
  request how those still hold.
- Keep the public API typed: `pyright` strict, with no new `# pyright: ignore` comments unless you
  explain them.
- **Update the docs when behaviour a user can see changes.** See [Writing the docs](writing-docs.md).

Write the commit subject in the imperative, under 72 characters ("Add cursor pagination to lists"),
and reference issues as `#123`.

## Review

A maintainer reviews every pull request. Pull requests that pass CI, stay small and explain their
reasoning are merged fastest. Questions in review are about the code, never about you.

## Related

- [Writing the docs](writing-docs.md)
- [Security](security.md)
- [`CONTRIBUTING.md` on GitHub](https://github.com/moluwole/Bast/blob/main/CONTRIBUTING.md)
