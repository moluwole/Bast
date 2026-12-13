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

Bast needs **Python 3.12 or newer** (`requires-python = ">=3.12"`). CI tests 3.12 and 3.13 on every
change. A new Python version is added when the test suite passes on it. Support for a Python version
is dropped only in a minor release, never in a patch release, and not before CPython's own end of
life for it.

## Supported databases

| Database | Tested on every change | Oldest supported (tested weekly) |
|---|---|---|
| PostgreSQL | 16 | 12 |
| MySQL | 8.4 | 8.0.24 |
| MariaDB | 11.4 | 10.6 |
| SQL Server | 2022 | 2017 |
| SQLite | the one bundled with Python 3.12 and 3.13 | 3.35 |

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
