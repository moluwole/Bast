# Project

This section is about Bast as a project: where it stands, how it is released, what is and is not
built, how to upgrade, how to get help and how to contribute.

!!! info "Status"
    Bast 2 is at `2.0.0a1`, an alpha on PyPI, and free to change before 2.0.0 is released. A plain
    `pip install Bast` still serves the old 1.x series, a different framework: name the version
    (see [Releases](releases.md)).

## In this section

| Page | Read it to |
|---|---|
| [FAQ](faq.md) | Get quick answers to what a newcomer or someone evaluating Bast asks first. |
| [Troubleshooting](troubleshooting.md) | Fix an app that will not start, a 401, 403 or 404 you did not expect, a refused migration, jobs that do not run, mail that is not sent. |
| [Not in Bast yet](not-yet.md) | See what is planned but not built, and what Bast does not do at all. |
| [Upgrading from 1.x](upgrading.md) | Move from Bast 1.x, or follow the upgrade policy for later releases. |
| [Releases](releases.md) | See the current version, how to install it from PyPI, and where the changelog is. |
| [API stability and versioning](stability.md) | See what alpha, beta and 2.0.0 promise, how deprecations work, and which Python and database versions are supported. |
| [Release process](release-process.md) | Publish a release to PyPI (maintainers). |
| [Contributing](contributing.md) | Set up a development checkout, run the checks and send a change. |
| [Writing the docs](writing-docs.md) | Add or change a page of this site. |
| [Security](security.md) | Report a vulnerability, and see the security behaviour built into Bast. |

## Source, conduct and license

- The code is at [github.com/moluwole/Bast](https://github.com/moluwole/Bast).
- Everyone who takes part in issues, pull requests and discussions follows the
  [Code of Conduct](https://github.com/moluwole/Bast/blob/main/CODE_OF_CONDUCT.md).
- Bast is open-source software under the
  [MIT license](https://github.com/moluwole/Bast/blob/main/LICENSE).

## History

Bast started in 2018 as a Laravel-inspired Python framework built on Tornado and Orator, with the
`panther` command. Bast 2 is a rewrite. The last 1.x release is preserved at the
[`v1-final`](https://github.com/moluwole/Bast/tree/v1-final) tag. The
[upgrade page](upgrading.md) says what replaces what.

Thanks to Bast 1.x's contributors: abiodun_solomon (the migration generator), eltNEG and Wisdom Anthony.

## Related

- [Home](../index.md)
- [Known limitations](../limitations.md)
- [Contributing](contributing.md)
