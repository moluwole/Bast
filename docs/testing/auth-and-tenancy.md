# Testing auth, policies and tenancy

Access rules are the part of an app that is most worth testing and easiest to get wrong. With
`bast.testing` a test says who is calling and in which organization, and the client sends the right
credentials through every door. This page assumes the setup from [Testing a Bast app](index.md).

## What to expect: 401, 403 or 404

Which answer a caller gets depends on the step of the [pipeline](../architecture/action-pipeline.md)
that stops them. Test each one you rely on.

| Situation | Code | REST status |
|---|---|---|
| Credentials are present but invalid | `unauthenticated` | 401 |
| A token was valid and has expired | `session_expired` | 401 |
| The record does not exist, is in another organization, or a scope hides it from this caller | `not_found` | 404 |
| The policy returned `False` (or your code raised `PolicyDenied`) | `forbidden` | 403 |
| The organization header names an organization the user does not belong to | `forbidden` | 403 |
| No credentials at all, on an action whose policy needs a signed-in caller | `forbidden` | 403 |

GraphQL and the tool door carry the same codes in the body of a `200` response. `failed_with(code)`
checks the code, and over REST the status as well.

The record is loaded (through the scopes) before its policy runs. So **`not_found` means "for you, it
does not exist"** and **`forbidden` means "you can see it, but may not do this"**. A test that sees
`not_found` where it expected `forbidden` has usually found a scope or an organization doing its job.

## Who is calling

The client itself is signed out over HTTP, and its internal calls run as the system actor `"test"`.
To call as someone else, make a **view**: another caller on the same running app. A view never
changes, so you can hold several side by side.

| View | Calls as | Notes |
|---|---|---|
| `client.as_user(user, org=None)` | The user, with an access token minted for them: it skips login. | In `org`. With no `org`, in their only membership, looked up at each call. A user with no membership, or several, raises `ValueError` that names them: say which with `org=` or `.in_org(org)`. |
| `client.as_api_key(key)` | The API key, sent as `X-API-Key`. | In the key's own organization. |
| `client.anonymous()` | No credentials, through every door. | |
| `client.as_system(name="test")` | The system actor `name`. | Internal calls only. A system actor has no credentials, so any other door raises `ValueError`. |
| `view.in_org(org)` | This view's caller, in `org`. | Sends the organization header. Needs the `organizations` feature, or raises `ConfigurationError`. |
| `client.with_headers({...})` | Exactly those headers, and nothing else. | For what the doors do with a forged token, a wrong API key, or an organization named without credentials. `in_org` on it raises `ConfigurationError`: put the organization header in the dict. |

Because `as_user` mints the token directly, the rules that apply at login (email verification, lockout,
a disabled account) do not run: test those through the login action itself.

An internal call as a user or an API key runs as the caller the other doors would resolve from the same
headers: the same actor id, the same roles, the same organization. So a policy that compares the actor
with a row's owner sees no difference between the doors.

A header you give on one `client.rest` request wins over the caller's, and `with_headers` sends only
its own, so a test can send a deliberately wrong credential either way.

## Seed users, organizations and API keys

The seed helpers write as the system actor `"seed"`, outside the pipeline, and need the `auth` feature
(`orgs` also needs `organizations`).

```python
org = await client.orgs.create("Acme")
user = await client.users.create(email="ada@example.com", org=org, role="owner")
key = await client.api_keys.create(org=org, role="member")
```

- `users.create(*, email=None, name="Test User", password="password-for-tests", org=None, role=None, roles=(), **fields)`
  saves a user who can log in: the password is stored as its argon2 hash and the email is lower-cased
  (a fresh address by default). With `organizations`, the user is a member of `org` with `role`; a
  string `org` creates that organization, and `None` creates "<name>'s organization". `role`
  defaults to `"owner"` when the call creates the organization and to `"member"` when `org` is an
  existing organization: pass `role="owner"` to make a second owner. `roles=` are
  app-wide roles, which an app with `organizations` does not have: it is refused there. Without
  `organizations`, `org` must be `None` and each of `roles` is saved as an app-wide role.
