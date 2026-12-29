# API stability and versioning

This page says what each kind of Bast release promises about its API, how a deprecation works, and
which Python and database versions are supported. It is the policy. [Releases](releases.md) says which
version is current, and the [upgrade guide](upgrading.md) lists what to change for each one.

## Version numbers

Bast's versions follow [semantic versioning](https://semver.org) from 2.0.0, written the way Python
packaging writes them ([PEP 440](https://peps.python.org/pep-0440/)):

| Version | Example | Kind |
|---|---|---|
| Alpha | `2.0.0a1`, `2.0.0a2` | A pre-release, for trying Bast and reporting problems |
| Beta | `2.0.0b1` | A pre-release whose public API is frozen unless a problem forces a change |
| Release candidate | `2.0.0rc1` | A pre-release that becomes 2.0.0 unless a bug is found |
| Final | `2.0.0`, `2.1.0`, `2.0.1` | A release with the semantic versioning promise |

Every release is published on PyPI as `Bast`, tagged `vVERSION` in git (`v2.0.0a1`), and recorded in
the [changelog](https://github.com/moluwole/Bast/blob/main/CHANGELOG.md).

## What each stage promises

| Stage | The public API | Database schema of Bast's own tables | Upgrade notes |
|---|---|---|---|
| Alpha (`aN`) | May change in any release, including in a way that breaks your app | May change; each change ships a migration you generate | Every breaking change is in the upgrade guide |
| Beta (`bN`) | Frozen. Changes only to fix a serious problem, each one listed | Changes only with the same bar | As for alpha |
| Release candidate (`rcN`) | Frozen. Only bug fixes | Frozen | As for alpha |
| 2.x final | Semantic versioning: only a new major version (3.0) may break it | Additive in a minor version, with a migration; never removed before 3.0 | A minor or patch release needs no change to your app |

So pin an exact version while Bast 2 is a pre-release (`Bast==2.0.0a1`), and read the upgrade guide
before you move to the next one. From 2.0.0, `Bast>=2.0,<3` is safe.

A pre-release is not a toy: it runs the full test suite on every supported database, as a final release
does. The stage is about how settled the API is, not how tested the code is.

## What is public

The promise covers Bast's public API:

- the names the `bast` package and its feature packages (`bast.auth`, `bast.jobs`, ...) list in
  `__all__`, which are the names in the [API reference](../reference/index.md);
- the settings and their meaning ([Configuration](../configuration.md));
- the `panther` commands and their options ([Panther CLI](../cli/commands.md));
- the shape of what a door answers: REST routes and status codes, GraphQL types and error codes, MCP
  tool names, as the feature pages document them.

It does not cover anything marked internal: `bast.hooks`, any module or name that starts with `_`, the
exact text of error messages and log lines, or the SQL Bast emits. If you need something that is not
public, ask in an issue before you depend on it.

## Search and AI in the alpha

[Search](../features/search.md) (`bast.search`) and [AI](../features/ai.md) (`bast.ai`) were the last
features in before 2.0.0a1, so they are the least settled parts of the alpha. The alpha row above applies
to them exactly as to the rest of Bast:

- **Their public API may change in any alpha.** That covers the names `bast.search`, `bast.ai`,
  `bast.testing.search` and `bast.testing.ai` list in `__all__`, `config/search.py` and `config/ai.py`, their
  settings (`SEARCH_BACKEND`, `AI_MODEL`, `AI_USAGE_LIMIT`), the `panther search:migration` and
  `search:reindex` commands, the `set_ai_limit` action, and the AI error codes.
- **Their driver interfaces are public too, and the most likely to change.** That is a search backend (the
  `bast.search.drivers` entry-point group and `bast.testing.search.DriverSuite`) and an AI driver (the
  `bast.ai.driver.Driver` protocol, the `bast.ai.drivers` entry-point group and `bast.testing.ai.DriverSuite`).
  An alpha may add a required member to a protocol or a case to a driver suite. A driver package should pin
  the exact Bast version it was tested with, and run the driver suite against each new pre-release before it
  widens the pin.
- **Their tables are Bast's own tables.** A change to them ships with a migration you generate, listed in
  the upgrade guide: for the search tables with `panther search:migration`, for the AI usage and limit tables
  with `panther migration:create`, as for any other Bast table.
- **What is not shipped yet has no promise at all.** No provider driver is built in (the names `anthropic`
  and `openai` are reserved for them), and AI streaming, retrieval and agents have no API yet. When they
  arrive they add to the API, and the changelog says so.

From the beta on, search and AI are frozen with the rest of the public API.

## Deprecations

From 2.0.0, a public name or behaviour is not removed without a deprecation first:

1. It is marked deprecated in a minor release: a `DeprecationWarning` when it is used, a warning on its
   documentation page, and a line in the changelog.
2. It keeps working for the rest of the major version.
3. It is removed in the next major version (3.0), listed in that version's upgrade guide.

`bast`, the old name of the `panther` command, is an example: it still works and prints a notice.

Before 2.0.0 (alpha, beta and release candidates), a change may skip the deprecation step, but it is
always in the upgrade guide.

## Supported Python versions

Bast needs **Python 3.12 or newer** (`requires-python = ">=3.12"`). CI tests 3.12, 3.13 and 3.14
on every change to `main`: SQLite on all three, the other databases on the oldest and the newest. A new Python version is added when the test suite passes on it. Support for a Python
version is dropped only in a minor release, never in a patch release, and not before CPython's own end of
life for it.

On Python 3.14, Bast is tested on 3.14.4 and 3.14.5. **Use 3.14.5 or newer in production**:

- **Cost:** 3.14.0 to 3.14.4 have another garbage collector, which
  [3.14.5 took out again](https://www.python.org/downloads/release/python-3145/). On 3.14.4, a 1 MiB request body full of
  decimal numbers took up to 4.4 times the CPU time of the costliest ordinary body of that size. On 3.12, 3.13 and
  3.14.5 it stays below 1.75 times.
- **An error message:** on 3.14.4, the start-up error for an unsupported field type can show part of the type as
  `__annotationlib_name_1__` instead of its name. It still names the field.

## Supported databases

| Database | Tested on every change | Oldest supported (tested weekly) |
|---|---|---|
| PostgreSQL | 16 | 12 |
| MySQL | 8.4 | 8.0.24 |
| MariaDB | 11.4 | 10.6 |
| SQL Server | 2022 | 2017 |
| SQLite | the one bundled with Python 3.12, 3.13 and 3.14 | 3.35 |

Other databases SQLAlchemy supports asynchronously (Oracle, for one) are best-effort: not tested, and
not covered by this policy. [Database](../features/database.md) says why each oldest version is the
oldest. Raising an oldest supported version is a breaking change for an app on that version, so it
happens only in a minor release and is in the upgrade guide.

## Security fixes

Security fixes go to the newest release line only. Until 2.0.0, that is the newest pre-release. See
[Security](security.md).

## Related

- [Releases](releases.md)
- [Upgrading](upgrading.md)
- [Release process](release-process.md), for maintainers
