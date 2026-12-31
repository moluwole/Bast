# Releases

This page says which version of Bast these docs describe, how versions are numbered and where to
find what changed.

## Current status

| | |
|---|---|
| Version these docs describe | `2.0.0a1` |
| Stage | Alpha: the first pre-release of Bast 2. The public API may still change; see [API stability](stability.md). |
| Released | 2026-12-15: [`2.0.0a1` on PyPI](https://pypi.org/project/Bast/2.0.0a1/) and the [GitHub pre-release](https://github.com/moluwole/Bast/releases/tag/v2.0.0a1) |
| On PyPI | As `Bast`, a pre-release (see Released). `pip install Bast` without `--pre` still installs 1.x (see below). |
| How to install | `pip install "Bast[sqlite,auth]==2.0.0a1"`. See [Installation](../get-started/installation.md). |
| Python | 3.12 or 3.13. Python 3.14 needs the next release: on it, the models of `2.0.0a1` have no fields. CI tests `main` on 3.12, 3.13 and 3.14. |
| Databases tested on every change | PostgreSQL 16, MySQL 8.4, MariaDB 11.4, SQL Server 2022 and SQLite |

**What's next.** 2.0.0, the first final version of Bast 2, is released once the pilot app
runs on it. Any pre-release before then is in the changelog and on GitHub Releases.

Until 2.0.0 is released, an alpha, beta or release candidate may change the public API between one
version and the next; each change is in the [upgrade guide](upgrading.md). Pin an exact version
meanwhile. [API stability and versioning](stability.md) says what each stage promises.

## Bast 2 and Bast 1.x on PyPI

The `Bast` project on PyPI holds both series. Its 1.x releases (the newest is 1.0.1) are a different
framework, built on Tornado and Orator. Every Bast 2 version before 2.0.0 is a pre-release, and pip and
uv skip pre-releases unless asked:

| You run | You get |
|---|---|
| `pip install Bast` | 1.0.1, until 2.0.0 is released |
| `pip install --pre Bast` (uv: `uv pip install --prerelease allow Bast`) | The newest Bast 2 pre-release, and pre-releases of its dependencies where there are any |
| `pip install "Bast==2.0.0a1"` | Exactly 2.0.0a1 |
| `uv add "Bast==2.0.0a1"` | Exactly 2.0.0a1 (uv accepts a pinned pre-release without a flag) |

A project still on 1.x that pins `Bast<2` (or `Bast==1.*`) keeps getting 1.x after 2.0.0 too. Moving an
app from 1.x is a rewrite: see [Upgrading from 1.x](upgrading.md#upgrading-to-20-from-1x).

## Where the notes are

What changed in each version is in
[`CHANGELOG.md`](https://github.com/moluwole/Bast/blob/main/CHANGELOG.md), in the
[Keep a Changelog](https://keepachangelog.com) format. Releases are tagged `vVERSION` in git
(`v2.0.0a1`), and each has its notes on [GitHub Releases](https://github.com/moluwole/Bast/releases).
The [upgrade guide](upgrading.md) lists what you must change in your application for each release that
needs changes. How a release is made is on [Release process](release-process.md).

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
something is public, ask in an issue before you depend on it. The full policy, with deprecations and
the supported Python and database versions, is [API stability and versioning](stability.md).

## Supported versions

Security fixes go to the current line only. See [Security](security.md).

| Version | Supported |
|---|---|
| 2.x | Yes. Until 2.0.0 is released, fixes go to the `main` branch and the next pre-release. |
| 1.x (`v1-final`) | No |

## Related

- [API stability and versioning](stability.md)
- [Upgrading from 1.x](upgrading.md)
- [Security](security.md)
- [Known limitations](../limitations.md)
