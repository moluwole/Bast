# Releases

This page says which version of Bast these docs describe, how versions are numbered and where to
find what changed.

## Current status

| | |
|---|---|
| Version these docs describe | `2.0.0.dev0` |
| Stage | Development. Bast 2 is not released. |
| On PyPI | No. The `Bast` package on PyPI is the 1.x series. |
| How to install | From a git checkout: `pip install -e ".[sqlite,auth]"`. See [Installation](../get-started/installation.md). |
| Python | 3.12 or newer. CI tests 3.12 and 3.13. |
| Databases tested on every change | PostgreSQL 16, MySQL 8.4, MariaDB 11.4, SQL Server 2022 and SQLite |

Until 2.0.0 is released, the `2.0.0.devN` and `2.0.0rcN` versions may change anything, including the
public API, between one version and the next.

## Where the notes are

There is no `CHANGELOG` file. Releases are tagged `vX.Y.Z` in git, and each has its notes on
[GitHub Releases](https://github.com/moluwole/Bast/releases). The [upgrade guide](upgrading.md) lists
what you must change in your application for each release that needs changes.

The last 1.x release is preserved at the
[`v1-final`](https://github.com/moluwole/Bast/tree/v1-final) tag.

## Versioning policy

From 2.0.0, Bast follows [semantic versioning](https://semver.org):

| Release | Example | May contain |
|---|---|---|
| Major | 3.0.0 | Changes to the public API that break your application. |
| Minor | 2.1.0 | New features. Safe to take. |
| Patch | 2.0.1 | Bug fixes. Safe to take. |

The semantic versioning promise is about Bast's public API. In practice, the API reference and a test
(`tests/docs/test_public_docstrings.py`) treat as public the names that the `bast` package and its
feature packages list in `__all__`. Things marked internal (`bast.hooks`, and any module or name that
starts with `_`) are not public, and the policy does not promise them. If you are unsure whether
something is public, ask in an issue before you depend on it.

## Supported versions

Security fixes go to the current line only. See [Security](security.md).

| Version | Supported |
|---|---|
| 2.x | Yes. Until 2.0.0 is released, fixes go to the `main` branch. |
| 1.x (`v1-final`) | No |

## Related

- [Upgrading from 1.x](upgrading.md)
- [Security](security.md)
- [Known limitations](../limitations.md)
