# Auth

The `auth` feature gives you **users**, **register** and **login** with rotating refresh tokens,
**API keys**, password reset, and an **actor** on every request, so [policies](../policies.md) can ask
who is calling and which roles they hold. Turn it on when people or programs sign in to your app.

It adds a set of ready-made actions under `/api/auth/...` (and the same fields in GraphQL). They are
ordinary actions: validated, audited, with secrets redacted from the audit log.

## Turning it on

```python
# config/app.py
features = ["database", "auth"]
```

```sh
pip install -e ".[sqlite,auth]"         # from a git checkout; `auth` brings PyJWT and argon2
panther generate:key                    # writes APP_KEY into .env
panther migration:create -m "auth" && panther migration:run
```

Needs: `database`; `APP_KEY` of at least 32 bytes (it signs access tokens; `panther generate:key`
writes one); `pip install "Bast[auth]"`. `ACCESS_TOKEN_TTL` (default 900 seconds) and
`REFRESH_TOKEN_TTL` (default 2592000, thirty days) are the token lifetimes.

## A basic example

Register, then sign in. Without `organizations` registering takes `email`, `password` and `name`; with
it, also `organization_name` (see [organizations](organizations.md)). The password must be at least 12
characters. The examples below are the shop's, which has `organizations` on, and were run against
it.

=== "REST"

    ```sh
    curl -s localhost:8000/api/auth/register -H 'content-type: application/json' \
      -d '{"email": "ada@example.com", "password": "correct-horse-battery", "name": "Ada", "organization_name": "Acme"}'
    # {"access_token": "eyJ...", "refresh_token": "...", "token_type": "bearer", "organization_id": 1}

    curl -s localhost:8000/api/auth/login -H 'content-type: application/json' \
      -d '{"email": "ada@example.com", "password": "correct-horse-battery"}'
    # {"access_token": "eyJ...", "refresh_token": "...", "token_type": "bearer"}
    ```

=== "GraphQL"

    ```graphql
    mutation {
      login(email: "ada@example.com", password: "correct-horse-battery")
    }
    ```

    The result is one JSON value, `{"data": {"login": {"access_token": "...", "refresh_token": "...",
    "token_type": "bearer"}}}`.

Send the access token on every later request:

```sh
curl -s localhost:8000/api/customers -H "Authorization: Bearer $ACCESS_TOKEN" -H "X-Organization: 1"
```

A wrong password is `401 unauthenticated` with the message `Invalid email or password`, the same for an
unknown address.

## How it works

- **Access tokens** are signed JWTs (HS256, signed with `APP_KEY`), valid for `ACCESS_TOKEN_TTL`
  seconds. They carry the user's id and session generation. Send them as
  `Authorization: Bearer <token>`.
- **Refresh tokens** are random opaque strings, valid for `REFRESH_TOKEN_TTL` seconds. Only their
  SHA-256 hash is stored. `POST /api/auth/refresh` with `{"refresh_token": "..."}` exchanges one for a
  new pair and revokes the old one: each token works once.
- **Passwords** are stored as argon2 hashes only, in a hidden field that never appears in any output.
- **The actor.** For each request Bast resolves who is calling: a user (from the bearer token), an API
  key (from `X-API-Key`), or the anonymous actor (no credentials). The actor and its roles are what
  your policies see.
