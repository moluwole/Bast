# Authentication and policies

Two questions are answered at different times. **Who is calling?** is answered by the caller step,
before the pipeline starts. **May they do this?** is answered by a policy, inside the pipeline. This
page covers both, what each one can see, and where Bast's guarantees end.

Source: [`auth/`](https://github.com/moluwole/Bast/tree/main/src/bast/auth),
[`organizations/request.py`](https://github.com/moluwole/Bast/blob/main/src/bast/organizations/request.py),
[`policies.py`](https://github.com/moluwole/Bast/blob/main/src/bast/policies.py),
[`actors.py`](https://github.com/moluwole/Bast/blob/main/src/bast/actors.py).

```mermaid
flowchart LR
    h[Request headers] --> a["auth step<br/>token or API key"]
    a --> o["organization step<br/>membership, role"]
    o --> actor["Actor<br/>type, id, roles"]
    actor --> pipe["run_action"]
    pipe --> scopes["scopes narrow<br/>record loading"]
    pipe --> pol["policy: actor and<br/>first record"]
```

## The actor

An `Actor` has a `type`, an `id` and a set of `roles`
([`_context.py`](https://github.com/moluwole/Bast/blob/main/src/bast/_context.py)).

| Type | Who | Roles |
|---|---|---|
| `user` | A signed-in account | With `organizations`: the one role of its membership in the organization it acts in. Without: its app-wide roles |
| `api_key` | A request with an API key | The key's single role |
| `system` | Scripts, seeds, schedules, `bast.system(name)` | `*`: every role |
| `anonymous` | No credentials | None |
| `agent` | Declared in the type | Bast has no door that creates one, and a stored `agent` reference cannot be resolved (`ConfigurationError`) |

`has_role(role)` is true for a held role. The `*` wildcard counts **only for system actors**. A user
or API key that somehow holds `*` (a legacy row) gains nothing from it.

The actor is immutable and carries no permissions beyond its roles. What a role may do is up to your
policies: Bast ships the names `owner` and `admin` for its own built-in policies, and nothing else.

## Who is calling: the auth boundary

Bast's `auth` feature authenticates two kinds of credential and nothing else. There is no session
cookie, and no federated login (Google, GitHub, SAML). (MCP clients can sign in with
[OAuth](../features/mcp-oauth.md).) See
[limitations](../limitations.md#auth).

### Access tokens

An access token is an HS256 JWT signed with `APP_KEY`, which must be at least 32 bytes
([`auth/tokens.py`](https://github.com/moluwole/Bast/blob/main/src/bast/auth/tokens.py)). Its claims
are `sub` (the user id), `iat`, `exp`, `typ` (`access`), `gen` (the user's session generation) and `sid` (the
sign-in's session id). The lifetime is `ACCESS_TOKEN_TTL` (900 seconds by default).

A token is signed, not encrypted: anyone holding one can read its claims. So with
[public ids](../models.md#public-ids) on the User model (`public_ids`), `sub` is the user's public id, and the token
carries one more claim, `sk: "public"`. The primary key appears nowhere in it. Without public ids `sub` is the
primary key and there is no `sk`. A token of the other kind is refused as `unauthenticated` ("Invalid or expired
access token"), before its expiry is read, so it is never called expired. That covers every token issued before an
app turned public ids on (or off): its clients refresh, since a refresh token is opaque and still works, and
get a token of the new kind. `sk` keeps a public id made of digits from ever being read as a primary key, and
the reverse. Bast never issues a token of the wrong kind: `issue_access_token` refuses it, and
`access_subject(user)` refuses a user whose public id is not set, rather than fall back to the primary key.

A token's signature proves it was issued, not that the account is still good. For every request the
auth step also checks, in one query, that the user exists, is active and that the token's `gen` equals
the user's current generation. That is why a deactivated user is cut off at once, not when the token
expires. With public ids that same query finds the user by the public id and reads the primary key back,
so there is still one query (with `organizations`, one for the account and the membership together). Inside
Bast the actor's id stays the primary key, as audit entries, ownership and rate limits use it. Until that check
has run, a pending caller named by public id has no actor id (`Caller.pending_user_id` holds the public id). The
doors' caller steps never hand an action such a caller, so a rate limit, a policy or an audit entry always sees the
checked user.

A token with a `sid` is also refused unless that sign-in still has an unrevoked refresh token: the same
query LEFT JOINs `refresh_tokens` on `user_id`, `session_id` and `revoked_at IS NULL` (one probe of the
`(user_id, session_id)` index), so a `logout` ends that sign-in's access tokens at once and leaves the user's other
sign-ins alone. Expiry is not read there: an expired refresh token does not end its access tokens early. A token
without `sid` (issued before the claim, or by `issue_access_token` without `session`) has no session, and is checked
as before. The pending caller carries the token's session (`Caller.pending_session`) to the organizations step,
and the doors' fold records it with each pending user, so a step that drops the pending user still has it checked.

### Refresh tokens

Refresh tokens are random opaque strings. Only a hash is stored. They rotate: each use revokes the
presented token and issues a new one. The lifetime is `REFRESH_TOKEN_TTL` (30 days by default). Each one
records its sign-in's session id (`session_id`, the access tokens' `sid`), which a rotation copies, and a row from
before the column gets one at its first rotation. `Logout` revokes the row, and when it did revoke a live one it
emits `CREDENTIALS_CHANGED` for the user, so their open realtime connections are re-checked at once.

**Reuse detection.** Presenting a token that was already rotated in the current session generation,
and has not expired, is treated as theft. The user is signed out everywhere: the session generation is
incremented under a lock on the user row, and every live refresh token is revoked. Any other revoked
token (logged out, signed out, older generation) is a plain `401`. The revocation has to survive
the failing request, which is what [follow-ups](action-pipeline.md#follow-ups) are for.

The generation also bumps on a password reset. Every access token and refresh token issued before it
is refused. No clock is involved, so there is no window in which an old token still works.

### API keys

An API key looks like `bast_<prefix>_<secret>`: a fixed head, an 8-character prefix and a 32-character
secret, all letters and digits. Bast stores the prefix (to find the key) and the SHA-256 of the whole
key. A presented key is looked up by prefix and compared with a constant-time comparison. A key has one
role and, with `organizations`, one organization.

### Passwords

Passwords are hashed with argon2 through `argon2-cffi` with its default parameters
([`auth/passwords.py`](https://github.com/moluwole/Bast/blob/main/src/bast/auth/passwords.py)). A
verification that cannot be completed (a malformed hash, say) is a plain mismatch, never an exception.

### What auth does not do

- **No lockout.** Without the [`rate_limits`](../features/rate-limiting.md) feature, login can be tried as often as the
  client likes: turn it on, or put a rate limiter in front. Register reveals whether an email is already registered.
- **No cookies or server sessions.** A client holds the tokens.
- **Email verification is off by default.** Set `EMAIL_VERIFICATION` to turn it on; see [Auth](../features/auth.md#email-verification).
- **No federated login, SSO or multi-factor authentication.**

### Organizations

With `organizations` on, the organization step follows the auth step. Its rules and error order are
in the [request lifecycle](request-lifecycle.md#the-organization-step). In one sentence: a user's
roles in a request are their role in the organization named by the header, and a non-member is
refused with `403`.

## May they do this: policies

A **policy** is a named function `(actor, record) -> bool`, sync or async, registered with
`@policy("name")`. Every action names exactly one policy. A **scope** is a function
`(actor, query) -> query` registered with `@scope(Model)`, which narrows what the actor can load.

### Registration and checks

- The policy registry is process-wide. Registering a name twice is a `ConfigurationError`.
- The build refuses an app in which an action names an unregistered policy
  ([build step 6](build.md#6-policy-check)).
- `policies.check` calls the function, awaits it if needed, and requires a real `bool`. Anything else
  (`None`, a truthy string) is a `ConfigurationError`, not a silent allow.
- A false result raises `PolicyDenied`, which is `403 forbidden`.

### Built-in policies

| Name | Allows |
|---|---|
| `public` | Everyone, anonymous included |
| `authenticated` | Any actor that is not anonymous |
| `members.invite` (replaceable) | Owners and admins of the current organization |
| `members.manage` (replaceable) | Owners and admins of the current organization |
| `members.act_on` (replaceable) | Asked with the locked `Membership` before a member is removed, suspended or reinstated: owners and admins, or a caller who holds the member's role |
| `api_keys.create` (replaceable) | Owners and admins of the current organization (without `organizations`: global owners and admins) |
| `api_keys.manage` (replaceable) | Owners and admins of the current organization (without `organizations`: global owners and admins). Lists, revokes and rotates API keys |
| `roles.assign` (replaceable) | Global owners and admins (apps without `organizations`) |
| `roles.grant` (replaceable) | Asked with a role's name before it is handed out (an invitation, an API key, an assigned role) or taken back: owners and admins, or a caller who holds the role |
| `mcp_tokens.manage` | Any signed-in user (actor type `"user"`), for their own [personal MCP tokens](../features/mcp-tokens.md); not an API key or an anonymous caller (`mcp` with `auth`) |

"Owner or admin" is a role check on the actor, so it means the role in the organization the request
acts in.

An app [replaces](../policies.md#replacing-basts-own-policies) a *replaceable* one by registering its own policy under the name; the pipeline looks the
policy up by name on every call, so every door sees the app's. The first checks (`members.invite`, say) open an
action, and `roles.grant` and `members.act_on` are asked inside it, so opening an action to a lower role cannot by
itself let that role give out, or act on, a higher one. The rules about owners are in the actions, not in a policy, so
no app policy loosens them.

There is no built-in policy for generated CRUD actions. Each has the name `<plural>.<operation>`
(`notes.get`) and you register it.

### What a policy can see

A policy gets the **actor** and the **first record parameter's record**, or `None` when the action
has none (or the optional one was not given). It does not get the input values, the request or the
context. So a policy can answer "may this actor touch this record?" but not "may this actor send this
value?". Check input-dependent rules in `handle` and raise `PolicyDenied`, or validate in the input
model.

### Scopes

A scope runs when the pipeline loads records, and when your code queries a model with a context. It
receives the actor and a query and returns a narrower query.

- Scopes compose in registration order.
- A scope must return a query that **keeps the conditions it was given**. A scope that drops one is a
  `ConfigurationError`, checked at the time it runs.
- **System actors bypass scopes.** They do not bypass the organization filter (see [tenant
  isolation](tenant-isolation.md)).
- The organization filter is added after the scopes, so no scope can remove or widen it.

### Where each check runs

| Mechanism | Runs for | Does not run for |
|---|---|---|
| Caller step (auth, organization) | Every REST and GraphQL request, MCP call, and WebSocket `auth` and `call` | Jobs (they resolve the stored actor again), internal contexts |
| Policy | Every `run_action`, first record parameter only | Further record parameters; queries you make inside `handle` |
| Scope | Record loading, `Model.where`, `Model.query()` with a context | Raw SQL, hand-built statements, system actors |
| Organization filter | All model queries and saves with a context; a record parameter of a [global model whose rows belong to an organization](../actions.md#records-that-belong-to-an-organization) | Raw SQL, hand-built statements, other queries of global models |
| Relation policy | GraphQL relation fields (the target's `get` or `list` policy) | REST, which has no relation fields |

## Threat-model notes

Read these as a map of where to be careful, not as a security review.

- **Denial is `403`; absence is `404`.** A record outside the actor's scope or organization is
  `not_found`. A policy that denies is `forbidden`. A client cannot use the difference to probe for
  records in other organizations. An action with no record parameter has no resource to hide, so a
  denial there is `403`.
- **A policy that reads too little is a hole.** Policies see one record. An action that takes two
  record parameters and a policy that checks one is a way to pass an unauthorised record as the
  second. Bast loads the second one under the organization filter and scopes, but runs no policy on it.
- **`public` is public.** For a `public` action, the organization header is dropped, credentials are
  still resolved, and the action runs in no organization. It still runs `handle`: do not return
  records from a public action unless you mean to.
- **APP_KEY is the root secret.** It signs access tokens, and it signs and seals queued jobs and sealed
  mail ([jobs](jobs.md)). Access tokens are signed with a key derived from it (`bast.auth`). A planned rotation keeps tokens
  and queued jobs valid; replacing a leaked key refuses what it signed
  ([Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key)).
- **Audit entries redact by name, before any sink.** A secret in an input field that is not marked
  `hidden` and has an unlisted name is stored as sent
  ([pipeline](action-pipeline.md#what-an-entry-holds)).
- **Error messages of 5xx are hidden,** so an exception cannot leak a value to a client
  ([request lifecycle](request-lifecycle.md#9-the-response)). Messages of `4xx` are written by Bast
  or by your code: do not put secrets in a `PolicyDenied("...")` message.
- **Jobs look the actor up again.** A job stores who queued it as `type`, `id` and `organization`,
  never the roles. When it runs, the actor is resolved again, so a user deactivated in between is
  refused. A `system` reference is trusted as stored and holds every role, which is why the job store
  authenticates what it reads.

## Related

- [The action pipeline](action-pipeline.md): where the policy sits.
- [Tenant isolation](tenant-isolation.md): the organization filter.
- [Request lifecycle](request-lifecycle.md): the caller step in order.
- [Errors reference](../reference/errors.md): `Unauthenticated`, `PolicyDenied` and friends.
