# Contributing to Bast

Thank you for helping. Bast is MIT-licensed. By sending a contribution you agree that it is released under the same [license](LICENSE).

Please follow the [Code of Conduct](CODE_OF_CONDUCT.md) in issues, pull requests and discussions.

## Reporting a bug

1. Check the open issues first. If the bug is already reported, add your details to that issue.
2. Open a new issue with a short, specific title.
3. Say what you ran, what you expected, and what happened instead.
4. Include the smallest code that reproduces it, the full traceback, your Python version and OS, and which database you used (SQLite or Postgres).

Do not paste secrets: `APP_KEY`, database URLs with passwords, or tokens.

## Suggesting a feature

Open an issue that describes the problem you want solved before describing a solution. Explain who hits it and how often, what you do today instead, and how other frameworks handle it, if you know.

A large change, such as a new module or a change to what Bast guarantees, needs agreement on its design first (see [Design discussion](#design-discussion)).

## Setting up

You need Python 3.12 or newer. Postgres is optional; the test suite uses SQLite by default.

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

CI runs these and every one must pass before a pull request can merge: the tests on Python 3.12 and 3.13 (with `-n auto`), pyright on 3.12 (its configured `pythonVersion`).

```sh
uv run pytest -q        # the test suite, on a throwaway SQLite database
uv run pytest -n auto   # the same, across every CPU (each worker gets its own Postgres database and Redis db)
uv run pyright          # strict type checking: must report 0 errors
```

With a pip-installed environment, run `pytest -q` and `pyright` directly.

To run the suite on Postgres 16 as CI does, start a throwaway database and point the tests at it:

```sh
docker run -d --rm --name bast-test-pg -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=bast_test -p 5432:5432 postgres:16
TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/bast_test uv run pytest -q
docker stop bast-test-pg
```

The jobs tests run on the in-process queue always, and on Redis too when `TEST_REDIS_URL` is set (without it the Redis ones are skipped). CI sets `TEST_REDIS_URL=redis://localhost:6379/0` against a `redis:7` service. To do the same locally:

```sh
docker run -d --rm --name bast-test-redis -p 6379:6379 redis:7
TEST_REDIS_URL=redis://localhost:6379/0 pytest -q
docker stop bast-test-redis
```

The tests use their own `bast:test:` key prefix and delete every key under it before and after each test. Even so, point `TEST_REDIS_URL` at a throwaway Redis rather than one that holds data you care about. Under `pytest -n`, worker *N* uses Redis db *N + 1* and the Postgres database `<name>_gwN` instead of the ones named in the URLs. The worker databases are created on first use and kept, and with `TEST_REDIS_URL` set you can run at most 15 workers (`-n 15`), because Redis has 16 dbs. CI also turns off Postgres's disk syncs (`fsync`, `synchronous_commit`, `full_page_writes`) for speed. That is safe only for a throwaway database. The `dev` extra already includes the `redis` package. It combines with `TEST_DATABASE_URL`.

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

CI builds the site with `uv run zensical build --strict`, which fails on any warning, such as a link to a page that does not exist. Run it before you push. A link from a page in `docs/` to anything outside `docs/` (`examples/`, `bench/`, this file) must be a full GitHub URL, such as `https://github.com/moluwole/Bast/tree/main/examples/shop`: a relative `../` link works on GitHub but not on the site, and a test (`tests/docs/test_site_links.py`) refuses it.

### Commit messages

- Write the subject in the imperative mood, under 72 characters: "Add cursor pagination to lists", not "Added pagination".
- Use the body, if needed, to say why the change was made.
- Reference issues as `#123`.

### Design discussion

Changes that decide how Bast works, not just how one piece of code works, are agreed before they are built. Open an issue that records the problem, the options considered, what you propose and why, and what stays open, and wait for a maintainer to agree before you open the pull request. The pull request description then says what was decided and why.

## Review

A maintainer reviews every pull request. Expect questions: they are about the code, never about you. Pull requests that pass CI, stay small and explain their reasoning get merged fastest.
