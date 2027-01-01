# Installation

Bast 2 is `2.0.0a1`, an alpha published on PyPI as a **pre-release** of the `Bast` package. This page
gets you to a working `panther` command, and lists what each extra installs.

!!! warning "`pip install Bast` on its own installs 1.x"
    The `Bast` package on PyPI also holds the old 1.x line (the newest release there is 1.0.1). It is a
    different framework with a different API, and none of this documentation applies to it. pip and uv
    skip pre-releases unless asked, so until 2.0.0 is released, name the Bast 2 version you want, as
    below.

## What you need

| You need | Why |
|---|---|
| Python 3.12 or newer | Bast uses current typing features. `requires-python` is `>=3.12`, and older Pythons are refused (see [errors](#common-install-errors)) |
| `git` (only to install from a checkout) | To get the code |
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

## Install from PyPI

Make a virtual environment, so that Bast's packages stay out of your system Python, and install Bast
with the extras you need (here `sqlite` and `auth`, for the tutorial):

=== "venv"

    === "macOS / Linux"

        ```sh
        python3 -m venv .venv && . .venv/bin/activate
        pip install "Bast[sqlite,auth]==2.0.0a1"
        ```

    === "Windows"

        ```text
        py -m venv .venv
        .venv\Scripts\activate
        pip install "Bast[sqlite,auth]==2.0.0a1"
        ```

=== "uv"

    In a uv project (a folder with a `pyproject.toml`, which `uv init` or `panther new` makes):

    ```sh
    uv add "Bast[sqlite,auth]==2.0.0a1"
    ```

    Or in a plain virtual environment: `uv venv`, activate it, then `uv pip install "Bast[sqlite,auth]==2.0.0a1"`.

[uv](https://docs.astral.sh/uv/) is an alternative to pip and venv. Use whichever you have.

The version is pinned on purpose. While Bast 2 is a pre-release, any version may change the public API
([API stability](../project/stability.md)), so move to the next one deliberately, with the
[upgrade guide](../project/upgrading.md). `pip install --pre "Bast[sqlite,auth]"` also works and takes
the newest pre-release, but `--pre` lets pip pick pre-releases of Bast's dependencies too. uv's
equivalent is `--prerelease allow`.

## Install from a checkout

To work on Bast itself, or to run the newest code on `main` before it is released, install from a
checkout of the repository instead. Get the code and make a virtual environment, so that Bast's packages stay out of your system Python.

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

Where Bast came from decides where a project from `panther new` takes it. Installed from a package index
such as PyPI, the project depends on that same release, `Bast[sqlite]==2.0.0a1`. Installed from a checkout
(or from git, or a wheel file), the project takes Bast from the GitHub repository instead, with a
`[tool.uv.sources]` entry: such a Bast may hold code that no release has. See [`panther new`](../cli/commands.md#new).

!!! note "How these steps were checked"
    The checkout steps with `venv` and `uv` were run on macOS. The PyPI steps were run against the
    2.0.0a1 wheel the release workflow builds, installed from the file; every release also installs its
    own wheel in a clean environment and runs `panther` before it is uploaded. The Windows tabs show the
    standard commands for Windows; they were not run on Windows.

## Choose extras

Bast's base install is only the **kernel**. Each feature brings its own packages as an *extra*, so
you install what you use. An extra goes in the brackets, separated by commas: `"Bast[sqlite,auth,jobs]==2.0.0a1"`
from PyPI, or `".[sqlite,auth,jobs]"` from a checkout.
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
| `storage` | python-multipart | Actions that take an `Upload` from a multipart request body |
| `s3` | `storage` and aiobotocore | The S3 storage disk (S3, Spaces, R2, MinIO) |
| `otel` | opentelemetry-api | The `observability` feature, and [error reporting through OpenTelemetry](../deployment/error-reporting.md#send-errors-through-opentelemetry). Your app picks the SDK and exporter |
| `sentry` | sentry-sdk | [Error reporting](../deployment/error-reporting.md) to Sentry, or a tool that takes its events |
| `mcp` | mcp (the official MCP SDK) | The `mcp` feature: the MCP tool door for AI clients |
| `oauth` | `auth`, `mcp` and httpx | The `oauth` feature: sign-in for MCP clients |
| `cache` | redis | The `cache` feature with Redis (the default store) |
| `rate-limits` | redis | The `rate_limits` feature with Redis (the default store) |
| `realtime` | redis | The `realtime` feature with Redis (the default broker), across processes |
| `views` | Jinja2 | The `views` feature: server-rendered pages, templates and cookie sign-in |
| `all` | `postgres`, `sqlite`, `mysql`, `auth`, `jobs`, `rate-limits`, `realtime`, `cache`, `mailgun`, `resend`, `ses`, `storage`, `s3`, `otel`, `sentry`, `mcp`, `oauth`, `views` | Everything a deployment might need (not `mssql` or `oracle`) |
| `testing` | httpx, pytest and pytest-asyncio | `bast.testing`: the test client, fakes and pytest plugin. See [Testing](../testing/index.md) |
| `bench` | FastAPI, Celery, psycopg2 | The benchmark apps, for contributors |
| `docs` | Zensical, mkdocstrings, sybil | Building this documentation site |
| `dev` | `all`, `bench`, `docs`, pytest, httpx, pyright and more | Working on Bast itself |

Some features have no extra of their own (the [features table](../features/index.md) lists what each needs).
`organizations`, `audit`, `notifications`, `reports` and `search` need only what `database` or `auth`
installs. `ai` needs nothing more: it keeps its usage in the database with `database` on, or in Redis
through the `jobs` extra. Its provider drivers come from packages, which bring their own dependencies. A
search backend from a package seals its cursors with `cryptography` (in `jobs` and `mysql`).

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

`ERROR: No matching distribution found for Bast==2.0.0a1`
:   pip found no Bast 2 it may install. Usually your Python is older than 3.12: pip leaves out a release
    whose `requires-python` your Python does not meet, so it lists only 1.x versions. Check
    `python --version`. Otherwise check the version you typed against the
    [releases page](../project/releases.md).

`pip show Bast` says 1.0.1, or `panther --help` lists commands this page does not
:   You installed the 1.x series: `pip install Bast` without a version or `--pre` does that until 2.0.0.
    Run `pip uninstall Bast`, then install with the version, as above.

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
    the extra it needs (`'auth' needs: pip install 'Bast[auth]'`). Install it with the version you
    have, for example `pip install "Bast[sqlite,auth]==2.0.0a1"`, or `pip install -e ".[sqlite,auth]"` in
    a checkout. Start-up errors are listed in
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
