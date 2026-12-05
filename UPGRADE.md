# Upgrade guide

Each section of this guide covers one Bast release that needs changes to your application, and lists
those changes. Each change says how likely it is to affect you.

Bast follows [semantic versioning](https://semver.org) from 2.0.0. Only a new major version, such as
3.0, may change the public API in a way that breaks your application; minor releases (2.1) add
features and patch releases (2.0.1) fix bugs, and neither needs changes to your application. Until
2.0.0 is released, the `2.0.0.devN` and `2.0.0rcN` releases may change anything.

To upgrade, change the Bast version your project requires (in `pyproject.toml`, or with
`uv add "Bast==2.*"`), then work through the section for the new version. Bast 2 is not on PyPI
yet: the `Bast` package there is 1.x, so until 2.0.0 is published, install from a git checkout as
the [quickstart](docs/quickstart.md) shows.

## Unreleased

### Email verification adds a column and a table

**Likelihood of impact: low.** Email verification is new and off by default. It adds a nullable column,
`users.email_verified`, and a table, `email_verifications` (`user_id`, `email`, `purpose`, `generation`,
`token_hash`, `expires_at`, `used_at`). Nothing about sign-in, registration or any policy changes until you
set `EMAIL_VERIFICATION` to `optional` or `required`.

- Run `panther migration:create` and `panther migration:run` **before** you deploy the new code.
- A NULL `users.email_verified` counts as verified. Existing users, accounts registered while
  `EMAIL_VERIFICATION` is `off`, and users made by seeds or scripts keep NULL and stay subject to nothing.
  Only registering under `optional` or `required` stores `false`.
- Setting `EMAIL_VERIFICATION` to anything but `off` needs the `mail` feature, or the app refuses to start.
- `EMAIL_VERIFICATION_URL`, when set, must be an absolute `https` URL (plain `http` only to localhost).
- The built-in policy is named `email.verified`. An app policy named `verified` is yours and unaffected.
- Accepting an invitation stores an account it creates as verified; it no longer marks an existing
  account verified.
- Switching to `required` leaves access tokens already issued working for at most `ACCESS_TOKEN_TTL`
  seconds. Refresh tokens are checked at once. API keys created by an unverified owner keep working.

See [Email verification](docs/features/auth.md#email-verification).

### `DATABASE_URL` needs `@`, `#` and `?` percent-encoded on server databases

**Likelihood of impact: low.** On PostgreSQL, MySQL, MariaDB and SQL Server, start-up now refuses a
`DATABASE_URL` in which Bast cannot tell where the password ends. Earlier, such a URL could connect to
the wrong host, or show part of the password in a connection error. SQLite URLs are not affected.

- A raw `@` in a query value must now be written as `%40`: write
  `postgresql+asyncpg://u:p@h/db?application_name=a%40b`, not `...application_name=a@b`.
- A user name or password that contains `#`, `?` or `@`, or a user name that contains `/`, is refused
  unless percent-encoded: `u:a#b@h/db` becomes `u:a%23b@h/db`, and an Azure-style `user@server` becomes
  `user%40server`. Running `urllib.parse.quote_plus` on the whole user name and the whole password
  always works.
- For SQL Server's `odbc_connect`, use three slashes (`mssql+aioodbc:///?odbc_connect=...`).

The error names what to change and never shows the URL. See
[Database notes](docs/features/database.md#database-notes).

## Upgrading to 2.0 from 1.x

**Likelihood of impact: high.** Bast 2 is a rewrite, not an update. No 1.x application runs on it
unchanged, and there is no automatic way to port one. If you cannot port yet, stay on 1.x: the last
1.x release is preserved at the [`v1-final`](https://github.com/moluwole/Bast/tree/v1-final) tag.

What 2.0 needs:

- **Python 3.12 or newer.**
- **A new project layout.** Start one with `panther new` and move your code into it, rather than
  editing a 1.x project in place. The [quickstart](docs/quickstart.md) walks through it.

What replaces what:

| 1.x | 2.0 |
|---|---|
| A Tornado server | An ASGI app, served by Granian with `panther run` |
| Controllers and routes | Actions, served for you as REST endpoints and GraphQL fields; see [Concepts](docs/concepts.md#define-once) |
| Checks written inside controllers | Policies and scopes, applied the same way through every door |
| Route middleware (`panther create:middleware`) | None. Who may call an action is a policy; CORS and rate limiting go in a proxy in front (see [known limitations](docs/limitations.md)) |
| Orator models and migrations | `bast.Model` and the `database` feature, with `panther migration:create` and `panther migration:run`; see [Features](docs/features/database.md) |
| The validator module | Typed action inputs and model fields, validated before your action runs |
| Sessions | The `auth` feature: login with access and rotating refresh tokens, and API keys; see [Features](docs/features/auth.md) |
| Jinja2 views and static files | None: Bast 2 serves APIs. Put a frontend or a template server in front of it |

Bast 2 also adds what 1.x did not have: tenancy, audit, background jobs, mail and file storage,
each switched on in `config/app.py` (see [opt-in features](docs/concepts.md#features-are-opt-in)).
Read the [known limitations](docs/limitations.md) before you move a production application.
