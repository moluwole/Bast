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
pip install "Bast[sqlite,auth]==2.0.0a1" # `auth` brings PyJWT and argon2
panther generate:key                    # writes APP_KEY into .env
panther migration:create -m "auth" && panther migration:run
```

Needs: `database`; `APP_KEY` of at least 32 bytes (it signs access tokens; `panther generate:key`
writes one); `pip install "Bast[auth]"`. `ACCESS_TOKEN_TTL` (default 900 seconds) and
`REFRESH_TOKEN_TTL` (default 2592000, thirty days) are the token lifetimes.

Outside `APP_ENV=local` and `APP_ENV=test`, an `auth` app must also turn on email verification, the
[lockout](#lockout) and a cap on how long a sign-in lasts, or name each one it leaves off: see
[In production: the sign-in protections](#in-production-the-sign-in-protections).

### In production: the sign-in protections

Three protections are off by default, and each one fails open: with `EMAIL_VERIFICATION=off` an account is stored
with no verification date, which counts as verified for good, even after verification is turned on later;
with `LOGIN_LOCKOUT_ATTEMPTS=0` nothing stops password guessing per account; with `SESSION_MAX_AGE` unset a
client that keeps refreshing stays signed in forever. So, outside the local and test environments, an app with
`auth` refuses to start (a `ConfigurationError` that names every setting left off, and what each one guards)
until each one that guards something the app serves is on:

```sh
EMAIL_VERIFICATION=required   # or optional; needs the mail feature
LOGIN_LOCKOUT_ATTEMPTS=10     # needs the rate_limits feature
SESSION_MAX_AGE=2592000       # 30 days
```

Each protection is required only while Bast serves something it guards:

| Protection | Required while the app serves |
|---|---|
| `EMAIL_VERIFICATION` | `register` |
| `LOGIN_LOCKOUT_ATTEMPTS` | anything of Bast's that checks a password: `login`, `change_password`, `change_email`, `accept_invitation`, or the [views](views.md) sign-in form |
| `SESSION_MAX_AGE` | `refresh`, with `login` or `register` (the token sign-ins it keeps alive) |

So an app that signs people in another way and switches those actions off ([`auth_actions`](#turning-built-in-actions-off),
`organization_actions`) needs none of them: say one with its own `login` for an identity provider and accounts an
admin creates, `auth_actions={"login": False, "register": False, "change_password": False, "change_email": False}`.
An action whose class is or inherits a built-in (an override with `override=True`, or a plain subclass under a name
of its own) runs Bast's code, so it counts as that built-in served. An action of the app's own under a built-in's
name, with Bast's switched off, is not Bast's: if it checks a password, its protections are
the app's to keep (call `check_password`, which counts against the lockout, and keep `LOGIN_LOCKOUT_ATTEMPTS`
on). A protection that guards nothing the app serves is neither required nor logged.

`APP_ENV` says where the app runs. Only `local` and `test` skip the check; anything else (`production`,
`staging`, ...) is held to it, and **unset it is `production`**, so a deployment that never set it is checked.
`panther new` writes `APP_ENV=local` into the project's `.env` (not into `.env.example`), and the
[testing plugin](../testing/index.md) builds its settings with `APP_ENV=test`. Do not deploy with either.

To leave a protection off on purpose, name its setting in `AUTH_PROTECTIONS_OFF` (comma-separated). An unknown
name is refused, and start-up logs a warning (logger `bast.auth`) for each protection that is off this way and
guards something the app serves:

```sh
AUTH_PROTECTIONS_OFF=EMAIL_VERIFICATION   # say an admin creates every account and vouches for its address
```

The names are `EMAIL_VERIFICATION`, `LOGIN_LOCKOUT_ATTEMPTS` and `SESSION_MAX_AGE`. `EMAIL_VERIFICATION=optional`
counts as on. The cookie sign-in's own lifetime (`SESSION_ABSOLUTE_TIMEOUT`) is not part of the check, and
`REMEMBER_SESSION_MAX_AGE` falls back to `SESSION_MAX_AGE`.

## A basic example

Register, then sign in. Without `organizations` registering takes `email`, `password` and `name`; with
it, also `organization_name` (see [organizations](organizations.md)), unless
[`REGISTER_ORGANIZATION=off`](#sign-up-without-an-organization). The password must meet the
[password policy](#password-policy): by default, at least 12 characters. The examples below are the shop's, which has `organizations` on, and were run against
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
      login(email: "ada@example.com", password: "correct-horse-battery") {
        accessToken
        refreshToken
      }
    }
    # {"data": {"login": {"accessToken": "eyJ...", "refreshToken": "..."}}}
    ```

    What each action answers, field by field, is in
    [what the built-in actions answer](../how-to/rest-and-graphql.md#what-the-built-in-actions-answer).

Send the access token on every later request:

```sh
curl -s localhost:8000/api/customers -H "Authorization: Bearer $ACCESS_TOKEN" -H "X-Organization: 1"
```

A wrong password is `401 unauthenticated` with the message `Invalid email or password`, the same for an
unknown address.

An access token that was valid and has expired is `401 session_expired` ("Your session has expired; sign in
again"), so a client can tell "sign in again" from "never signed in". `CredentialExpired` is an
`Unauthenticated`, so anything that catches that catches it too. A token that is wrong in any other way, or
whose `exp` is not a finite number, stays `unauthenticated` ("Invalid or expired access token"). Expiry is
checked before the account: an expired token of a signed-out or deactivated account is `session_expired` too.
A token whose session was signed out (its generation moved) but has not expired is `unauthenticated`. Refresh
tokens are unchanged: a bad or expired one is `unauthenticated`.

## How it works

- **Access tokens** are signed JWTs (HS256, signed with `APP_KEY`), valid for `ACCESS_TOKEN_TTL`
  seconds. They carry the user's id, session generation and the sign-in's session id. Send them as
  `Authorization: Bearer <token>`. A JWT is signed, not encrypted, so anyone holding one can read it: with
  [public ids](#access-tokens-and-public-ids) the id it carries is the user's public id, never the primary key.
- **Refresh tokens** are random opaque strings, valid for `REFRESH_TOKEN_TTL` seconds. Only their
  SHA-256 hash is stored. `POST /api/auth/refresh` with `{"refresh_token": "..."}` exchanges one for a
  new pair and revokes the old one: each token works once. A sign-in can also be capped as a whole
  ([remember me and sign-in length](#remember-me-and-sign-in-length)).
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
  | logout | `POST /api/auth/logout` (ends that sign-in: its refresh token and its access tokens, [at once](#logging-out-ends-that-sign-in); always answers `{"ok": true}`) | public |
  | request password reset | `POST /api/auth/password-reset/request` (needs `mail`) | public |
  | reset password | `POST /api/auth/password-reset/confirm` (needs `mail`) | public |
  | resend verification | `POST /api/auth/email-verification/resend` (needs `mail`) | public |
  | confirm email | `POST /api/auth/email-verification/confirm` (needs `mail`) | public |
  | change email | `POST /api/auth/email/change` (needs `mail`) | `authenticated`, and only a signed-in user |
  | create API key | `POST /api/auth/api-keys` | `api_keys.create`: owner or admin |
  | list API keys | `POST /api/auth/api-keys/list` | `api_keys.manage`: owner or admin |
  | revoke API key | `POST /api/auth/api-keys/revoke` (`{"id": 2}`, answers `{"ok": true}`) | `api_keys.manage`: owner or admin |
  | rotate API key | `POST /api/auth/api-keys/rotate` (`{"id": 1}`; a new key with a new id, the old one refused) | `api_keys.manage`: owner or admin |
  | assign role | `POST /api/auth/roles` (only without `organizations`) | `roles.assign`: owner or admin |

  "Owner or admin" is the default: an app can [open these policies to its own roles](../policies.md#replacing-basts-own-policies), and `roles.grant` then
  says which roles they may give (by default, only one they hold).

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

Logging out, signing out everywhere and resetting the password **do not disconnect OAuth clients**, as with personal MCP
tokens: a person disconnects them with the connection actions (`POST /api/oauth/connections/list` and
`.../disconnect`), and should do so after a suspected compromise. Deactivating a person (`users.is_active =
false`) makes their connections refuse every call and refresh until they are reactivated; soft-deleting them, or
removing them from an organization, deletes the connections. See
[OAuth sign-in for MCP clients](mcp-oauth.md#what-a-connection-can-do).

### Access tokens and public ids

With public ids on the User model (`public_ids = "uid"` in `config/app.py`, or `Bast(public_ids=...)`), an access
token names the user by their public id: its `sub` is the `uid`, and an extra claim, `sk: "public"`, says so. The
token holds no primary key, so a client holding it cannot read one. Without public ids, `sub` is the primary key, as before.

- **Tokens issued before you turn public ids on are refused** as `401 unauthenticated` ("Invalid or expired
  access token") on every door, never as `session_expired`. A refresh token is not a JWT and keeps working, so
  clients refresh and get a token of the new kind. Turning public ids off refuses the public-id tokens the same way.
- **Issuing your own.** `issue_access_token(access_subject(user), generation=user.session_generation or 0)`.
  `access_subject(user)` is the public id when the app has one, else the primary key. Passing the other kind to
  `issue_access_token` is a `ConfigurationError`, and so is a user whose public id is not set: Bast never falls
  back to the primary key.
- **Reading one.** `decode_access_token(token)` and `decode_access_claims(token)` return the token's subject,
  typed `int | UUID | str`: the public id (a `UUID`, or the text of a string public id) with public ids, else
  the primary key. They check the token alone. To find who is calling, resolve the caller
  (`resolve_request`), which reads the account in the same one query and gives the actor its primary key.
- **Your own caller steps.** A step after `auth` may be handed a caller pending its account check. With public
  ids that caller's `actor.id` is None until the check: key anything you read before it on
  `caller.pending_user_id`, which holds the token's subject.

### Logging out ends that sign-in

Every sign-in (a `login` or a `register`) has a session id: a random 22-character string, stored with its refresh
token (`refresh_tokens.session_id`) and carried by its access tokens as the `sid` claim. A `refresh` keeps it, so a
sign-in has one session id however often it rotates.

- **`logout` ends the access token at once.** It revokes the refresh token, and the next request with any access
  token of that sign-in is `401 unauthenticated` ("Invalid or expired access token") on every door: REST, GraphQL,
  MCP and the WebSocket. An open realtime connection of that sign-in closes at once (`4441`). The user's other
  sign-ins (other devices) keep working. To end them all, use `sign_out_everywhere`.
- **Still one query.** The account check reads the session's refresh token in the same query as the account (and,
  with `organizations`, the membership), through the `(user_id, session_id)` index.
- **What ends a session.** Only having no unrevoked refresh token left: a `logout`, or a sign-out everywhere (a
  password reset or change, reuse detection). A refresh token that merely expired, or reached its
  [sign-in cap](#remember-me-and-sign-in-length), does not end its access tokens early: they end at their own expiry,
  at most `ACCESS_TOKEN_TTL` later.
- **`logout` always answers `{"ok": true}`.** An unknown, already revoked or rotated refresh token changes nothing:
  logging out a rotated token does not end the session it was rotated into. So a client logs out with its latest
  refresh token; tabs sharing one sign-in share its newest refresh token.
- **A token without `sid` has no session to end.** Access tokens issued before this release, and those you issue
  yourself with `issue_access_token` without `session=`, are accepted as before, but no `logout` ends them: they
  live until they expire (`ACCESS_TOKEN_TTL`), or until the user is signed out everywhere. A refresh token from
  before this release starts a session at its next rotation, and the tokens issued from then on have one.
- **Issuing your own.** `issue_access_token(subject, generation=..., session=...)` takes the sign-in's session id
  (`RefreshToken.session_id`). Passing a value that is not one is a `ConfigurationError`.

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

With the [`realtime` feature](realtime.md), signing out everywhere, changing the password and revoking or
rotating an API key also close that caller's open WebSocket connections at once, in every process, with close
code `4441`.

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
its timing differs a little. For a known address the request writes the token and hands the mail over
before it answers, but it does not wait on the provider: with `jobs` on, handing over is one Redis write,
and with `jobs` off the mail is delivered in a background task after the answer. Two exceptions: the
memory and console mailers deliver before the answer (they wait on nothing), and once 256 deliveries are
already running in one process (a slow or hung provider, a flood of requests) a delivery waits inside its
request again, and its timing shows. Turn on `rate_limits` to make that flood costly. An account saved with an address the mail module
cannot send to (one it would now refuse at registration) still signs in but cannot reset its password
by mail; an admin can change the address.

`POST /api/auth/password-reset/confirm` takes `{"token": "...", "password": "..."}`, sets the new
password and signs the account out of every session. A used, expired or unknown token is
`validation_error`, "Invalid or expired reset token". Every address Bast accepts can be mailed: the
`Email` input type that registration and invitations use applies the same rule as [mail](mail.md).

### Email verification

Email verification proves that a user owns the address on their account. It needs `auth` and `mail`,
and it is off until you set `EMAIL_VERIFICATION`:

| `EMAIL_VERIFICATION` | What it does |
|---|---|
| `off` (the default) | Nothing changes. Registration works as before. |
| `optional` | Registration stores the account as unverified and mails a link. The user still gets tokens and can sign in. |
| `required` | The same, but registration returns no tokens, and an unverified user cannot sign in. |

Setting it to anything but `off` without the `mail` feature is refused at start-up.

```sh
EMAIL_VERIFICATION=required
EMAIL_VERIFICATION_URL=https://app.example.com/verify#token={token}
```

`EMAIL_VERIFICATION_URL` is the link the mail carries. It must contain `{token}` exactly once; Bast puts
the token there. It must be an absolute `https` URL; plain `http` is allowed only to `localhost`,
`127.0.0.1` or `[::1]`, for local development. Anything else (a relative path, another scheme) is refused
at start-up. An empty value counts as unset. When it is unset, the mail carries the bare token and your
client takes it from there. A token is single-use and valid for `EMAIL_VERIFICATION_TTL` seconds
(default `86400`, a day; at least `60`).

Put the token in the fragment (`#token=...`), as above, and have the page POST it only after the user
clicks a button. Mail scanners open links to check them; a page that confirms on load would confirm on the
user's behalf. A fragment is also never sent to a server, so the token stays out of access logs.

The token is 256 random bits. Only its sha256 hash is stored, and confirming finds the row by a
unique-index lookup on that hash, so no secret is compared byte by byte and timing reveals nothing about
it. Password reset tokens work the same way.

**Registering.** Under `optional` the answer is the usual token pair. Under `required` it is
`{"ok": true, "verification": "sent"}` (with `organizations`, also the `organization_id`), and no tokens:

```sh
curl -s localhost:8000/api/auth/register -H 'content-type: application/json' \
  -d '{"email": "ada@example.com", "password": "correct-horse-battery", "name": "Ada", "organization_name": "Acme"}'
# {"ok": true, "verification": "sent", "organization_id": 1}
```

**Confirming.** The client sends the token from the link to `POST /api/auth/email-verification/confirm`.
It answers `{"ok": true}`. It never signs the caller in: a forwarded mail must not turn into a session.
The user then signs in.

```sh
curl -s localhost:8000/api/auth/email-verification/confirm -H 'content-type: application/json' \
  -d '{"token": "..."}'
# {"ok": true}
```

An unknown, used or expired token, or one whose account is gone or disabled, is `validation_error`,
"Invalid or expired verification token". A link mailed before you switched verification off still
confirms.

Confirming a registration also **signs the user out everywhere** and mails a confirmation. The mail says
that if they did not create the account, someone else registered their address, and they should reset
the password. See [Security considerations](#security-considerations).

**Resending.** `POST /api/auth/email-verification/resend` takes `{"email": "..."}` and always answers
`{"ok": true}` for any string up to 320 characters: for an unknown address, an inactive account, an
already verified one, a malformed address, or a mail that could not be sent. A longer value, or one that
is not a string, is a `422 validation_error`, the same whatever the address. Only an active, unverified account is mailed, at its stored
address, and its earlier links stop working. With `EMAIL_VERIFICATION=off` it sends nothing. As with
[password reset](#password-reset), the body is the same either way and the answer does not wait on
the mail provider (with the same two exceptions); a mailed answer still writes a row first.

**Signing in under `required`.** Login refuses an unverified user with `403 forbidden`, "Email address
not verified", and only after the password was correct, so a wrong password never reveals that the
account is unverified. Refresh refuses an unverified user as an invalid refresh token. Access tokens are
not checked again on each request. When you switch from `optional` to `required`, tokens already issued
keep working for at most `ACCESS_TOKEN_TTL` seconds. API keys are not tied to a user's verification: a
key an unverified owner created under `optional` keeps working after the switch, and so does a
[personal MCP token](mcp-tokens.md) an unverified user created. Revoke such keys and
tokens, if that matters to you.

**Switching back to `off`.** Accounts registered unverified stay unverified (`false`). With
`EMAIL_VERIFICATION=off` they can sign in, but resend sends nothing, so they cannot get a new link. A
link mailed earlier still confirms. They still fail the `"email.verified"` policy; set
`users.email_verified` yourself if you want them to pass.

**Changing the address.** A signed-in user sends their current password and the new address:

```sh
curl -s localhost:8000/api/auth/email/change -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H 'content-type: application/json' -d '{"password": "correct-horse-battery", "new_email": "ada@new.example.com"}'
# {"ok": true}
```

The link goes to the **new** address, and the account keeps its old address until it is confirmed. The
**current** address gets a notice, "Someone asked to change your email address", which says to reset the
password now if it was not them. It never names the new address. A password reset cancels the request;
so does any sign-out everywhere (refresh-token theft detected, a confirmed link), after which the change
link is refused as "Invalid or expired verification token". Only
a signed-in user can do this: an API key or system actor is refused. A wrong password is `422`,
"Incorrect password"; the account's own address is refused as "This is already the account's email". An
address another account holds answers `{"ok": true}` and sends no mail. Only the newest change link
works. Confirming it (with the same confirm endpoint):

- sets the new address, marked verified;
- signs the user out everywhere;
- voids every unused password reset link, since they went to the old address;
- mails a notice to the **old** address that says the address was changed and to contact the app's
  support if that was not them. It does not say to reset the password, because a reset would now go to
  the new address.

If another account took the address in the meantime, confirming is refused ("An account with this email
already exists") and nothing changes.

**Who counts as verified.** Under `optional` or `required`, only Register stores an unverified account.
A NULL `users.email_verified` means "not subject to verification" and counts as verified. That covers
accounts from before you turned this on, accounts registered while `EMAIL_VERIFICATION` was `off`, and
users made by seeds or scripts. Only an explicit `false` is unverified.

**Invitations.** Accepting an [invitation](organizations.md#invitations) proves the address, because
the token was mailed there. A new account made that way is stored verified. An existing account is left
as it is: the invitation proves who reads the mailbox, not who set the account's password. So to accept
for an existing account, the caller must also be signed in as it or send its password. Someone else
may have registered the address first; the mailbox owner takes such an account over with a password reset
(under `required`, they also resend the verification link and confirm it before they can sign in), then accepts.

**The `email.verified` policy.** Use the built-in policy `"email.verified"` to guard an action behind a
verified address, for example under `optional`:

```python
class ExportData(Action):
    policy = "email.verified"
```

It calls `bast.auth.is_verified(actor)`. A user whose email counts as verified passes. A system actor
passes. An API key, the anonymous actor, and an inactive or
[soft-deleted](../how-to/soft-delete-and-stamps.md#the-built-in-models) user are denied.

**Upgrading.** The feature adds a nullable column, `users.email_verified`, and a table,
`email_verifications` (each link's address, purpose, token hash, the session generation it was made in,
expiry and use). Run `panther migration:create` and `panther migration:run` **before** deploying
the new code. Nothing changes for anyone until you set `EMAIL_VERIFICATION`. See the
[upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).

### Password policy

Every built-in action that sets a password checks it against the app's password policy: register,
reset password, change password, and accepting an invitation as a new account. The policy is a list of
rules given to the app. Without one it is `[MinimumLength(12)]`, today's rule. The app needs the `auth`
feature (in `config/app.py`, as above); without it, `password_policy` is refused at start-up:

```python title="app.py"
from bast import Bast
from bast.auth import CommonPassword, MaximumLength, MinimumLength, NumericPassword, UserAttributeSimilarity
from bast.errors import FieldError


def has_a_digit(password: str, user: object | None) -> FieldError | None:
    return None if any(c.isdigit() for c in password) else {"code": "password_no_digit", "message": "Must contain a digit"}


app = Bast(
    password_policy=[
        MinimumLength(8),
        MaximumLength(128),
        UserAttributeSimilarity(),  # ("email", "name"), 0.7
        CommonPassword(),
        NumericPassword(),
        has_a_digit,
    ]
)
```

The built-in rules port Django's, with Django's defaults. Each refusal carries Bast's code:

| Rule | Refuses | Code |
|---|---|---|
| `MinimumLength(min_length=12)` | fewer than `min_length` characters | `password_too_short` |
| `MaximumLength(max_length)` | more than `max_length` characters (at most 1024, the bound every door keeps) | `password_too_long` |
| `UserAttributeSimilarity(attributes=("email", "name"), max_similarity=0.7)` | a password too close to an attribute of the user, or to a part of one (`lovelace` in `ada.lovelace@example.com`) | `password_too_similar` |
| `CommonPassword(path=None)` | a password in Django's list of 19,640 common ones (shipped with Bast), or in your own file (gzipped or plain, one lower-case password a line), compared lower-cased and stripped | `password_too_common` |
| `NumericPassword()` | a password of digits only | `password_entirely_numeric` |

A rule of your own is any callable `rule(password, user)` that returns, when the password fails, an entry
(`{"code": ..., "message": ...}`, a `bast.errors.FieldError`) or a bare message (code `invalid`), and `None`
when it passes; an `async def` rule is awaited, so one can ask a breached-password service.
`user` is the account (reset, change), or an unsaved `User` holding the email and name given (register,
accepting an invitation); read it with `getattr`. Every rule runs, and a refusal lists every failure in
order:

```json
{"error": {"code": "validation_error", "message": "The password does not meet the password policy",
  "details": {"password": [{"code": "password_too_short", "message": "Must be at least 8 characters"},
                           {"code": "password_no_digit", "message": "Must contain a digit"}]}}}
```

Change password names `new_password` instead. An empty password, or one over 1024 characters, is
refused before the policy runs, with the usual input-validation list (`string_too_short`,
`string_too_long`). The policy runs before anything is written or spent: a refused reset leaves its token
usable, and a refused change is checked before the current password, so it is never a password guess. A
rule that raises, or returns anything but a message, an entry or `None`, is a bug in the app and answers `500`; a
class given instead of an instance (`MinimumLength`, not `MinimumLength(12)`) is refused at start-up.
`password_policy=[]` is a policy of no rules (any password from 1 to 1024 characters), not the default.

**Control characters are always refused.** Before any rule, and whatever the policy (even
`password_policy=[]`), a new password holding a control character (NUL, a tab, a newline, DEL, a C1 control:
Unicode category `Cc`) or a lone surrogate (`Cs`) is refused with one entry, and no rule sees it:

```json
{"error": {"code": "validation_error", "message": "The password does not meet the password policy",
  "details": {"password": [{"code": "password_invalid_character", "message": "Must not contain control characters"}]}}}
```

Every other character is left to the policy: spaces, emoji, zero-width and private-use characters are accepted,
and a password is never normalised. A lone surrogate rarely gets this far: a network door refuses a body holding
one as it would any malformed text (REST, MCP and the realtime door as not valid JSON, GraphQL as a syntax error
or input that is not text), and an action's input refuses it as `string_unicode`; the entry above is what
`check_new_password` answers when your own code passes one. An account whose password was set with a control
character before this check keeps it: sign-in, the current password of change password and change email, and an
invitation's proof still accept it, so the user signs in and is refused only when they set a new one.

Reset password checks the password while it holds a row lock on the token, so keep an async rule quick and give its
network call a timeout of its own: a slow breached-password service holds that lock, and a database connection, until
it answers. Accepting an invitation checks it before it locks anything, but still holds a connection.

A rule should only read. What it writes through the current context is saved or undone with the action that checks the
password, with two limits when that is accepting an invitation:

- On MySQL and MariaDB, a rule that writes or locks rows makes the rest of the accept read other rows as they were when
  the accept began. The invitation, the organization and an existing account are always read as they are now. If someone
  registers the invited address meanwhile, the accept is refused with the general "conflicts with existing data" error
  instead of `proof_required`.
- A write Bast cannot see, such as a `SELECT` of a database function that writes, is undone even when the accept
  succeeds. So is a setting such a function makes for the transaction only, such as the tenant that a PostgreSQL
  row-security policy reads: do not set that in a rule.

Your own actions that set a password call the same check: `await check_new_password(password, user)` (from
`bast.auth`; pass `field="..."` to name another input).

### Email addresses

A new address (registering, inviting, changing the address with `ChangeEmail`) is trimmed and
lower-cased, then must pass the app's address policy and the mail check: the sync rules, then the mail check, then
the async rules (see "When a rule is answered" below).

**The address policy** is a list of rules, `Bast(email_policy=[...])`. Without one it is `[DefaultAddress()]`,
Bast's default rule (`bast.validation.clean_email`): an ASCII local part, and a domain that is `localhost`, a
hostname whose last label is two or more letters or `xn--` punycode, or an IP literal. An international domain
(`ada@bücher.de`) is kept as given, lower-cased, never converted to punycode. The look-alikes `ſam@x.com` and
`ıd@x.com` are refused: the local part must be ASCII once lower-cased. It refuses `a@intranet`, `a@x.c0`,
`a@exa_mple.com` and `josé@example.com`.

**The mail check** always runs, whatever the policy: a bare address (`ada@example.com`, never
`Ada <ada@example.com>`), with no quoted local part (`"a b"@x.com`) and no IP literal
(`a@[127.0.0.1]`), so every account can be mailed. At most 320 characters. An app cannot turn it off, nor the
lower-casing.

A rule is a function `rule(address) -> message | None`, or an `async def` one. It gets the address trimmed and
lower-cased, and returns the field's message when it refuses it ("Must be ..."), None when it accepts it. A rule
never changes the address: what it gets is what is stored. It gets whatever the client typed, so a rule placed
before `DefaultAddress()`, or in a list without it, may get text with no `@` at all: check the shape before you
split it, or put `DefaultAddress()` first. Without `DefaultAddress()`, an address may hold any character the mail
check allows, invisible ones (U+200B) included: refuse those in a rule if your app shows addresses to other users.

```python title="app.py"
from bast import Bast
from bast.auth import DefaultAddress


def company_only(address: str) -> str | None:
    return None if address.endswith("@example.com") else "Must be an example.com address"


# Bast's default rule, and more. An intranet app gives `email_policy=[]` instead.
app = Bast(email_policy=[DefaultAddress(), company_only])
```

`[]` leaves only the mail check: an intranet or on-premises app accepts single-label domains (`a@intranet`), and
internationalised local parts (`josé@example.com`). Mailing a non-ASCII local part needs a mail server that
supports SMTPUTF8.

**When a rule is answered.** The rules run in list order, and the first refusal is the answer (`422`, on `email`, or
`new_email` for `ChangeEmail`). Its entry's code is `not_an_email` for Bast's default rule and the mail check, and
`invalid` for your rule's message: `{"email": [{"code": "invalid", "message": "Must be an example.com address"}]}`.

- A sync rule (the default included) runs with the other inputs, so its refusal comes in the same `422` as theirs:
  a bad address and a short password are answered together.
- An `async def` rule (a DNS lookup, a table of allowed domains, a disposable-address service) runs in the action,
  once every input and every sync rule has passed:
    - at `Register`, before the password policy and the address-taken check;
    - at `InviteMember`, after the role check and before the organization row is locked, so a lookup never runs
      while that lock is held;
    - at `ChangeEmail`, after the current password is checked.

  Give its network call a timeout of its own.

A rule that raises, or returns anything but a non-empty message or None, is a bug in the app and fails the action
(a sync rule's exception as a `RuntimeError` naming the rule, never its text); so does a sync rule that returns an
awaitable (make it `async def`). `Bast(email_policy=...)` needs the `auth` feature, and
each rule must be a callable instance (`DefaultAddress()`, never `DefaultAddress`), else `ConfigurationError`.

Your own actions that take a new address call the same check: `email = await check_new_email(address)` (from
`bast.auth`; pass `field="..."` to name another input). It runs the sync rules, then the mail check, then the async
rules, as the built-in actions do, and returns the address trimmed and lower-cased.

The policy is checked where an address is given: an invitation made before the policy changed is still accepted
(`AcceptInvitation` takes the invited address as it is). With a policy that accepts non-ASCII local parts, Bast does
not normalise Unicode: `josé@example.com` typed with a combining accent is a different address from the precomposed
one, so normalise in a rule if your users may type both (refuse what `unicodedata.normalize("NFC", address)` changes).

An address already on an account is checked by the mail check alone wherever it is typed again (signing
in, requesting a password reset or a new verification link), never by the policy, so an account saved before
(`a@intranet`, or under another policy) keeps signing in and getting reset mail.

The database holds every account's address lower-case too: the `users` table's check `ck_users_email_lower` (`email = lower(email)`)
refuses a row saved directly or written by SQL whose email is not: `save()` raises `InvalidInput` (its
`.database.constraint` is `ck_users_email_lower` where the driver names it), and SQL the database's `IntegrityError`.
Bast does not lower-case on save, so lower-case an address before you save a `User` yourself. The check uses the
database's own `lower()`: SQLite's folds ASCII letters only, and so does PostgreSQL's in a database whose `LC_CTYPE`
is `C`, so there it holds for ASCII letters only. Bast's doors lower-case the address in Python first, so the
check refuses one only where the database's `lower()` folds a character Python's left alone (another Unicode
version): `Register` and `ConfirmEmail` then answer `422` on `email`, `Must be an email address`, not that the
address is taken. MySQL and MariaDB raise a broken CHECK constraint as an `OperationalError`, not the unique key's
`IntegrityError`, so there the answer is `save()`'s own `422`, `This User conflicts with existing data or is missing
a required value`. On SQL Server, whose driver does not name the refused constraint, that refusal cannot be told from
the unique key's, and the answer is `An account with this email already exists`.
Registering an address that exists is refused (`An account with this email already exists`), which
tells a caller the account exists. With the [`rate_limits`](rate-limiting.md) feature on, registration is limited per address; without it, put a limiter
in front of the app ([reverse proxy](../deployment/reverse-proxy.md)).

### Extending sign-in

An app subclasses `Login` with `override=True` to accept a credential of its own beside the password. The override is
served as `login`, and the cookie sign-in (`views`) runs its hooks too.

```python title="myapp/signin.py"
import hmac

from bast import Context
from bast.auth import Login, LoginCredential, User, hash_token


class CodeLogin(Login, override=True):
    """Sign in with a password or the account's access code."""

    async def credentials(self, ctx: Context, user: User, password: str, password_ok: bool) -> LoginCredential | None:
        if password_ok:
            return LoginCredential.PASSWORD
        stored = user.access_code_hash  # an extension field: the sha256 of a long random code
        if stored is not None and hmac.compare_digest(hash_token(password), stored):
            return LoginCredential("access_code")
        return None

    async def confirm(self, ctx: Context, user: User, credential: LoginCredential) -> bool:
        return credential in (LoginCredential.PASSWORD, LoginCredential("access_code"))
```

| Hook | When | Default |
|---|---|---|
| `credentials(ctx, user, password, password_ok)` | after Bast's one argon2 verify, for an existing, active account | `PASSWORD` when the password verified, else None |
| `confirm(ctx, user, credential)` | on the locked user row | True for `PASSWORD`, else False |
| `admit(ctx, user, credential)` | after the credential is confirmed and after Bast's `EMAIL_VERIFICATION=required` rule | nothing |

- **One verify.** Bast always runs exactly one argon2 verify: against the account's hash, or a dummy for an unknown
  or inactive account, whose hooks never run. `credentials` gets the result: keep it to cheap, constant-time checks
  (`hmac.compare_digest` against a stored sha256), or the answer's timing tells an existing account from an unknown
  address.
- **One answer.** An unknown email, an inactive account, no credential, a credential `confirm` does not confirm,
  and an exception or a wrongly typed answer from either hook are all `Unauthenticated("Invalid email or password")`.
  Bast logs the hook's name and the exception's or the answer's type only, with no message or traceback: either
  may hold the password. `PASSWORD` holds only when the password verified and the locked row
  still has that hash, whatever the hooks return.
- **`admit`** may refuse with an answer of its own: it runs only after the credential was right. Bast's
  email-verification rule runs first and is not the hook's to skip.
- `Login` takes no `Extra`: sign-in input stays email and password.
- The override keeps the built-in's rate limits, and the sign-in form and the login API still spend one budget.
  `auth_actions={"login": False}` turns the override off with the built-in: the sign-in form then checks the
  password alone.

### Extending sign-up

An app whose sign-up asks for more than Bast's fields (accepting the terms, a referral code, a profile field), or
must write rows of its own for the new account or organization, subclasses `Register` (with `organizations`) or
`RegisterWithoutOrganizations` (without, or with [`REGISTER_ORGANIZATION=off`](#sign-up-without-an-organization))
with `override=True`. The override is served as `register`, under the built-in's path, GraphQL field and policy;
Bast's own `handle` still runs and calls the hooks at fixed points. It is registered when its module is imported,
as every override is (see [Extending the invitation flow](organizations.md#extending-the-invitation-flow) for the
rules all overrides share).

```python title="myapp/signup.py"
from datetime import UTC, datetime
from typing import Literal

from bast import Context, ExtraInput
from bast.auth import Register, User
from bast.organizations import Membership, Organization

from myapp.models import RolePermission  # a tenant model of your own


class ShopRegister(Register, override=True):
    """Sign up, accepting the terms, and open a new shop."""

    class Extra(ExtraInput):
        accept_terms: Literal[True]  # `acceptTerms` on GraphQL; false is a 422 on this field
        referral: str | None = None

    async def new_account(self, ctx: Context, user: User, extra: ExtraInput) -> None:
        user.terms_accepted_at = datetime.now(UTC)  # an extension field (see below): saved with the account

    async def created(
        self,
        scoped: Context | None,
        user: User,
        organization: Organization | None,
        membership: Membership | None,
        extra: ExtraInput,
    ) -> None:
        for role in ("owner", "clerk"):
            await RolePermission(role=role, module="sales", can_view=True).save()  # your tenant model: lands in the new organization
```

| Hook | When | Gets |
|---|---|---|
| `new_account` | after Bast's checks (the [password policy](#password-policy), the address not taken), before the account is saved | `ctx` (the public action's, in no organization), the unsaved `User` (`user.id` is None), `extra` |
| `created` | after Bast wrote the account and, for `Register`, the organization and its owner membership; before the verification mail is queued and the tokens are issued | `scoped`, the saved `User`, the `Organization`, the `Membership`, `extra` |

**One transaction.** Both hooks run inside the action's transaction. Any exception a hook raises rolls the whole
sign-up back: the account, the organization, the membership and every row the hook wrote. A refusal
(`InvalidInput`, `PolicyDenied`, `NotFound`, `Busy`) is answered as itself; any other exception is an internal
error. The verification mail is only queued inside the action and handed over when it commits,
so a rolled-back sign-up mails nothing. A hook can add refusals and writes; it cannot remove Bast's checks, which run
before it. So `new_account` must not change `user.email` or `user.password_hash`: Bast checked the address and the
password before the hook ran. Fields of your own on `users` are declared with `model_extensions` ([Your own fields
on users](#your-own-fields-on-users)).

**`scoped`.** `Register` is public and runs in no organization. `created` gets a child context in the new
organization, acting as the new user with the owner role, sharing the action's transaction: a tenant row saved
inside the hook (`await Row(...).save()`) lands in that organization, as in a tenant action. Its events, cache
invalidations and search changes go out with the action's commit, and the action's audit entry records the new
organization. No action can be run from inside it. For `RegisterWithoutOrganizations` there is no organization:
`scoped`, `organization` and `membership` are None, so write no tenant rows.

**`Extra`.** The override's `class Extra(ExtraInput)` fields join `register`'s input on every door that serves it
(REST, GraphQL, the test client), documented and validated before Bast's own; every hook gets them as one `Extra` in
`extra`. A field typed `Password` or `Token` is redacted from the audit log. The rules are the invitation
overrides' ([`Extra`](organizations.md#extending-the-invitation-flow)): no field the built-in already has
(`email`, `password`, `name`, and `organization_name` on `Register`), no aliases or validators.

**Testing.** The override is served by `bast.testing`'s `TestClient` (the `client` fixture) like any action:

```python title="tests/test_signup.py"
async def test_sign_up_needs_the_terms(client):
    sign_up = {"email": "ada@example.com", "password": "correct-horse-battery", "name": "Ada", "organization_name": "Acme"}
    refused = await client.rest.post("/api/auth/register", json={**sign_up, "accept_terms": False})
    assert refused.status_code == 422
    answered = await client.rest.post("/api/auth/register", json={**sign_up, "accept_terms": True})
    assert answered.status_code == 200
```

`auth_actions={"register": False}` turns the override off with the built-in. The built-in without an override runs
no hook.

### Sign-up without an organization

With `organizations` on, `register` creates an organization by default: it takes `organization_name` and makes the
new user its owner. An app whose onboarding creates the organization later (or adds people only by invitation) sets
`REGISTER_ORGANIZATION=off`: `register` is then `RegisterWithoutOrganizations`, served under the same name, REST
path and GraphQL field. It takes `email`, `password` and `name` only (an `organization_name` is refused as an
unknown field), creates no organization or membership, and answers without `organization_id`.

```sh title=".env"
REGISTER_ORGANIZATION=off
```

The new user belongs to no organization until one is made for them: accepting an [invitation](organizations.md)
adds them to one, or the app's own action creates one (Bast has no built-in action for that yet: ticket
17tnw2bvm1a). To extend this sign-up, override `RegisterWithoutOrganizations` (see [Extending
sign-up](#extending-sign-up)). With `organizations` on, an override of the class the setting does not serve (of
`Register` under `off`, of `RegisterWithoutOrganizations` under `required`) is refused at start-up with a
`ConfigurationError`, so its hooks and `Extra` are never dropped silently. The choice is made when the app is built,
from the app's settings. Without `organizations` the setting has no effect: sign-up is user-only already.

The setting takes `required` (the default) and `off`. A third value, where `organization_name` is optional and the
organization is made only when it is given, is left out until an app needs it; adding it later changes nothing for
apps on `required` or `off`.

### Your own fields on users

`User` is Bast's model, so you cannot subclass it, but you can add columns to the `users` table: declare them on
an abstract model and pass `Bast(model_extensions={User: AccountFields})`. Each field must be nullable or have a
default, because `register` and accepting an invitation create users without knowing your fields (an override's
`new_account` hook can set them: see [Extending sign-up](#extending-sign-up)). See
[Adding fields to Bast's own models](../orm/extending.md#add-fields-to-user).

### Turning built-in actions off

An app with its own sign-in rules (its own codes, its own lockout, its own password policy) keeps Bast's users,
sessions and token checks and serves its own `login`, `register` and the rest. It turns Bast's actions of those
names off with `auth_actions`, in `config/app.py` or as `Bast(auth_actions=...)`. The argument wins over the file.

```python title="config/app.py"
features = ["database", "auth"]

auth_actions = {
    "login": False,
    "register": False,
    "logout": False,
    "request_password_reset": False,
    "reset_password": False,
}
```

`auth_actions` takes:

- `True`, or nothing (the default): every built-in auth action is served, as before.
- `False`: none is.
- A dict of action names to `True` or `False`: the names set to `False` are off and the rest stay on.

A turned-off action is gone from every door at once: no REST route, no GraphQL field (nor its result type), no MCP
tool, no realtime call, and `app.specs` and the test client do not have it. `Bast.auth_actions_off` is the set of
names turned off. `auth_actions` needs the `auth` feature: without it, any value given is refused, `True` too.
Bast's organization actions (invitations and members) have their own switch, `organization_actions`: see
[turning built-in actions off](organizations.md#turning-built-in-actions-off). Turning `auth_actions` off does not touch them.

| Name | GraphQL field | REST (`POST /api` plus) |
|---|---|---|
| `register` (both `Register` and `RegisterWithoutOrganizations`) | `register` | `/auth/register` |
| `login` | `login` | `/auth/login` |
| `refresh` | `refresh` | `/auth/refresh` |
| `logout` | `logout` | `/auth/logout` |
| `request_password_reset` | `requestPasswordReset` | `/auth/password-reset/request` |
| `reset_password` | `resetPassword` | `/auth/password-reset/confirm` |
| `change_password` | `changePassword` | `/auth/change-password` |
| `sign_out_everywhere` | `signOutEverywhere` | `/auth/sign-out-everywhere` |
| `create_api_key` | `createApiKey` | `/auth/api-keys` |
| `list_api_keys` | `listApiKeys` | `/auth/api-keys/list` |
| `revoke_api_key` | `revokeApiKey` | `/auth/api-keys/revoke` |
| `rotate_api_key` | `rotateApiKey` | `/auth/api-keys/rotate` |
| `assign_role` | `assignRole` | `/auth/roles` |
| `confirm_email` | `confirmEmail` | `/auth/email-verification/confirm` |
| `request_email_verification` | `requestEmailVerification` | `/auth/email-verification/resend` |
| `change_email` | `changeEmail` | `/auth/email/change` |

**What stays.** The `User` model, refresh tokens and sessions, access-token and API-key verification (so
`authenticated` actions still work for the app's own tokens), the roles, and the actions of other features
(organizations, MCP tokens, the sign-in pages of `views`).

Two of those need care when you replace an action:

- **The `views` sign-in form keeps Bast's rules.** The cookie sign-in (`sign_in`) is not switchable. With `views`
  on, it still signs in anyone who gives a right email and password, checked by Bast's rules and not your
  `login`'s. If your `login` adds a lockout, a second factor or other checks of its own, the sign-in form gets
  around them: keep `views` off, or make sure nothing relies on its form.
- **Refresh tokens need a `refresh`.** Turning `refresh` off while Bast's `login` stays on leaves `login` issuing
  refresh tokens that nothing accepts, so sessions cannot be renewed. Turn `login` off too, or serve your own
  `refresh`.

**Serving your own under the same name.** An action of yours may take a built-in's name. It is accepted when your
module is imported, and served once Bast's is off:

```python title="myapp/auth.py"
from bast import Action, Context


class Login(Action):
    """Sign in with the app's own rules."""

    path = "/auth/login"
    policy = "public"

    async def handle(self, ctx: Context, email: str, password: str) -> dict:
        ...
```

While Bast's `login` is still on, both would be served, and the app does not start:

```text
Action 'login' (myapp.auth.Login) has the name of Bast's built-in 'login' action, which this app serves: turn Bast's off with auth_actions={'login': False} (Bast(auth_actions=...) or auth_actions in config/app.py), or give yours another name
```

The same goes for `register`, whatever path and GraphQL field yours has: an app without `organizations` serves
Bast's `register_without_organizations`, and that is Bast's `register` too. Turn it off with
`auth_actions={'register': False}`.

An action with another name but the same GraphQL field or REST path gets the usual clash error, with one more
sentence when the other side is a built-in you can turn off: `; Bast's login can be turned off with
auth_actions={'login': False}`.

**What start-up refuses.** Each of these is a `ConfigurationError` that names where the switch was given
(`Bast(auth_actions=...)`, or `config/app.py`):

- A bad value, a key that is not a string, a name that is not in the table (the message lists the names), or a
  value that is not `True` or `False` (`1` and `0` are refused too).
- `auth_actions` without the `auth` feature.
- `login` off with nothing else to sign anyone in. One of these is enough: an action of yours named `login`, a
  credential step of your own in `Bast(credential_steps=[...])`, or the `views` feature (its sign-in form). Turning
  `register` off alone is fine, as an invite-only app does.
- `reset_password` off while Bast's `request_password_reset` stays on, since its mail links to it. Turn
  `request_password_reset` off too, or serve your own `reset_password`.
- `confirm_email` off while `EMAIL_VERIFICATION` is not `off` and a Bast action that mails the link
  (`register`, `request_email_verification` or `change_email`) is still on. Turn those off too, serve your own
  `confirm_email`, or set `EMAIL_VERIFICATION=off`.

**Rate limits and audit.** Your action runs through the same pipeline as any other, so it is audited like one. It
also gets the built-in limits of the name it took, unless it declares its own `rate_limits` or
`config/rate_limits.py` has an entry for that name, so your `login` is not left unlimited by accident. If a
built-in limit counts by an input your action does not take (Bast's `login` counts by `input:email`), start-up
stops and says so: declare `rate_limits` on it, or set one for the name in `config/rate_limits.py`. The cookie
sign-in of `views` shares counters with Bast's `login` only, never with yours: beside your `login` it keeps Bast's
built-in limits and counts them on its own.
See [the built-in auth limits](rate-limiting.md#the-built-in-auth-limits).

### Your own credentials

An app that signs callers in with tokens of its own gives Bast its own **credential steps**:
`Bast(credential_steps=[...])`. Opaque session tokens kept in the app's own table are the usual case, with an
expiry chosen at each sign-in and a sign-out that ends exactly one session. A step decides which user a
request's credential stands for. Bast does the rest, as it does for its own access tokens:

- It checks that the account exists, is active, and has not been signed out everywhere since the credential
  was issued.
- With `organizations`, it checks that the user is a member of the organization the request names, and
  gives them that membership's role. Without it, it gives them their app-wide roles.
- Then the action runs through the same pipeline: policies, tenancy, audit and events.

```python title="app.py"
import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime

from bast import Action, Bast, Context
from bast.auth import Credential
from bast.errors import CredentialExpired, Unauthenticated
from bast.events import CREDENTIALS_CHANGED

# Your own table, a global model: token_hash, uid, user_id, generation, expires_at.
# At sign-in, store generation=user.session_generation or 0.
from myapp.models import Session


class Sessions:  # a bast.auth.CredentialStep
    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        scheme, _, token = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token.startswith("sess_"):
            return None  # not one of ours: the next step is asked
        digest = hashlib.sha256(token.encode()).hexdigest()
        session = await Session.where(token_hash=digest).first()
        if session is None:
            raise Unauthenticated("Invalid session")
        if session.expires_at <= datetime.now(UTC):
            raise CredentialExpired()  # 401, session_expired: sign in again
        return Credential(user_id=session.user_id, generation=session.generation, id=session.uid)


class EndSession(Action):
    """Sign out of this session only."""

    policy = "authenticated"

    async def handle(self, ctx: Context) -> dict[str, bool]:
        session = await Session.where(uid=ctx.credential_id).first()
        if session is not None:
            await session.delete()
            # Re-check the user's open sockets now, not at REALTIME_RECHECK_INTERVAL.
            ctx.emit(CREDENTIALS_CHANGED, {"actor_type": "user", "actor_id": str(session.user_id)})
        return {"ok": True}


app = Bast(modules=["myapp"], credential_steps=[Sessions()])
```

What a step answers:

- **A `Credential` or None.** `Credential(user_id=..., generation=..., id=...)` names a `User` row, the
  user's `session_generation` when the credential was issued, and optionally the credential itself. None
  means "not mine", and the next step is asked.
- **A refusal.** A step raises `Unauthenticated` for a credential it recognises and refuses, or
  `CredentialExpired` (`session_expired`, "Your session has expired; sign in again") for a session of the app's
  that was valid and has run out, or a subclass with a code of the app's. Every door answers that with the code and a 401.
  Raise `CredentialExpired` only once the credential checked out (the secret matched): for a token the caller
  may never have held, `Unauthenticated` tells them nothing. An
  exception that is not a Bast error is a 500 `internal_error`, and its message is never shown.

What Bast guarantees:

- **The generation is checked.** [Signing out everywhere](#signing-out-everywhere), changing the password and
  resetting it move the user's generation on. That ends the app's sessions as it ends Bast's own, so store the
  generation with each session at sign-in.
- **A step never gives roles or an organization.** They come from Bast's own tables, checked on every
  request. So a step cannot let a caller past a policy or into an organization they are not a member of.
- **`ctx.credential_id`** is the `Credential.id` the call came with, so a sign-out can end exactly that
  session. It is None for Bast's own tokens, API keys, jobs and `bast.context()` blocks. It is not recorded in
  the audit log and not shown in reprs. Give an id that names the credential, never its secret.
- **Ambiguous credentials are refused before any step runs.** An `Authorization` or `X-API-Key` header sent
  twice, or both headers together, is a `422 validation_error`, as with Bast's own tokens. Those two headers
  only: a step that reads another header gets its first value, so refuse a repeated one yourself
  (`headers.getlist(name)` has them all).
- **Steps run in order, in the doors' one read-only caller lookup.** A step may query the database (keep the
  token table a global model, `Meta.global_model = True`) but never write to it, so expiry does not slide on
  use. Bast's own check of the account and membership follows in the same transaction: two statements in all.

Where the steps run:

- **REST, GraphQL and the MCP tool door.** On the [MCP](mcp.md) door they run after its
  [personal MCP tokens](mcp-tokens.md). `Bast(mcp_caller_steps=...)` replaces them on that door, as it
  replaces Bast's own.
- **The [realtime](realtime.md) WebSocket and GraphQL subscriptions.** The steps run at `auth`, on each call
  and at each re-check. A credential arrives there only as the `auth` message's `token` (given to the steps
  as `Authorization: Bearer <token>`). The handshake's cookies are never given to the steps: a browser sends
  them with a socket that a page on any allowed origin opens, CORS-allowed ones included, since WebSockets
  are not bound by CORS. So a credential kept in a cookie cannot open a connection. A session that ends or expires is refused on the next call. Its connection is
  closed with `4441`, not the app's own code, at the next re-check: within `REALTIME_RECHECK_INTERVAL`, or at
  once when the app emits `bast.events.CREDENTIALS_CHANGED` for the user, as `EndSession` above does. Until
  then its subscriptions keep delivering.
- **Public actions.** They still resolve the credential and refuse a bad or expired one; they run in no
  organization. A step can opt out of that refusal: see [A refused credential as anonymous](#a-refused-credential-as-anonymous).
- **The test client.** `client.call(..., via=...)` runs the same steps on every door, `internal` included,
  so a test signs in with the app's own token as a real caller would.
- **Not the [page door](sign-in.md),** which keeps its own cookie sign-in.

### A refused credential as anonymous

By default, a credential a step refuses ends the request on every action, public ones included. So a client still
holding a stale token cannot call `login` until it drops the token. A step that sets `refusal_is_anonymous = True`
changes that for its own refusals:

```python
class Sessions:
    refusal_is_anonymous = True  # True or False; anything else is refused when the app is built

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        ...  # raises Unauthenticated / CredentialExpired exactly as before
```

- **The caller is anonymous.** When the step raises `Unauthenticated` (`CredentialExpired` and the app's own
  subclasses included), the request goes on as an anonymous caller and keeps the refusal. No later step is asked,
  `BUILTIN_CREDENTIALS` included. Any other exception the step raises is still a 500.
- **What anonymous may run, runs.** Public actions (`Login`, `Register`, `RequestPasswordReset`) run as for a
  request with no credential.
- **Everything else answers the kept refusal.** A policy that refuses the anonymous caller answers the step's own
  error, with its code, message and 401, in place of `forbidden`. So does an organization header. The client sees
  exactly what it sees without the opt-in. A policy that raises an error of its own keeps it. The audit log
  records it as without the opt-in: "denied" as `Unauthenticated`, with none of the inputs, and only when the
  request sent an `Authorization` or `X-API-Key` header. A realtime push that the policy refuses is not
  delivered.
- **Reading the mark.** `ctx.credential_refusal` in an action, and `bast.auth.credential_refusal()` in a policy
  (or an action), give the kept refusal: `refusal.code` tells `session_expired` from `unauthenticated`. Both are
  None for every other caller. Every anonymous caller counts as the same actor, mark or not: a cached action's
  answer is shared between them, and a realtime push is checked once for all of them. So neither a cached
  action nor a subscription's policy should answer differently by the mark.
- **On every door.** REST, GraphQL (each field on its own), the MCP tool door and the realtime WebSocket. A socket
  whose `auth` token is refused opens as anonymous, and its guarded subscriptions answer the kept refusal. A
  socket that opened signed in never turns anonymous: once its session ends or expires, the re-check closes it
  with `4441`, or `4440` for `CredentialExpired`, as without the opt-in.
- **What stays refused.** Bast's own check of the account after a step answered a `Credential` (an inactive user,
  a user signed out everywhere), a guarded header that no step recognised, and `BUILTIN_CREDENTIALS`. A step that
  wants a deactivated user's token to read as anonymous refuses it itself.

Bast's own tokens:

- **Bast's access tokens and API keys are off** unless the list ends with `BUILTIN_CREDENTIALS`.
  `credential_steps=[Sessions(), BUILTIN_CREDENTIALS]` asks your step first, then Bast's. It must be last,
  because it answers any `Authorization` or `X-API-Key` header and refuses a bearer token that is not its
  own; anywhere else is refused when the app is built.
- **With it left out,** a request whose `Authorization` or `X-API-Key` header no step recognised is
  `401 unauthenticated` (`Invalid credentials`), never anonymous. Bast's own auth actions (`login`,
  `refresh`, ...) are still served, but their access tokens are refused at every door.
- **`bast.auth.resolve_request(headers, settings)`** runs Bast's own step only, so it is a
  `ConfigurationError` in an app that left that step out.

Also:

- **Jobs** queued by such a user run as that user, looked up again when the job starts, as for any user.
- **Tests:** `client.as_user(user)` sends a Bast access token, which your steps refuse unless the list ends
  with `BUILTIN_CREDENTIALS`. Send your own: `client.with_headers({"Authorization": f"Bearer {token}"})`.
- **A step that reads a cookie** is still behind the [cross-site guard](../how-to/csrf.md) for a request
  with no credential header. A request with a credential header passes the guard. That is safe only while
  nothing sends `Access-Control-Allow-Credentials` to other origins (Bast never does). So have such a step
  return None for a request that carries `Authorization` or `X-API-Key`.
- **The audit log** records a refused credential only when it came in an `Authorization` or `X-API-Key`
  header. Record a step's own refusals of other headers yourself if you need them.

## Security considerations

- **Keep `APP_KEY` secret and at least 32 bytes.** It signs access tokens and queued jobs, signs
  local storage links, and encrypts queued mail. Anyone who has it can forge an access token for any
  user. Access tokens are signed with a key derived from it (`bast.auth`), not with `APP_KEY` itself. A
  planned rotation (`APP_KEY_NEXT`, then `APP_KEY_PREVIOUS`) keeps every access token valid. If the key
  leaks, replace it and every access token it signed is refused: clients refresh, because refresh tokens
  are random strings kept in the database, not signed with the key. See
  [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).
- **Passwords:** checked by the [password policy](#password-policy) (by default at least 12 characters), at
  most 1024, argon2-hashed. Login verifies a hash even for
  an unknown address, so timing does not tell whether an account exists.
- **Refresh-token theft is detected**: presenting a rotated token again signs the user out everywhere.
- **Outside local and test, the sign-in protections are on or named.** Start-up refuses an `auth` app with email
  verification off, no lockout or no sign-in cap, while it serves what that protection guards, unless
  `AUTH_PROTECTIONS_OFF` names it
  ([the sign-in protections](#in-production-the-sign-in-protections)). `APP_ENV=local` or `test` skips the check,
  so never deploy either.
- **No CAPTCHA, and no lockout unless you turn it on.** Turn on the [`rate_limits`](rate-limiting.md) feature to limit login,
  refresh, registration and password reset (its built-in limits), and set `LOGIN_LOCKOUT_ATTEMPTS` for a
  [lockout](#lockout) per account; without `rate_limits`, brute-force protection belongs in front of the app.
- **A lockout can be used against an account.** Keyed by email alone (`LOGIN_LOCKOUT_BY=email`), a few requests
  every window from anyone keep a known address locked out of new sign-ins, and a password reset does not stop
  them for long. The default, `email_and_address`, locks out only the guessing address until the email-only
  ceiling (four times the attempts) is reached. Sessions already signed in are not affected.
- **Registering an address does not prove you own it.** With `EMAIL_VERIFICATION` off (the default)
  nothing checks it. Even with it on, someone can register **your** address first, with a password of
  their own, and wait. If you later confirm the mailed link, the account is yours in name only: they
  still know the password. That is why confirming a registration signs the account out everywhere and
  mails a notice that says to reset the password if you did not create the account. Resetting takes the
  account over, except for any [personal MCP token](mcp-tokens.md) the squatter created: a reset does
  not revoke those, so list and revoke them too. Under `optional`, an unverified account can sign in meanwhile; use `required`, or guard
  sensitive actions with the `"email.verified"` policy.
- **Resend answers `ok` for every address, but not in the same time.** A mailed answer takes longer than
  an unmailed one, as with password reset. A database failure that kills the transaction (a deadlock,
  say) fails the request, which also tells a caller something; the exposure is the same as password
  reset.
- **Switching to `required` is not instant for access tokens.** They are not re-checked per request, so
  tokens already issued keep working for at most `ACCESS_TOKEN_TTL` seconds. Refresh tokens are checked.
  API keys and personal MCP tokens are not: one an unverified user created under `optional` keeps working.
- **A stolen session can ask to change the address, but not quietly.** The request needs the password,
  the current address is told at once, and a password reset cancels the pending change.
- **The API's sessions are tokens, not cookies.** The API reads no cookie, so it gives a cross-site
  request (CSRF) nothing to spend; the client holds the tokens. Pages have their own
  [cookie sign-in](sign-in.md), which the API never accepts, with a CSRF token on every form. An app can add that trust, with a cookie
  of its own, an auth proxy or a private network, so a cross-site guard refuses state-changing requests
  a browser marks as sent from another origin. It is on by default. See
  [Refuse cross-site requests (CSRF)](../how-to/csrf.md). Bast does not sign people in through
  Google, GitHub or SAML (single sign-on).
- **Registering reveals whether an address exists** (the duplicate-address refusal above).
- **Logout ends one sign-in's access tokens at once** ([logging out](#logging-out-ends-that-sign-in)), but a token
  without a session id (issued before this release, or by `issue_access_token` without `session=`) cannot be ended
  that way: it dies when it expires or when the user's session generation moves on.

## Limitations

- No federated login (sign in with Google, GitHub or SAML), magic links or two-factor authentication.
- Two links of one user confirmed at the same moment can deadlock, and so can a confirmed email change
  racing a password reset when the user has several unused reset links. The database detects it, one
  request fails, and the data stays consistent. Retry.
- API keys do not expire and do not record when they were last used (`last_used_at` stays null);
  revoke or rotate them by hand (above).
- Roles are plain names. Bast knows `owner` and `admin` (the managing roles); anything else (like the
  shop's `manager` and `clerk`) means whatever your policies say.
- One role per membership with `organizations`; app-wide roles are a set without it.
- Accounts cannot be deleted through the API, only deactivated (`users.is_active = false`). App code can
  [soft-delete](../how-to/soft-delete-and-stamps.md#the-built-in-models) one.

### Lockout

With the [`rate_limits`](rate-limiting.md) feature, set `LOGIN_LOCKOUT_ATTEMPTS` to lock an account's email out
after that many password attempts in `LOGIN_LOCKOUT_WINDOW` seconds (900), for `LOGIN_LOCKOUT_DURATION` seconds
(900):

```sh
LOGIN_LOCKOUT_ATTEMPTS=5
```

- **Every attempt is counted before the password is checked**, for an address with no account too, so a burst of
  guesses gets no more checks than the limit, and the answer never says whether an account exists. The attempt
  after the limit, and every one while the lock lasts, is refused with `429 login_locked` and `Retry-After`
  (`LoginLocked`), even with the right password. A refused attempt is not counted, so it does not lengthen the lock.
- **What is counted** (`LOGIN_LOCKOUT_BY`): `email_and_address` (the default) counts the email at each client
  address, and the email alone up to four times the attempts, so a stranger guessing from one address locks only
  that address out; `email` counts the email alone. Emails are matched trimmed and lower-cased. The store keeps
  only HMACs, never an email or an address.
- **Every password check counts**: `login`, the [cookie sign-in](sign-in.md), `accept_invitation` with an existing
  account's password, `change_password`, `change_email` and `bast.auth.check_password(ctx, user, password)`, which
  your own actions should use to check a current password. The plain `verify_password` does not count.
- **A success forgets the count** once its action commits. A right password the sign-in then refuses (an
  unverified email under `EMAIL_VERIFICATION=required`, your `admit` hook) is still counted. `reset_password` lifts
  the email-wide lock and the lock of the email at the address the reset came from; a lock of the email at another
  address runs out on its own.
- **The built-in `login` rate limit answers first** past five tries an email: it allows a burst of 5 an hour
  per email (see [Rate limiting](rate-limiting.md)), counting right and wrong answers alike. With
  `LOGIN_LOCKOUT_ATTEMPTS` above 5, override `login`'s limits in `config/rate_limits.py` so the lockout is the one
  a caller meets.
- **The client address** is the one `TRUSTED_PROXIES` gives (see [Settings](../reference/settings.md)). Behind a
  proxy you have not listed there, every caller shares the proxy's address, so `email_and_address` counts like
  `email` with the higher ceiling. The memory store counts per process; with several workers use Redis.
- **It fails closed:** when the rate-limit store cannot be reached, a password check is refused (`503 busy`)
  whatever `RATE_LIMIT_FAIL` says.

### Remember me and sign-in length

`login` takes `remember` (default `false`). A refresh token lasts `REFRESH_TOKEN_TTL` from each rotation, so a
client that keeps refreshing stays signed in for good. Two settings cap a whole sign-in instead:
`SESSION_MAX_AGE` without `remember` (and for `register`), `REMEMBER_SESSION_MAX_AGE` with it, falling back to
`SESSION_MAX_AGE` when unset, so ticking remember never lifts a cap (the cookie sign-in falls back to
`SESSION_ABSOLUTE_TIMEOUT` the same way). Both are unset by default (no cap). Rotating a refresh token never
extends a sign-in: each new token expires at the earlier of `REFRESH_TOKEN_TTL` from now and the sign-in's end,
and past its end the refresh is refused.

```sh
SESSION_MAX_AGE=43200            # 12 hours
REMEMBER_SESSION_MAX_AGE=2592000 # 30 days
```

The cookie sign-in has a "Keep me signed in" box; see [Cookie sign-in](sign-in.md#remember-me).

## Common errors

| Message | Where | Cause and fix |
|---|---|---|
| `APP_KEY is not set: it signs access tokens (set it in the environment or .env)` | start-up | `auth` is on without a key: `panther generate:key` |
| `APP_KEY must be at least 32 bytes long` | start-up | use a longer key |
| `'auth' needs 'database': add it to features in config/app.py` | start-up | add `database` before `auth` is useful |
| `'auth' needs: pip install 'Bast[auth]'` | start-up | install the extra |
| `401 unauthenticated`: `Invalid email or password` | login | wrong address or password (or an inactive or soft-deleted account) |
| `401 session_expired`: `Your session has expired; sign in again` | any door | the access token was valid and has expired: refresh it or sign in again |
| `401 unauthenticated`: `Invalid or expired access token` | any door | the token is bad, of an older session generation, or of the other kind: issued before the app turned public ids on (or off). Refresh it, or sign in again |
| `User has a public id ('uid'): an access token names the user by it, never by the primary key ...` | `issue_access_token` | pass `access_subject(user)`, not `user.id` |
| `User has no public id: an access token names the user by the primary key` | `issue_access_token` | the app has no public ids: pass `user.id` (or `access_subject(user)`) |
| `The user has no public id ('uid'): an access token cannot name them` | `access_subject` | the user's public id is not set: save the user first |
| `401 unauthenticated`: `Invalid or expired refresh token` | refresh | the token was used, logged out, expired, from before a sign-out, or the sign-in reached `SESSION_MAX_AGE` (`REMEMBER_SESSION_MAX_AGE`); sign in again |
| `429 login_locked`: `Too many sign-in attempts; try again later` | login, cookie sign-in, change password, change email, accept invitation | [the lockout](#lockout): wait `Retry-After` seconds, or reset the password |
| `LOGIN_LOCKOUT_ATTEMPTS needs the 'rate_limits' feature, ...` | start-up | add `rate_limits`, or set `LOGIN_LOCKOUT_ATTEMPTS=0` |
| `APP_ENV is 'production' and the 'auth' feature is on, but sign-in protections are off: ...` | start-up | turn on each setting it names ([the sign-in protections](#in-production-the-sign-in-protections)), switch off the actions it says the setting guards, or name it in `AUTH_PROTECTIONS_OFF`; on a developer's machine set `APP_ENV=local` |
| `Invalid settings (values withheld): AUTH_PROTECTIONS_OFF: names something that is not a sign-in protection; ...` | start-up | use `EMAIL_VERIFICATION`, `LOGIN_LOCKOUT_ATTEMPTS` or `SESSION_MAX_AGE`, spelled as shown |
| `credential_steps needs the 'auth' feature: ...`, `... needs at least one step ...`, `... needs an async def authenticate(self, headers) method`, `credential_steps takes an instance of each step ...`, `BUILTIN_CREDENTIALS may appear only once ...`, `BUILTIN_CREDENTIALS must be last ...` | start-up | fix `Bast(credential_steps=...)` ([your own credentials](#your-own-credentials)) |
| `401 unauthenticated`: `Invalid credentials` | any door | with `credential_steps`, no step recognised the `Authorization` or `X-API-Key` header (Bast's own tokens are off unless `BUILTIN_CREDENTIALS` is listed) |
| `resolve_request runs Bast's own credential step, which this app's credential_steps leave out: ...` | `resolve_request` | the app turned Bast's own step off: resolve callers through the doors, or end `credential_steps` with `BUILTIN_CREDENTIALS` |
| `422 validation_error`: `The password does not meet the password policy` | register, reset, change password, accept invitation | `details.password` (`details.new_password` for change password) lists each rule it failed |
| `password_policy needs the 'auth' feature: ...`, `password_policy[N] is not callable: ...` | start-up | fix `Bast(password_policy=...)` ([password policy](#password-policy)) |
| `An account with this email already exists` | register | the address is registered |
| `Only an owner can grant the owner role` | assign role, invite, API key | an admin tried to grant `owner` |
| `Invalid or expired reset token` | reset password | a token that is used, expired (one hour) or unknown |
| `Invalid or expired verification token` | confirm email | the token is used, expired (`EMAIL_VERIFICATION_TTL`), unknown, or its account is gone or disabled: resend |
| `403 forbidden`: `Email address not verified` | login | `EMAIL_VERIFICATION=required` and the address is unconfirmed: resend the link |
| `Incorrect password` | change email | the current password was wrong |
| `This is already the account's email` | change email | `new_email` is the account's address |
| `EMAIL_VERIFICATION is 'required' but the 'mail' feature is off: ...` | start-up | add `mail` to features, or set `EMAIL_VERIFICATION=off` |
| `auth_actions turns Bast's built-in auth actions on or off: it needs the 'auth' feature` | start-up | add `auth` to features, or remove `auth_actions` |
| `... auth_actions must be True, False or a dict of action names to True/False, got ...`, `... auth_actions keys must be action names (strings), got ...`, `... auth_actions has no action 'x'; the names are register, login, ...`, `... auth_actions['x'] must be True or False, got ...` | start-up | fix `auth_actions` ([turning built-in actions off](#turning-built-in-actions-off)) |
| `... turns Bast's login off, and nothing else signs anyone in: define your own `login` action, ...` | start-up | serve a `login` action of your own, add a credential step, turn on `views`, or keep login on |
| `... turns Bast's reset_password off but serves Bast's request_password_reset, whose mails link to it: ...` | start-up | turn `request_password_reset` off too, or define your own `reset_password` |
| `... turns Bast's confirm_email off, but EMAIL_VERIFICATION is ... and Bast's ... mail links to it, ...` | start-up | turn the mailing actions off too, define your own `confirm_email`, or set `EMAIL_VERIFICATION=off` |
| `Action 'login' (...) has the name of Bast's built-in 'login' action, which this app serves: ...` | start-up | turn Bast's off with `auth_actions`, or rename yours |
| `invalid settings for email_verification_url (values withheld)` | start-up (`panther`) | `EMAIL_VERIFICATION_URL` does not contain `{token}` exactly once, or is not an absolute `https` URL (plain `http` only to `localhost`, `127.0.0.1` or `[::1]`): fix it |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `APP_KEY` | none | signing key, at least 32 bytes. Required by `auth` |
| `APP_ENV` | `production` | where the app runs; only `local` and `test` skip [the sign-in protections check](#in-production-the-sign-in-protections) |
| `AUTH_PROTECTIONS_OFF` | empty | protections left off on purpose outside local and test: `EMAIL_VERIFICATION`, `LOGIN_LOCKOUT_ATTEMPTS`, `SESSION_MAX_AGE` |
| `ACCESS_TOKEN_TTL` | `900` | seconds an access token lives |
| `REFRESH_TOKEN_TTL` | `2592000` | seconds a refresh token lives (thirty days) |
| `SESSION_MAX_AGE` | unset | seconds a sign-in without `remember` may last however often it is refreshed |
| `REMEMBER_SESSION_MAX_AGE` | unset | seconds a sign-in with `remember` may last; unset, `SESSION_MAX_AGE` |
| `LOGIN_LOCKOUT_ATTEMPTS` | `0` | password attempts before a [lockout](#lockout); 0 for none. Needs `rate_limits` |
| `LOGIN_LOCKOUT_WINDOW` | `900` | seconds the attempts are counted over |
| `LOGIN_LOCKOUT_DURATION` | `900` | seconds a lockout lasts |
| `LOGIN_LOCKOUT_BY` | `email_and_address` | `email_and_address` or `email` |
| `EMAIL_VERIFICATION` | `off` | `off`, `optional` or `required`. Anything but `off` needs `mail` |
| `EMAIL_VERIFICATION_URL` | unset | the link in the mail: an absolute `https` URL (plain `http` only to localhost) containing `{token}` once. Unset: the mail carries the bare token |
| `EMAIL_VERIFICATION_TTL` | `86400` | seconds a verification link lives (a day; at least `60`) |
| `REGISTER_ORGANIZATION` | `required` | with `organizations` on: `required` (register creates the organization) or `off` ([user-only sign-up](#sign-up-without-an-organization)) |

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
