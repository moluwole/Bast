# Installation

Bast 2 is `2.0.0.dev0` and is **not on PyPI yet**. You install it from a checkout of the repository.
This page gets you to a working `panther` command, and lists what each extra installs.

!!! warning "Do not run `pip install Bast`"
    The `Bast` package on PyPI is the old 1.x line (the newest release there is 1.0.1). It is a different
    framework with a different API, and none of this documentation applies to it. Until 2.0 is
    released, install from the repository as shown below.

## What you need

| You need | Why |
|---|---|
| Python 3.12 or newer | Bast uses current typing features. `requires-python` is `>=3.12`, and older Pythons are refused (see [errors](#common-install-errors)) |
| `git` | To get the code |
| `curl` and `jq` (optional) | The tutorial calls the API with `curl` and picks values out of responses with `jq` |

Check your Python:

=== "macOS / Linux"

    ```sh
    python3 --version
    ```

=== "Windows"

    ```text
    py --version
    ```

If it prints a version below 3.12, install a newer Python first from
[python.org](https://www.python.org/downloads/) or your system's package manager.

## Install from a checkout

Get the code and make a virtual environment, so that Bast's packages stay out of your system Python.

=== "venv"

    === "macOS / Linux"

        ```sh
        git clone https://github.com/moluwole/Bast.git
        cd Bast
        python3 -m venv .venv && . .venv/bin/activate
        pip install -e ".[sqlite,auth]"
        ```

    === "Windows"

        ```text
        git clone https://github.com/moluwole/Bast.git
        cd Bast
        py -m venv .venv
        .venv\Scripts\activate
        pip install -e ".[sqlite,auth]"
        ```

=== "uv"

    === "macOS / Linux"

        ```sh
        git clone https://github.com/moluwole/Bast.git
        cd Bast
        uv venv && . .venv/bin/activate
        uv pip install -e ".[sqlite,auth]"
        ```

    === "Windows"

        ```text
        git clone https://github.com/moluwole/Bast.git
        cd Bast
        uv venv
        .venv\Scripts\activate
        uv pip install -e ".[sqlite,auth]"
        ```

[uv](https://docs.astral.sh/uv/) is an alternative to pip and venv. Use whichever you have.

`-e` means editable: the installed `bast` is the code in your checkout, so a `git pull` updates it.
Until 2.0 is released its code lives on the integration branch: if the default branch does not
have it yet, check that branch out after cloning.

!!! note "How these steps were checked"
    The macOS/Linux steps with `venv` and `uv` were run on macOS. The Windows tabs show the
    standard commands for Windows; they were not run on Windows.

## Choose extras

Bast's base install is only the **kernel**. Each feature brings its own packages as an *extra*, so
you install what you use. An extra goes in the brackets, separated by commas: `".[sqlite,auth,jobs]"`.
These are the extras `pyproject.toml` defines:

| Extra | Adds | Use it for |
|---|---|---|
| `database` | SQLAlchemy, Alembic | The `database` feature, without choosing a database driver |
| `sqlite` | `database` and aiosqlite | SQLite: the quickstart, the tutorial, tests |
| `postgres` | `database` and asyncpg | PostgreSQL (`postgresql+asyncpg://`) |
| `mysql` | `database`, asyncmy and cryptography | MySQL and MariaDB (`mysql+asyncmy://`, `mariadb+asyncmy://`) |
| `mssql` | `database` and aioodbc | SQL Server (`mssql+aioodbc://`). Needs the system ODBC driver `msodbcsql18` |
| `oracle` | `database` and oracledb | Oracle (`oracle+oracledb://`). Best-effort, not part of the supported set |
| `auth` | `database`, PyJWT and argon2-cffi | The `auth` and `organizations` features: accounts, tokens, passwords |
| `jobs` | redis and cryptography | The `jobs` feature with Redis (the default driver). `cryptography` encrypts queued mail |
| `mailgun` | httpx | The Mailgun mail transport |
| `resend` | httpx | The Resend mail transport |
| `ses` | httpx and aiobotocore | The Amazon SES mail transport |
| `s3` | aiobotocore | The S3 storage disk (S3, Spaces, R2, MinIO) |
| `otel` | opentelemetry-api | The `observability` feature. Your app picks the SDK and exporter |
| `mcp` | the MCP SDK | The `mcp` feature: actions served as AI tools |
| `oauth` | `auth`, `mcp` and httpx | The `oauth` feature: sign-in for MCP clients |
| `all` | `postgres`, `sqlite`, `mysql`, `auth`, `jobs`, `rate-limits`, `mailgun`, `resend`, `ses`, `storage`, `s3`, `otel`, `mcp`, `oauth` | Everything a deployment might need (not `mssql` or `oracle`) |
| `testing` | httpx, pytest and pytest-asyncio | `bast.testing`: the test client, fakes and pytest plugin. See [Testing](../testing/index.md) |
| `bench` | FastAPI, Celery, psycopg2 | The benchmark apps, for contributors |
| `docs` | Zensical, mkdocstrings, sybil | Building this documentation site |
| `dev` | `all`, `bench`, `docs`, pytest, httpx, pyright and more | Working on Bast itself |

For this documentation's tutorial you need `sqlite` and `auth` first. The tutorial tells you when to
add `jobs` (chapter 8). Choosing a database driver is covered in
[Configuration](../configuration.md#databases) and the how-to guides
([PostgreSQL](../how-to/connect-postgres.md), [MySQL](../how-to/connect-mysql.md),
[SQL Server](../how-to/connect-sql-server.md)).

## Check that it works

```sh
panther --help
```

```text
Usage: panther [OPTIONS] COMMAND [ARGS]...

  Panther: migrations, keys, roles and the development server.

Options:
  --app TEXT  The app as module:attr (or set APP_MODULE).  [default: app:app]
  --help      Show this message and exit.

Commands:
  create:action           Write actions/<name>.py with an action class...
  create:mailer           Write mailers/<name>.py (a mail transport) and...
  create:model            Write models/<name>.py with a model class NAME.
  create:policy           Write policies/<name>.py with the policy for...
  generate:key            Write a new random APP_KEY into ./.env.
  jobs:failed             List the parked jobs: id, name, state, error,...
  jobs:retry              Queue the parked job JOB_ID again, its attempts...
  migration:create        Write a migration for the changes in your models.
  migration:reset         Undo every migration (drops the tables they...
  migration:rollback      Undo the latest migration.
  migration:run           Apply migrations to the database.
  new                     Create a project directory NAME with no...
  organizations:backfill  Write the migration that moves existing rows...
  run                     Serve the app with Granian.
  scheduler               Queue the recurring jobs of config/schedule.py...
  users:grant             Give the user EMAIL the role ROLE (app-wide, or...
  worker                  Run queued jobs until SIGTERM or SIGINT...
```

`panther` is the command line tool for everything outside your code. `bast` is a deprecated alias for
it. [Panther CLI](../cli/index.md) lists every command.

## Common install errors

`ERROR: Package 'bast' requires a different Python: 3.9.6 not in '>=3.12'`
:   Your Python is too old. Check `python --version` first: with an old Python and an old pip (3.9 with pip 21) the error can be the `setup.py` one below instead. This is the real message from Python 3.9; the version in it is yours.
    Install Python 3.12 or newer and make the virtual environment again with it. (Only the 3.9 message was
    captured. Python 3.10 and 3.11 are refused the same way, with their own version in the text.)

`panther: command not found`
:   The virtual environment is not active in this terminal, so the shell cannot find the command. Run
    the activation line again (`. .venv/bin/activate`, or `.venv\Scripts\activate` on Windows). You
    need it in every new terminal.

`ERROR: Directory '.' is not installable` or `File "setup.py" or "setup.cfg" not found`
:   You are not in the `Bast` folder, or your pip is very old. Run `cd Bast`, and upgrade pip with
    `python -m pip install -U pip`. With pip 21, an editable install of a `pyproject.toml`-only
    project fails with the `setup.py` message.

`'database' needs: pip install 'Bast[sqlite]' (DATABASE_URL uses aiosqlite)`
:   Start-up error from `panther run`: a feature is on whose extra is not installed. Each feature names
    the extra it needs (`'auth' needs: pip install 'Bast[auth]'`). Install it with the checkout form,
    for example `pip install -e ".[sqlite,auth]"`. Start-up errors are listed in
    [Configuration](../configuration.md#start-up-errors).

`ModuleNotFoundError: No module named 'bast'`
:   You are using a different Python than the one you installed into, often a system Python. Activate
    the virtual environment, or run `python -m pip show bast` to see where it is installed.

More are in [Panther CLI troubleshooting](../cli/troubleshooting.md). The first error above was run
for this page. The others are standard shell and pip behaviour, and the extras message is quoted from
Bast's start-up checks.

## Next

- [Quickstart](../quickstart.md): run the reference shop and call it over REST and GraphQL in ten
  minutes.
- [Concepts](../concepts.md): the ideas Bast is built on.
- [The tutorial](../tutorial/index.md): build a notes app, one chapter at a time.
