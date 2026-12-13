# Upgrading from 1.x

This page covers moving to Bast 2 from Bast 1.x, and the rules for upgrading between Bast 2
releases later. The same guide is kept in the repository as
[`UPGRADE.md`](https://github.com/moluwole/Bast/blob/main/UPGRADE.md). Each section lists the
changes one release needs, and says how likely each is to affect you.

## The version policy

Bast follows [semantic versioning](https://semver.org) from 2.0.0:

- A new **major** version (3.0) is the only kind that may change the public API in a way that breaks
  your application.
- **Minor** releases (2.1) add features. **Patch** releases (2.0.1) fix bugs. Neither needs changes
  to your application.
- Until 2.0.0 is released, its pre-releases (`2.0.0a1`, then betas and release candidates) may change
  the public API. [API stability and versioning](stability.md) says what each stage promises.

To upgrade, change the Bast version your project requires (in `pyproject.toml`, or with
`uv add "Bast==2.0.0a1"`), then work through the section for the new version. See [Releases](releases.md)
for where the notes are.

!!! warning "Pin the exact version while Bast 2 is a pre-release"
    The `Bast` package on PyPI also holds 1.x, and a plain `pip install Bast` resolves to 1.x until 2.0.0
    is released. A range such as `Bast==2.*` behaves differently per tool until then: pip falls back to
    the newest pre-release, while uv refuses it unless you pass `--prerelease=allow`. Require the exact
    version, `Bast==2.0.0a1` (with your extras: `Bast[sqlite,auth]==2.0.0a1`), and move to the next one
    deliberately.

## 2.0.0a1

These changes are between the development snapshots of `main` and 2.0.0a1. A project started on 2.0.0a1
has nothing to do here; a project built on an earlier snapshot of `main` works through them.

### Chunked commits in jobs add an audit column and a session provider method

**Likelihood of impact: high for an app with `audit` on, low otherwise.** Jobs can now commit their work
a chunk at a time with `ctx.chunks`, and a retry resumes after the last chunk that committed. See
[Chunked commits](../features/jobs.md#chunked-commits). Two things change for existing apps:

- **A new nullable column, `bast_audit_entries.chunks`**, with `audit` on. It holds the number of
  chunks a job attempt committed; it is empty for existing rows, for jobs that never use `ctx.chunks`
  and for every other action. With `audit` on, **until the `chunks` column is migrated, every audited
  request returns a 500** (requests refused for invalid input still get 422), because the new code
  writes the column, as `NULL`, on every audit entry, and a refused call is audited too. That includes
  sign-in and token refresh, so nobody can sign in, and every job attempt. An audited call's own data
  change is committed before the audit write fails, so the 500 does not mean the change was rolled
  back. Generate and apply a migration as for any model change, with the new Bast installed and your
  `features` as they will run:

    ```sh
    panther migration:create -m "audit chunks"
    panther migration:run
    ```

    Read the generated file before you commit it (it should add only this column), and apply it on each
    deploy before the new version starts serving, as the [deploying guide](../deploying.md#migrations)
    describes.

- **`SessionProvider` has a new method, `commit(ctx)`**, which commits a context's transaction mid-way.
  Bast's own `database` feature provides it. A session provider of your own (`bast.hooks` is internal,
  see [extension points](../architecture/extension-points.md#internal-may-change)) must add it, or a
  job's chunked loop fails when it commits its first chunk. **If you do not install your own session
  provider, there is nothing to do.**

### Audit redaction runs before every audit sink

**Likelihood of impact: low.** A custom audit sink installed through `bast.hooks` now receives
entries with secret-named keys and hidden fields already redacted. `DatabaseAuditSink` no longer
redacts by key name itself: it only cleans the inputs to JSON.

An app that builds its own `AuditRecord` and hands it to a sink (including through a fan-out sink
that forwards to the database sink) now has its inputs stored as given. Redact them yourself, by key
name and by hidden field, before you hand the record to a sink. Any other app has nothing to do. See
[Custom audit sinks](../features/audit.md#custom-audit-sinks).

### `DATABASE_URL` needs `@`, `#` and `?` percent-encoded on server databases

**Likelihood of impact: low.** On PostgreSQL, MySQL, MariaDB and SQL Server, start-up refuses a
`DATABASE_URL` in which Bast cannot tell where the password ends. Earlier, such a URL could connect to
the wrong host, or show part of the password in a connection error. SQLite URLs are not affected.

- A raw `@` in a query value must be written as `%40`: write
  `postgresql+asyncpg://u:p@h/db?application_name=a%40b`, not `...application_name=a@b`.
- A user name or password that contains `#`, `?` or `@`, or a user name that contains `/`, is refused
  unless percent-encoded: `u:a#b@h/db` becomes `u:a%23b@h/db`, and an Azure-style `user@server` becomes
  `user%40server`. Running `urllib.parse.quote_plus` on the whole user name and the whole password
  always works.
- For SQL Server's `odbc_connect`, use three slashes (`mssql+aioodbc:///?odbc_connect=...`).

The error names what to change and never shows the URL. See
[Database notes](../features/database.md#database-notes).

### Access tokens are signed with a derived key, so each is refused once

**Likelihood of impact: high, with a small effect.** Access tokens are now signed with a key derived from `APP_KEY`
(labelled `bast.auth`), not with `APP_KEY` itself. This is what lets a rotation keep tokens valid. The
price is paid once, when you upgrade: every access token issued before the upgrade is refused.

- Clients get a 401 and ask for a new access token with their refresh token. Refresh tokens are
  unaffected, so nobody has to log in again.
- Nothing to change in your code or settings. If you serve long-lived clients that do not refresh on a
  401, tell them first.
- The same release adds `APP_KEY_NEXT` and `APP_KEY_PREVIOUS`, `panther key:rotate`, `key:status`,
  `key:reseal` and `jobs:reseal`, so later rotations do not repeat this. See
  [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).

## Upgrading to 2.0 from 1.x

**Likelihood of impact: high.** Bast 2 is a rewrite, not an update. No 1.x application runs on it
unchanged, and there is no automatic way to port one. If you cannot port yet, stay on 1.x: the last 1.x
release is preserved at the [`v1-final`](https://github.com/moluwole/Bast/tree/v1-final) tag.

### Installing one series or the other

Both series are the `Bast` package on PyPI. Every Bast 2 version before 2.0.0 is a pre-release, which
pip and uv install only when asked:

| You want | Require |
|---|---|
| To stay on 1.x, now and after 2.0.0 | `Bast<2`, or `Bast==1.0.1`. A plain `Bast` installs 1.0.1 today and Bast 2 once 2.0.0 is out |
| Bast 2 | `Bast[sqlite,auth]==2.0.0a1` (with your own extras), in a new virtual environment |

1.x and 2.x cannot share an environment: both are the package `bast`, and both install a `panther`
command.

What 2.0 needs:

- **Python 3.12 or newer.**
- **A new project layout.** Start one with `panther new` and move your code into it, rather than
  editing a 1.x project in place. The [quickstart](../quickstart.md) walks through it, and
  [The Panther CLI](../cli/index.md) covers the commands.

### What replaces what

| 1.x | 2.0 |
|---|---|
| A Tornado server | An ASGI app, served by Granian with `panther run` |
| Controllers and routes | Actions, served for you as REST endpoints and GraphQL fields; see [Concepts](../concepts.md#define-once) |
| Checks written inside controllers | Policies and scopes, applied the same way through every door |
| Route middleware (`panther create:middleware`) | [Middleware](../features/middleware.md) for what runs around requests (headers, logging); CORS is built in ([settings](../how-to/cors.md)); rate limits are the `rate_limits` feature ([Rate limiting](../features/rate-limiting.md)); who may call an action is a policy. There is no `create:middleware` command |
| Orator models and migrations | `bast.Model` and the `database` feature, with `panther migration:create` and `panther migration:run`; see [Database](../features/database.md) |
| The validator module | Typed action inputs and model fields, validated before your action runs |
| Sessions | The `auth` feature: login with access and rotating refresh tokens, and API keys; see [Auth](../features/auth.md). With `views` on, people sign in to your pages with a [cookie](../features/sign-in.md) |
| Jinja2 views and static files | The `views` feature: pages that run your actions and render Jinja2 templates, with static files; see [Pages and templates](../features/views.md). Or put a frontend of your own in front of the API |

Bast 2 also adds what 1.x did not have: tenancy, audit, background jobs, mail and file storage, each
switched on in `config/app.py` (see [opt-in features](../concepts.md#features-are-opt-in)).

### A suggested order

1. Read [Concepts](../concepts.md) and [Known limitations](../limitations.md) before you move a
   production application.
2. Run `panther new` for a fresh project, and work through the [tutorial](../tutorial/index.md) so
   the shape is familiar.
3. Port your data model: one `Model` per table, and a migration with `panther migration:create`.
   Moving existing data is yours to plan; Bast 2 does not read Orator's migration history.
4. Port each controller as an action, and write the policy that guards it.
5. Move permission checks from middleware into policies; port the rest to [middleware](../features/middleware.md), or to your proxy ([Reverse proxy and HTTPS](../deployment/reverse-proxy.md)).
6. Port views and static files to the `views` feature ([Pages and templates](../features/views.md)), or
   replace them with a frontend served elsewhere.
7. Test over HTTP ([Testing](../testing/index.md)) and deploy following the
   [production checklist](../deployment/checklist.md).

## Related

- [Releases](releases.md)
- [Concepts](../concepts.md)
- [Not in Bast yet](not-yet.md)
- [`UPGRADE.md` on GitHub](https://github.com/moluwole/Bast/blob/main/UPGRADE.md)