- `orgs.create(name, **fields)` saves an organization with a slug made from the name, unique.
- `fields` are the app's [extension fields](../models.md#adding-fields-to-user-organization-and-membership) of
  `User` or `Organization` (a belongs-to by its `<name>_id`): `users.create(is_test=True)`,
  `orgs.create("Acme", onboarding_step=2)`. Any other name is a `TypeError`.
- `api_keys.create(*, org=None, role="member", name="test key")` saves an API key the way the
  `create_api_key` action builds one: only the hash of the secret is stored. With `organizations` the key
  belongs to an organization, so `org=` is required. It answers a `TestApiKey`: the saved row as `model`
  and the plain `secret`, which `as_api_key` sends. The secret is left out of the repr, which pytest
  prints in failures.

`sign_up` in the notes app's helpers is a seed plus a view:

```python title="examples/notes/tests/helpers.py"
--8<-- "examples/notes/tests/helpers.py:sign-up"
```

## Policies as functions

A policy is a function of `(actor, record)`, so a test can call it with an `Actor` and an unsaved model,
with no app and no database. The test is on the [setup page](index.md#test-at-the-lowest-level-that-shows-the-behaviour).
A policy that is `async` because it queries the database runs inside a context: use the `client`
fixture and `async with bast.context(...)`.

## Test an action's policy as each caller

A policy decides on the actor's type, id and roles. Check each caller the policy names, and the ones it
forgets. The memos app lets owners and admins approve a memo:

```python title="examples/memos/tests/test_acting.py"
--8<-- "examples/memos/tests/test_acting.py:roles"
```

Nobody signed out can write one. The same line runs through every door:

```python title="examples/memos/tests/test_acting.py"
--8<-- "examples/memos/tests/test_acting.py:anonymous"
```

An API key is a caller of its own: its id is not a user's id, and a policy that forgets the difference
lets a key act as a user with the same id. Call as the key:

```python title="examples/memos/tests/test_acting.py"
--8<-- "examples/memos/tests/test_acting.py:api-key"
```

## Bad credentials

`with_headers` is how a test reaches what no signed-in view can: a forged token, a key that does not
exist, a token with no organization.

```python title="examples/memos/tests/test_acting.py"
--8<-- "examples/memos/tests/test_acting.py:with-headers"
```

An expired access token is `session_expired` (401), with the message `Your session has expired; sign in
again`; a forged or malformed one stays `unauthenticated`. `CredentialExpired` subclasses `Unauthenticated`, but
its code is its own: assert `failed_with("session_expired")`, not `failed_with("unauthenticated")`. To test one,
give the test an app whose tokens are already expired by overriding `bast_settings` in the test module:

```python title="examples/memos/tests/test_expired.py"
--8<-- "examples/memos/tests/test_expired.py"
```

## Organization isolation

With the `organizations` feature on, every query a caller makes is confined to the organization they
act in. A row in another organization is `not_found`, before any policy runs. Test it with two
organizations, through every door you serve:

```python title="examples/notes/tests/test_notes.py"
--8<-- "examples/notes/tests/test_notes.py:isolation"
```

The last line is the other half: Bob cannot act in Ada's organization by naming it, because he is not a
member. Nobody can name an organization they are not in:

```python title="examples/memos/tests/test_acting.py"
--8<-- "examples/memos/tests/test_acting.py:other-org"
```

Roles within one organization are tested the same way, with two members who differ in `role`:

```python title="examples/notes/tests/test_notes.py"
--8<-- "examples/notes/tests/test_notes.py:member"
```

The notes app uses notebooks to show isolation because they have no scope of their own, so a
`not_found` there is the organization at work. For a model with a scope (the notes: only their author
sees them), a `not_found` can come from either.

## Related

- [Testing a Bast app](index.md)
- [Calling actions through every door](http.md)
- [Policies](../policies.md)
- [Organizations](../features/organizations.md)
- [Protect an action](../how-to/protect-an-action.md)
- [Manage API keys and roles](../how-to/api-keys-and-roles.md)
