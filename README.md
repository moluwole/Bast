<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/moluwole/Bast/main/docs/assets/brand/bast-horizontal-dark-background.svg">
    <img src="https://raw.githubusercontent.com/moluwole/Bast/main/docs/assets/brand/bast-horizontal-full-color.svg" alt="Bast" width="360">
  </picture>
</h1>

## About Bast

Bast 2 is an async Python framework. You define your models, actions and policies once, and Bast
serves them as a REST API, a GraphQL API and AI tools (MCP) through one pipeline. Tenancy, authentication, authorization, audit and events are part of that pipeline, so
every door enforces the same rules without you wiring them up again. It gives you:

- [Models, actions and policies defined once](docs/concepts.md#define-once), served over REST and GraphQL.
- [Opt-in features](docs/concepts.md#features-are-opt-in): a small kernel, with everything else off until you list it.
- [Database models, queries and migrations](https://bast.readthedocs.io/en/latest/features/database/), with a transaction per action, on PostgreSQL,
  MySQL/MariaDB, SQL Server or SQLite (other SQLAlchemy async databases best-effort).
- [Users, login and API keys](https://bast.readthedocs.io/en/latest/features/auth/), with roles.
- [Tenancy](https://bast.readthedocs.io/en/latest/features/organizations/): every record and role belongs to an organization.
- [An audit entry](https://bast.readthedocs.io/en/latest/features/audit/) for every mutating action.
- [Background jobs](https://bast.readthedocs.io/en/latest/features/jobs/), workers and [recurring jobs](https://bast.readthedocs.io/en/latest/features/scheduling/).
- [Mail](https://bast.readthedocs.io/en/latest/features/mail/) through named mailers (SMTP, Mailgun, Resend, SES, failover).
- [Notifications](https://bast.readthedocs.io/en/latest/features/notifications/) by mail and in an in-app list, with an API for the list.
- [File storage](https://bast.readthedocs.io/en/latest/features/storage/) on local or S3-compatible disks, with expiring links.
- [Rate limiting](https://bast.readthedocs.io/en/latest/features/rate-limiting/) per action, on every door, with sign-in and password reset limited out of the box.
- [AI tools (MCP)](https://bast.readthedocs.io/en/latest/features/mcp/): the actions you mark, served to AI clients under the caller's own rights ([AI safety](https://bast.readthedocs.io/en/latest/ai-safety/)).
- [Scripts, seeds and tests](docs/concepts.md#outside-actions-bastcontext) under the same rules.
- [The `panther` command](https://bast.readthedocs.io/en/latest/cli/commands/) for projects, migrations, the server and workers.

**Status:** `2.0.0.dev0`, under active development and not yet on PyPI.

## Learning Bast

Start with the [quickstart](docs/quickstart.md): it installs Bast, runs the reference shop and calls it over REST and
GraphQL. Then read the [concepts](docs/concepts.md), the [features](https://bast.readthedocs.io/en/latest/features/) and the
[known limitations](docs/limitations.md). The [shop](examples/shop) is the reference app, and
[`bench/RESULTS.md`](bench/RESULTS.md) is a first performance baseline.

## Versions

Bast follows [semantic versioning](https://semver.org) from 2.0.0: only a new major version (3.0) may break your
application, and minor and patch releases are always safe to take. Until 2.0.0 is released, the
`2.0.0.devN` and `rcN` releases may change anything. Releases are tagged `vX.Y.Z`, with notes on
[GitHub Releases](https://github.com/moluwole/Bast/releases). The [upgrade guide](UPGRADE.md) lists
what to change for each version. The 1.x series is preserved at the
[`v1-final`](https://github.com/moluwole/Bast/tree/v1-final) tag.

## Contributing

Thank you for considering contributing to Bast. Read the [contribution guide](CONTRIBUTING.md) first.

## Code of Conduct

To keep the Bast community welcoming to all, please review and abide by the [Code of Conduct](CODE_OF_CONDUCT.md).

## Security Vulnerabilities

Please review [the security policy](SECURITY.md) on how to report a security vulnerability.

## License

Bast is open-source software licensed under the [MIT license](LICENSE).

## History

Bast started in 2018 as a Laravel-inspired Python framework built on Tornado and Orator, with the `panther` CLI. Bast 2 is a rewrite. The last 1.x release is preserved at the [`v1-final`](https://github.com/moluwole/Bast/tree/v1-final) tag.

Thanks to Bast 1.x's contributors: abiodun_solomon (the migration generator), eltNEG and Wisdom Anthony.
