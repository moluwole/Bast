# Personal MCP tokens

With `auth` on as well as `mcp`, a person can give an AI client a **personal MCP token**. The client
then acts as that person, with exactly their rights, in the organization the token was created in
(with `organizations` off, in no organization), and only through `/mcp`. A token is not a new kind of
caller: the caller is an ordinary user, so every policy, scope and audit rule that applies to the person
applies to the agent. The token has no read-only mode, no per-tool permissions and no organization
ceiling; it is the person's full rights, so [AI safety](../ai-safety.md) applies to it as it does to any
credential.

## Turning it on

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "mcp"]
```

Needs: the [`mcp` feature](mcp.md) and [`auth`](auth.md) (and so `database`). Personal tokens add one
table, `bast_mcp_tokens`: run `panther migration:create` and `panther migration:run` after turning them
on. `MCP_TOKEN_DEFAULT_TTL_DAYS` (default 90, from 1 to 3650) is how many days a token lasts when it is
created without `expires_in_days`. `MCP_TOKEN_MAX_PER_USER` (default 25, from 1 to 1000) is how many live
tokens one user may hold (see [the cap](#the-cap-on-live-tokens)).

## Create a token

The person signs in as usual and calls `POST /api/auth/mcp-tokens` with their access token (and, with
`organizations`, the organization header, since the token is bound to that organization):

```sh
curl -s localhost:8000/api/auth/mcp-tokens -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H "Content-Type: application/json" -d '{"name": "Claude on my laptop", "expires_in_days": 90}'
```

```json
{"id": 3, "name": "Claude on my laptop", "prefix": "aB3dE5fG", "expires_at": "2027-03-04T09:15:00Z", "organization_id": 1, "token": "bast_mcp_aB3dE5fG_<32 letters and digits>"}
```

Illustrative values. `name` is required (the audit log shows it) and is unique among your own tokens in the
organization (among all your own tokens with `organizations` off): a duplicate is refused with
`validation_error` on `name`, and a name can be reused after its token is revoked. **Every token expires.**
`expires_in_days` is optional: a value from 1 to 3650 sets the lifetime in days, and when it is left out or
`null` the token lasts `MCP_TOKEN_DEFAULT_TTL_DAYS` days (90 unless you change it; the setting must be between
1 and 3650). There is no way to create a token that never expires, and a value outside 1 to 3650 is refused with
`validation_error`. **The `token` is in this response only.** Bast stores a hash and
the first eight characters (`prefix`), so a lost token cannot be shown again: revoke it and create another.
Only a signed-in user can create tokens; an API key cannot (the policy is `mcp_tokens.manage`). The same
action is a GraphQL mutation, `createMcpToken`, which
[answers `CreateMcpTokenResult`](../how-to/rest-and-graphql.md#what-the-built-in-actions-answer).

### The cap on live tokens

A user may hold at most `MCP_TOKEN_MAX_PER_USER` live tokens (25 unless you change it; the setting must be
between 1 and 1000, and there is no unlimited value). A token is live until it expires or is revoked: expired
tokens do not count. The count is per user and, with `organizations`, per organization, so the same person
can hold up to the cap in each organization; without `organizations` it is per user. Other users' tokens
never count.

At the cap, creating another token is refused with `422` and `validation_error`, and no token is created:

```json
{"error": {"code": "validation_error", "message": "You already have the maximum of 25 personal MCP tokens; revoke one first"}}
```

(Abbreviated; the number in the message is the configured cap.) Revoke a token you no longer use, or wait for
one to expire, and create again. Tokens you already hold keep working. The check is not atomic: several create
requests sent at the same moment just under the cap can all succeed, so a user can briefly end up a little
over it. The cap limits abuse; it is not an exact count.

Creating a token also deletes your own expired tokens in that organization, so their names can be reused and
they no longer appear in the list. Other users' tokens, your tokens in other organizations, and tokens with no
expiry are never touched.

## Give it to the client

The client sends the token as the credential on every request:

```text
Authorization: Bearer bast_mcp_aB3dE5fG_...
```

The token is a secret like a password. A client stores it in its own configuration, in plain text on that
machine; do not paste it into chats or commit it. [Connecting a client](mcp.md#connecting-a-client) covers
the rest of the connection.

## List and revoke

`POST /api/auth/mcp-tokens/list` (an empty JSON object as the body) returns your own tokens in the current
organization: `id`, `name`, `prefix`, `created_at`, `expires_at`, never the token itself. Expired tokens stay
in the list until you next create a token in that organization, which deletes them.
`POST /api/auth/mcp-tokens/revoke` with `{"id": 3}` deletes one of them; an id that is not yours (or not in this
organization) is `not_found`. Everyone manages only their own tokens; there is no listing of other people's.
Revoke a token when its client is no longer used, and set a shorter `expires_in_days` for a token you
expect to outgrow. Tokens created before every token had to expire may have no expiry: the list shows them
with `expires_at: null` and they keep working. Revoke and re-create them to give them one.

## What a token can and cannot do

- It works on `/mcp` only. Sent to REST or GraphQL it is refused as an invalid credential.
- It is bound to the organization it was created in. If the organization header is sent as well, it must name
  that organization, or the call is refused (`forbidden`, "This token belongs to another organization").
  With one, the header is optional.
- The caller is the token's user (actor type `"user"`) with their role in that organization, read on every
  call: a role change applies on the next call.
- Send it alone: with an `X-API-Key` header as well, the call is refused with `validation_error`.

## What cuts a token off

On the next call after any of: the token is revoked, it expires, the user is deactivated, the user leaves
the organization, or the membership is [suspended](organizations.md#suspending-members) (or your
[membership check](organizations.md#your-own-membership-check) refuses it). A suspended member's token gets a
non-member's answer, and works again once they are reinstated: suspension does not delete tokens. Leaving means the `Membership` row is deleted: the rule below relies on that. The built-in
`POST /api/auth/members/remove` ([Members](organizations.md#members)) does it, and also deletes the person's
tokens in that organization. Soft-deleting the `Membership` row, or the user, deletes them as well (see
[The built-in models](../how-to/soft-delete-and-stamps.md#the-built-in-models)). An app that "removes" a member
by changing their role leaves that person's tokens working. Leaving cuts a token off for good: a token counts only for a
membership no newer than the token, so when the user rejoins, their old tokens stay refused and they must
create new ones. The caller then gets `unauthenticated` ("Invalid MCP token"; nothing says whether the token
was unknown or its user inactive). A member removed with `members/remove` gets `unauthenticated` as well:
their tokens are deleted, so each is an unknown token, never an expired one. Only an expired token whose
secret matched is `session_expired` ("Your MCP token has expired"), so a client can tell the user to create a
new one. Only when an app deletes the `Membership` row itself, leaving the tokens, does a former member's
token get `forbidden`.

**Signing out everywhere does not cut a token off**, by design: a password reset or refresh-token reuse
invalidates the person's access and refresh tokens, but a personal token is a named, long-lived credential
revoked one by one. After a suspected compromise, revoke the person's tokens as well as resetting the password.

## Remaining risk

Creating a token needs only a valid access token, not the password. Someone holding a stolen short-lived
access token can therefore create a personal MCP token without knowing the password. That token stays
valid until its expiry (90 days by default), survives a password reset, and nobody is notified. The person
creating the token picks its lifetime, up to 3650 days, so someone holding a stolen access token can choose the
maximum. To cut it off, revoke the token. This is a deliberate decision: there is no password re-check when a
token is created, and a password reset does not revoke personal tokens.

## Which clients this suits

A personal token connects any MCP client that lets you set the `Authorization` header yourself, such as
desktop and command-line clients and hosted MCP connectors that accept a custom header. A client that can
only sign in with OAuth, such as one shared across a team or a workspace, cannot use a personal token: it signs in
with [OAuth](mcp-oauth.md) instead (the `oauth` feature). For a machine or partner agent that is not a person, use an
[API key](auth.md#api-keys) with a narrow role, as before.

## Organizations

- A token belongs to one organization, the one named by the header when it was created; list and revoke see
  only your tokens in the current organization.
- Leaving the organization (the `Membership` row deleted) cuts the token off for good, as described above.
- [Turning organizations on later](organizations.md#turning-organizations-on-later) keeps existing tokens
  working: the backfill moves them into the new organization and dates each new membership to its user's
  `created_at`, so no token counts as older than its user's membership.
- Turning `organizations` off later unbinds tokens: a token's stored organization is then ignored and the
  token acts with its user's app-wide roles. Revoke the existing tokens first if that is not what you want.

## Audit

With `audit` on, a call made with a personal token writes the token's name into the entry's `credential`
column ("Claude on my laptop"), so you can tell which client acted, including for public actions; for any other
call `credential` is empty. A refused call records the token's name once the token's secret matched: an expired
token, an inactive user, the wrong organization header, or a user who is not a member. A refusal where no token
matched (an unknown token, a wrong secret) records no credential. For an expired token or an inactive user the
actor is anonymous.

Revoking a token deletes it, but its name stays in the entries it already wrote, and so is subject to your
audit retention. Name tokens after the client, and avoid personal data in a name where you can, since the audit
log shows only the name. See [Audit](audit.md).

## Using an outside identity provider

The personal-token check is the MCP door's caller step, and an app can replace it:
`Bast(..., mcp_caller_steps=[...])` gives the door your own steps, and personal tokens are then not accepted
(Bast's own check is gone with them, and so are the app's [own credential steps](auth.md#your-own-credentials),
`credential_steps`, on this door). With `organizations` on, Bast always runs an organization guard after
your steps, so a custom step cannot put a user in an organization they do not belong to:

- A user acting in an organization must be an active member of it, and gets that membership's role. A
  deactivated user is refused.
- A user identity that is not a local user (an identity provider's subject such as `auth0|abc`) is refused
  inside an organization. An actor id of 1 to 18 digits and nothing else is always treated as a local user's
  id, so give an outside identity an id with a letter or a prefix in it; outside any organization it runs as
  your step returned it, with the roles your step gave it.
- An API key your step puts in an organization is trusted, as on REST.

Without `organizations` there is no guard: the caller your steps return is used exactly as returned, so your
step must check the account itself (that the user exists and is active).

`mcp_caller_steps` needs the `mcp` feature, or startup stops with a `ConfigurationError`.

### Writing your own caller step

A step refuses a call by raising `Unauthenticated`, `PolicyDenied` or `InvalidInput` from `bast.hooks`. Two
details matter for the audit log:

- `CallerDenied` is a `PolicyDenied` for a caller whose credentials were valid. It takes the `actor` and an
  optional keyword `credential`, the name of the credential the caller presented.
- `CredentialRefused` is an `Unauthenticated` for a named credential that was found and whose secret matched
  but may not be used (its user inactive). It takes the credential's name. The client sees the
  same message as for an unknown credential.

Neither the actor nor the credential name reaches the client. A refusal with no credential name records none.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `MCP_TOKEN_DEFAULT_TTL_DAYS` | `90` | days a token lasts when created without `expires_in_days`; must be 1 to 3650 |
| `MCP_TOKEN_MAX_PER_USER` | `25` | live (unexpired) tokens one user may hold, per organization with `organizations`; must be 1 to 1000 |

## Related

- Features: [MCP](mcp.md), [auth](auth.md), [organizations](organizations.md), [audit](audit.md).
- Concepts: [AI safety](../ai-safety.md), [policies](../policies.md),
  [authentication and policies](../architecture/auth-and-policies.md).
- Upgrading: [upgrading Bast](../project/upgrading.md).