- **Roles.** Without `organizations`, roles are **app-wide**: a user holds a set of roles that apply
  everywhere (the `user_roles` table), and an API key is an app-wide key with one role.
  Registering creates a user with **no roles**, so nobody can do anything role-guarded yet. Bootstrap
  the first owner from the command line, then grant others over the API:

  ```sh
  panther users:grant ada@example.com owner
  ```

  ```sh
  # an owner (or an admin, for any role but owner) assigns a role to a user id
  curl -s localhost:8000/api/auth/roles -H "Authorization: Bearer $TOKEN" \
    -H 'content-type: application/json' -d '{"user_id": 2, "role": "manager"}'
  ```

  (`AssignRole` is `POST /api/auth/roles`.) With `organizations` on, roles come from memberships
  instead and `users:grant` takes `--organization SLUG`; there is no `AssignRole` then, members are
  brought in by [invitation](organizations.md#invitations).
- **The ready-made actions:**

  | Action | REST | Policy |
  |---|---|---|
  | register | `POST /api/auth/register` | public |
  | login | `POST /api/auth/login` | public |
  | refresh | `POST /api/auth/refresh` | public |
  | logout | `POST /api/auth/logout` (revokes the refresh token; always answers `{"ok": true}`) | public |
  | request password reset | `POST /api/auth/password-reset/request` (needs `mail`) | public |
  | reset password | `POST /api/auth/password-reset/confirm` (needs `mail`) | public |
  | create API key | `POST /api/auth/api-keys` | `api_keys.create`: owner or admin |
  | list API keys | `POST /api/auth/api-keys/list` | `api_keys.manage`: owner or admin |
  | revoke API key | `POST /api/auth/api-keys/revoke` (`{"id": 2}`, answers `{"ok": true}`) | `api_keys.manage`: owner or admin |
  | rotate API key | `POST /api/auth/api-keys/rotate` (`{"id": 1}`; a new key with a new id, the old one refused) | `api_keys.manage`: owner or admin |
  | assign role | `POST /api/auth/roles` (only without `organizations`) | `roles.assign`: owner or admin |

  An owner may grant any role; an admin any role except `owner` (`Only an owner can grant the owner
  role`). A role name is a lower-case letter, then letters, digits, `_` or `-`, at most 64.

## Advanced use

### MCP clients that sign in with OAuth

With the `oauth` feature on, an AI client such as ChatGPT can be connected to a person's account through
[OAuth](mcp-oauth.md). A connection **acts as that person**, in the organization they approved it for (with
`organizations`), with their role as it is on every call. It is a different kind of credential from the ones
above, and the doors treat the kinds differently:

| Credential | REST and GraphQL | `/mcp` |
|---|---|---|
| Access token (JWT) | accepted | accepted |
| API key | accepted | accepted |
| Personal MCP token (`bast_mcp_...`) | refused | accepted |
| OAuth access token (`bast_oat_...`) | refused (`401 unauthenticated`) | accepted |
| OAuth refresh token (`bast_ort_...`) | refused; it only works at `POST /oauth/token` | refused |

Signing out everywhere and resetting the password **do not disconnect OAuth clients**, as with personal MCP
tokens: a person disconnects them with the connection actions (`POST /api/oauth/connections/list` and
`.../disconnect`), and should do so after a suspected compromise. Deactivating a person (`users.is_active =
false`) makes their connections refuse every call and refresh until they are reactivated. See
[OAuth sign-in for MCP clients](mcp-oauth.md#what-a-connection-can-do).

### API keys

An owner or admin creates a key with a role. The key is shown **once**, in the response:

```sh
curl -s localhost:8000/api/auth/api-keys -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"name": "ci", "role": "clerk"}'
# {"id": 1, "name": "ci", "prefix": "pxf7ftko", "role": "clerk", "api_key": "bast_..."}
```

Programs send it in the `X-API-Key` header instead of a bearer token:

```sh
curl -s localhost:8000/api/customers -H "X-API-Key: $API_KEY"
```

With the shop's `clerk` key this lists the organization's customers, with or without an
`X-Organization: 1` header. A key is bound to one role and, with `organizations`, to the
organization that created it: naming another organization in the header is refused. Only a hash of the
key is stored, so a lost key cannot be shown again: create another. See
[manage API keys and roles](../how-to/api-keys-and-roles.md).

### Signing out everywhere

Refresh tokens rotate: each use revokes the token and issues a new one.
Presenting a rotated token again, while it is of the current session generation and not expired, is
taken as theft. That, and a password reset, sign the user out everywhere. Any other revoked token (one
logged out, one revoked by a sign-out, one from before the last sign-out, an expired one) is simply
refused: replaying an old token cannot sign the user out again, and a client that refreshes a token it
logged out ends no other session. Every refresh token and access token carries the user's session generation
(`users.session_generation`) from when it was issued; signing out moves the generation on, and from then
a token of an older generation is refused: a refresh token no longer refreshes, and an access token is
refused on the next request, not when it expires. This holds for a token issued while the reset was
running, and for a login with the old password that raced it: tokens are issued only under a lock on the
user row, and login first checks that the row still has the password it verified. No clock decides, so
app hosts whose clocks disagree change nothing. Every live refresh token is also revoked, as cleanup.

**Upgrading an older project.** A project made before these columns existed gets them from `panther migration:create`: three nullable
columns, `users.session_generation`, `refresh_tokens.generation` and `refresh_tokens.revoked_reason`. Run
the migration before deploying the new code: without the columns, Refresh and Logout fail. Existing rows
keep NULL: a NULL generation counts as generation 0, and a revoked token whose `revoked_reason` is NULL
(rotated before the upgrade) counts as rotated, so presenting it again in the current generation signs the
user out, at most once. Access tokens issued before the upgrade carry no generation and are refused:
clients refresh.

What a sign-out does **not** end:

- **API keys.** They are not tied to a user's sessions, so a reset leaves them working. To end one,
  revoke it with `POST /api/auth/api-keys/revoke`, or replace it with `POST /api/auth/api-keys/rotate`:
  see [Manage API keys and roles](../how-to/api-keys-and-roles.md#revoke-or-rotate-an-api-key).
- **Queued jobs.** A job runs as the actor that queued it, looked up again before each run: it still runs
  after a sign-out, as long as the user exists, is active (and, with `organizations`, is still a member).
  To stop a user's jobs, deactivate the account (`users.is_active = false`) or remove the membership.

### Password reset

With `mail` on, `POST /api/auth/password-reset/request` mails a one-hour reset token and
always answers `{"ok": true}`, known account or not: the answer's body is identical either way, but
its timing is not. For a known address the request writes the token and hands the mail over before
it answers; with `jobs` off it waits on the provider too, so a slow response can tell a known address
from an unknown one. With `jobs` on, handing over is one Redis write. An account saved with an address the mail module
cannot send to (one it would now refuse at registration) still signs in but cannot reset its password
by mail; an admin can change the address.

`POST /api/auth/password-reset/confirm` takes `{"token": "...", "password": "..."}`, sets the new
password and signs the account out of every session. A used, expired or unknown token is
`validation_error`, "Invalid or expired reset token". Every address Bast accepts can be mailed: the
`Email` input type that registration and invitations use applies the same rule as [mail](mail.md).

### Email addresses

An email is trimmed and lower-cased, then checked by the same rule `mail` uses for every recipient. It
must be a bare address (`ada@example.com`, never `Ada <ada@example.com>`) and at most 320 characters.
Registering an address that exists is refused (`An account with this email already exists`), which
tells a caller the account exists. Bast has no rate limiting; put one in front of the app
([reverse proxy](../deployment/reverse-proxy.md)).

## Security considerations

- **Keep `APP_KEY` secret and at least 32 bytes.** It signs access tokens and queued jobs, signs
  local storage links, and encrypts queued mail. Anyone who has it can forge an access token for any
  user. Rotating it refuses every access token (clients refresh: refresh tokens are random strings
  kept in the database, not signed with the key), invalidates queued jobs and queued mail, and ends
  every outstanding local storage link; see
  [Signed jobs, and rotating `APP_KEY`](jobs.md#signed-jobs-and-rotating-app_key).
- **Passwords:** at least 12 characters and at most 1024, argon2-hashed. Login verifies a hash even for
  an unknown address, so timing does not tell whether an account exists.
- **Refresh-token theft is detected**: presenting a rotated token again signs the user out everywhere.
- **No rate limiting, no lockout, no CAPTCHA.** Brute-force protection belongs in front of the app.
- **No email verification.** Registration does not check the address belongs to the registrant.
- **Sessions are tokens, not cookies.** There is no session cookie and so no CSRF surface; the client
  holds the tokens. Bast does not sign people in through Google, GitHub or SAML (single sign-on).
- **Registering reveals whether an address exists** (the duplicate-address refusal above).
- **Access tokens cannot be revoked one by one**; they die when they expire or when the user's
  session generation moves on.

## Limitations

- No federated login (sign in with Google, GitHub or SAML), magic links, two-factor authentication or email verification.
- API keys do not expire and do not record when they were last used (`last_used_at` stays null);
  revoke or rotate them by hand (above).
- Roles are plain names. Bast knows `owner` and `admin` (the managing roles); anything else (like the
  shop's `manager` and `clerk`) means whatever your policies say.
- One role per membership with `organizations`; app-wide roles are a set without it.
- Accounts cannot be deleted through the API, only deactivated (`users.is_active = false`).

## Common errors

| Message | Where | Cause and fix |
|---|---|---|
| `APP_KEY is not set: it signs access tokens (set it in the environment or .env)` | start-up | `auth` is on without a key: `panther generate:key` |
| `APP_KEY must be at least 32 bytes long` | start-up | use a longer key |
| `'auth' needs 'database': add it to features in config/app.py` | start-up | add `database` before `auth` is useful |
| `'auth' needs: pip install 'Bast[auth]'` | start-up | install the extra |
| `401 unauthenticated`: `Invalid email or password` | login | wrong address or password (or an inactive account) |
| `401 unauthenticated`: `Invalid or expired refresh token` | refresh | the token was used, logged out, expired, or from before a sign-out; sign in again |
| `422 validation_error` with `String should have at least 12 characters` under `password` | register, reset | the password is too short |
| `An account with this email already exists` | register | the address is registered |
| `Only an owner can grant the owner role` | assign role, invite, API key | an admin tried to grant `owner` |
| `Invalid or expired reset token` | reset password | a token that is used, expired (one hour) or unknown |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `APP_KEY` | none | signing key, at least 32 bytes. Required by `auth` |
| `ACCESS_TOKEN_TTL` | `900` | seconds an access token lives |
| `REFRESH_TOKEN_TTL` | `2592000` | seconds a refresh token lives (thirty days) |

## Related

- Reference: [`bast.auth`](../reference/auth.md), [settings](../reference/settings.md),
  [errors](../reference/errors.md).
- Guides: [manage API keys and roles](../how-to/api-keys-and-roles.md),
  [protect an action](../how-to/protect-an-action.md),
  [send an email](../how-to/send-email.md), [test auth and tenancy](../testing/auth-and-tenancy.md).
- Concepts: [policies](../policies.md),
  [authentication and policies](../architecture/auth-and-policies.md),
  [organizations](organizations.md), [personal MCP tokens](mcp-tokens.md) (with `mcp`),
  [OAuth sign-in for MCP clients](mcp-oauth.md) (with `oauth`).
