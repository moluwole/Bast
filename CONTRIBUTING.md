# Contributing to Bast

Thank you for helping. Bast is MIT-licensed. By sending a contribution you agree that it is released under the same [license](LICENSE).

Please follow the [Code of Conduct](CODE_OF_CONDUCT.md) in issues, pull requests and discussions.

## Reporting a bug

1. Check the open issues first. If the bug is already reported, add your details to that issue.
2. Open a new issue with a short, specific title.
3. Say what you ran, what you expected, and what happened instead.
4. Include the smallest code that reproduces it, the full traceback, your Python version and OS, and which database you used (SQLite, PostgreSQL, MySQL, MariaDB, SQL Server or another).

Do not paste secrets: `APP_KEY`, database URLs with passwords, or tokens.

## Suggesting a feature

Open an issue that describes the problem you want solved before describing a solution. Explain who hits it and how often, what you do today instead, and how other frameworks handle it, if you know.

A large change, such as a new module or a change to what Bast guarantees, needs agreement on its design first (see [Design discussion](#design-discussion)).

## Setting up

You need Python 3.12 or newer. A server database is optional; the test suite uses SQLite by default.

```sh
git clone https://github.com/moluwole/Bast.git
cd Bast
uv sync --extra dev --extra postgres
```

This creates `.venv` from the committed `uv.lock`. Install uv from [docs.astral.sh/uv](https://docs.astral.sh/uv/). If you change dependencies in `pyproject.toml`, run `uv lock` and commit the updated `uv.lock`; CI fails when it is out of date.

Without uv, pip works too:

```sh
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,postgres]"
```

## Running the checks

CI runs these on a pull request: the tests on SQLite, Postgres, MySQL, MariaDB and SQL Server, pyright on 3.12 (its configured `pythonVersion`), and the repository checks (the lockfile, the architecture rules, the docs build and its examples, known advisories). Each database's suite is split into shards on runners of their own: four for MySQL, three each for SQLite and SQL Server, and two each for Postgres and MariaDB. Each job runs its tests with `-n auto`, then its `serial` tests one at a time. The tests that time the JSON codec (`tests/test_json_cost.py`) touch no database, so they run once per Python, in the `json-cost` job (see [Running the suite the way CI does](#running-the-suite-the-way-ci-does)).

**What a pull request runs.** Each database runs on one Python: SQLite on 3.14, Postgres on 3.12, MySQL on 3.12, MariaDB on 3.14 and SQL Server on 3.12, so the oldest and the newest are covered. A push to `main`, the Sunday schedule and a manual run (Actions > CI > Run workflow, on any branch) run SQLite on 3.12, 3.13 and 3.14, and every other database on 3.12 and 3.14: a third leg of each would cost far more time. Run it by hand on your branch when you want the full matrix before merging.

**The light-path rule.** A pull request that changes only `docs/**`, `bench/**`, `overrides/**`, `mkdocs.yml` or Markdown files (`*.md`, anywhere but `src/` and `tests/`, where a Markdown file can be package data or a fixture a test reads) cannot change what the database suites test. There, SQLite (3.14) still runs the whole suite and `json-cost` still runs, because many tests read the docs and the benchmarks, and the other databases and `integration` are skipped. A change to a benchmark file other than Markdown (`bench/**`, not `*.md`) also runs Postgres (3.12), because the ladder's parity tests (`tests/bench`) run on Postgres and SQLite: a bench-only pull request runs `test-sqlite (3.14)` and both halves of `test-postgres (3.12)`. If any other file changes, the database suites run. If the list of changed files cannot be read, everything runs.

**Changing the plan.** On a pull request, CI plans with the base branch's copy of `scripts/ci_plan.py`, so an edit to `ci_plan.py` alone cannot relax its own pull request's plan. A change to `.github/workflows/ci.yml` itself can, so workflow changes need a reviewer's eye (CODEOWNERS covers `.github/`). A change to `ci_plan.py` takes effect for pull requests once it is merged; until then its unit tests (`tests/test_ci_plan.py`, and `tests/test_ci_workflow.py`, which runs the plan step's shell) prove it.

**Main tests its latest commit.** A running CI on `main` is never cancelled, but GitHub keeps only one pending run per concurrency group, so a queued `main` run is replaced by a newer push. A commit squeezed between two quick merges may only be tested as part of the next one.

**Required checks.** Branch protection requires nine: `test-sqlite (3.12)`, `test-sqlite (3.13)`, `test-sqlite (3.14)`, `test-postgres (3.12)`, `test-postgres (3.14)`, `test-postgres (3.12, shard 2/2)`, `test-postgres (3.14, shard 2/2)`, `typecheck` and `json-cost`. They report on every pull request, and a skipped required check counts as passing, so a docs-only pull request is not left waiting on a leg it does not run. The Postgres names are the two shards of each leg. The SQLite names are gates: small jobs that run after a leg's three shards (`test-sqlite (3.14, shard 1/3)` and so on) and pass only when all three passed, or when the plan left that leg out. If a gate is red, look at its shards. The gate's rule is a few lines of shell in `ci.yml`, and `tests/test_ci_workflow.py` runs them. `checks`, `integration`, MySQL, MariaDB and SQL Server also run on pull requests, but they are not required. The `checks` job folds the repository checks into one runner, and `integration` runs the S3, Docker image and mail suites in turn on one runner. `scripts/ci_plan.py` is the source of truth for which Python each database runs on and which paths are light; read it, not this paragraph, if they ever differ.

The Release dry run (`.github/workflows/release.yml`) is not a required check. A pull request runs it only when it changes `src/**`, `pyproject.toml`, `uv.lock`, `README.md`, `LICENSE`, `CHANGELOG.md`, `UPGRADE.md`, `.github/build-constraints.txt`, `scripts/smoke_wheel.py` or the workflow itself. A newer push to a pull request cancels its older CI, Release and Bench runs.

```sh
uv run pytest -q        # the test suite, on a throwaway SQLite database
uv run pytest -n auto   # the same, across every CPU (each worker gets its own server database and Redis db)
uv run pyright          # strict type checking: must report 0 errors
```

With a pip-installed environment, run `pytest -q` and `pyright` directly.

CI also runs the full suite on every officially supported database: Postgres 16, MySQL 8.4, MariaDB 11.4 and SQL Server 2022 (and SQLite, the default). To do the same locally, `scripts/test-db` starts a throwaway Docker container for one of them on a free port and prints the `TEST_DATABASE_URL` to export:

```sh
eval "$(scripts/test-db start mysql)"   # or postgres, mariadb, mssql
uv run pytest -q
scripts/test-db stop mysql               # removes the container and its data
```

`scripts/test-db` takes a subcommand and a database (`postgres`, `mysql`, `mariadb` or `mssql`; add `-oldest`, as in `mysql-oldest`, for the oldest version Bast supports):

| Command | What it does |
|---|---|
| `scripts/test-db start <database>` | starts the container on a free port (127.0.0.1 only) and prints `export TEST_DATABASE_URL='...'` |
| `scripts/test-db test <database> [pytest args]` | runs the suite in a Linux container (Python 3.13, with Microsoft's ODBC driver) on the database's network; the container for the database must be started first |
| `scripts/test-db stop <database>` | removes the container and its data |

The `-oldest` variants run the oldest versions Bast supports: Postgres 12, MySQL 8.0.24, MariaDB 10.6, SQL Server 2017 (SQLite 3.35 is tested in CI only). MySQL 8.0.13 to 8.0.23 are not used because they reject `CREATE INDEX` on a table with an expression default (error 1067). A weekly workflow, `.github/workflows/oldest-databases.yml` (also runnable by hand, and not a required check), runs the full suite on them. Their containers are named like `bast-test-mysql-oldest`, so they can run beside the current ones. The MySQL and SQL Server images are amd64 only and run under emulation on Apple Silicon (slow).

The containers are named `bast-test-<database>` and use the same images as CI, pinned by digest. For SQL Server the script first builds that image with its Full-Text Search component (`scripts/docker/mssql-fts`, and `mssql-fts-2017` for `mssql-oldest`), which search needs and Microsoft's image leaves out; the first build downloads about 500 MB. Set `BAST_TEST_PREFIX` (default `bast`) to run a second set alongside, from another checkout or by another person on the same machine: `BAST_TEST_PREFIX=mine scripts/test-db start mysql` names the container `mine-test-mysql`, and the `test` runner's image and cache volume follow the prefix too. Use the same prefix for `start`, `test` and `stop`. The SQL Server URL carries `TrustServerCertificate=yes` because the container's TLS certificate is self-signed; never use that setting in production. Each database needs its driver extra: `--extra postgres` for Postgres, `--extra mysql` for MySQL and MariaDB (`dev` already includes both), and `--extra mssql` for SQL Server. SQL Server also needs Microsoft's ODBC driver installed on your machine (`msodbcsql18`, from Microsoft's package repository or `brew install microsoft/mssql-release/msodbcsql18`); on Apple Silicon its image runs under emulation. Without the driver, run the suite inside a Linux container that has it and shares the database's network (the first run builds the image and installs the dependencies):

```sh
scripts/test-db start mssql
scripts/test-db test mssql -q            # any pytest arguments; works for the other databases too
scripts/test-db stop mssql
```

The script and CI create the SQL Server test database with `READ_COMMITTED_SNAPSHOT ON` (read committed snapshot isolation), which Bast requires on SQL Server: without it a read waits on another transaction's uncommitted write. On SQL Server the test suite also sets `LOCK_TIMEOUT` to 10 seconds on every connection (SQL Server waits forever by default), so a test that blocks on a lock fails with error 1222 instead of hanging. The benchmark ladder tests run only on Postgres and SQLite and are skipped on the others: the benchmark is Postgres-only by design.

The jobs tests run on the in-process queue always, and on Redis too when `TEST_REDIS_URL` is set (without it the Redis ones are skipped). CI sets `TEST_REDIS_URL=redis://127.0.0.1:6379/0` (an address, so connecting needs no name lookup) against a `redis:7` service. To do the same locally:

```sh
docker run -d --rm --name bast-test-redis -p 6379:6379 redis:7
TEST_REDIS_URL=redis://127.0.0.1:6379/0 pytest -q
docker stop bast-test-redis
```

The tests use their own `bast:test:` key prefix and delete every key under it before and after each test. Even so, point `TEST_REDIS_URL` at a throwaway Redis rather than one that holds data you care about. Under `pytest -n`, worker *N* uses Redis db *N + 1* and the database `<name>_gwN` (on Postgres, MySQL, MariaDB and SQL Server, where it is created with read committed snapshot isolation on) instead of the ones named in the URLs. The worker databases are created on first use and kept, and with `TEST_REDIS_URL` set you can run at most 15 workers (`-n 15`), because Redis has 16 dbs. CI also turns off Postgres's disk syncs (`fsync`, `synchronous_commit`, `full_page_writes`) for speed. It keeps MySQL's and MariaDB's data on a memory disk (`--tmpfs /var/lib/mysql`) for the same reason, and the job's last step fails if that disk is nearly full. Both are safe only for a throwaway database. The `dev` extra already includes the `redis` package. It combines with `TEST_DATABASE_URL`.

### Running the suite the way CI does

Each database job runs its shard of the suite, in two steps:

```sh
uv run pytest -n auto -m "not serial" --shard 1/2                             # the shard's tests, across every CPU
uv run pytest -m serial --shard 1/2 --ignore=tests/test_json_cost.py          # then its timing-sensitive tests, one at a time
```

`--shard K/N` is an option of `tests/conftest.py`: MySQL has four shards, SQLite and SQL Server three, Postgres and MariaDB two. A test's shard is a hash of its id, so the shards never overlap and together hold every test. Leave `--shard` out to run the whole suite. The `json-cost` job runs `uv run pytest tests/test_json_cost.py` on each Python. A `serial` test measures time or waits on a deadline, so beside other workers it can fail without a bug. The files listed in `tests/support/selection.py` are `serial`, each with its reason, and so is any test marked `@pytest.mark.serial`. Mark a test `serial` only for that reason: anything else belongs in the parallel run. Plain `uv run pytest -n auto` still runs every test, the serial ones among the rest, which is fine on a quiet machine.

The S3 storage tests (`tests/storage/test_s3_server.py`, marked `s3`) are skipped unless `TEST_S3_URL` is set. `scripts/test-s3` starts a throwaway SeaweedFS server in Docker and prints the line that sets it:

```sh
eval "$(scripts/test-s3 start)"
uv run --extra dev pytest -q -m s3
scripts/test-s3 stop
```

`scripts/test-s3 start` needs Docker, plus `curl` and `uv` (its readiness check uses both). CI runs the same script, so the same pinned image and flags. Docker picks a free port on 127.0.0.1, and the credentials are throwaway values. The server runs with `-s3.autoCreateBucket=false`, because the tests assert that a missing bucket is an error, as on AWS. `BAST_TEST_PREFIX` names the container as it does for `scripts/test-db` (`<prefix>-test-s3`, default `bast`). `stop` removes the container and its data.

Pull requests that change `src/bast/` or `bench/` also run the benchmark ladder against FastAPI (`.github/workflows/bench.yml`). It is not a required check, but read its result: a slowdown beyond the tolerance against `bench/ladder/baseline.json` is reported there (see `bench/RESULTS.md`).

## Making a change

- **One change per pull request.** A pull request fixes one bug or adds one thing, so it can be reviewed and, if needed, reverted on its own.
- **Branch from `main`**, and keep your branch up to date with it before asking for review.
- **Tests come with the code.** A fix includes a test that fails without it. A feature includes tests for what it does and for the inputs it refuses.
- **Keep Bast's guarantees.** Every action goes through one pipeline, whichever way it is called (REST or GraphQL). Data never crosses between organizations. Every change is audited. If your change touches the pipeline, policies, tenancy or audit, say in the pull request how those still hold.
- **Keep the public API typed.** Code must pass `pyright` in strict mode without new `# pyright: ignore` comments, unless you explain each one.
- **Update the docs** (`README.md`, `docs/`, `examples/shop`) when behaviour a user can see changes.

### Docs

The pages in `docs/` are the site at [bast.readthedocs.io](https://bast.readthedocs.io), built by [Zensical](https://zensical.org) from `mkdocs.yml`. To preview your change:

```sh
uv sync --extra docs
uv run zensical serve      # http://localhost:8000, rebuilt as you save
```

**A change to public behaviour needs a change to the docs, in the same pull request.** That means a new or changed feature, setting, command, error message, default or limit, and a deprecation or a breaking change (which also goes in `UPGRADE.md`). The pull request template has a checkbox for it.

[Writing the docs](https://bast.readthedocs.io/en/latest/project/writing-docs/) is the guide to how the site is organised, how to add a page, how to include code from `examples/`, how to update the API reference and what each docs check does. The docs checks to run before you push, which need `uv sync --extra dev` (the examples import every feature):

```sh
uv run pytest tests/docs tests/test_docs_database.py -q   # links, docstrings, CLI docs, examples
uv run pytest docs -n auto -rs                            # runs the pages' complete Python examples
uv run zensical build --strict                            # fails on any warning
```

CI builds the site with `uv run zensical build --strict`, which fails on any warning, such as a link to a page or an anchor that does not exist. A link from a page in `docs/` to anything outside `docs/` (`examples/`, `bench/`, this file) must be a full GitHub URL, such as `https://github.com/moluwole/Bast/tree/main/examples/shop`: a relative `../` link works on GitHub but not on the site, and a test (`tests/docs/test_site_links.py`) refuses it. The same guide is in the repository as `docs/project/writing-docs.md`.

### Commit messages

- Write the subject in the imperative mood, under 72 characters: "Add cursor pagination to lists", not "Added pagination".
- Use the body, if needed, to say why the change was made.
- Reference issues as `#123`.

### Design discussion

Changes that decide how Bast works, not just how one piece of code works, are agreed before they are built. Open an issue that records the problem, the options considered, what you propose and why, and what stays open, and wait for a maintainer to agree before you open the pull request. The pull request description then says what was decided and why.

## Review

A maintainer reviews every pull request. Expect questions: they are about the code, never about you. Pull requests that pass CI, stay small and explain their reasoning get merged fastest.
