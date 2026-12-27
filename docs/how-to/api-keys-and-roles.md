# Manage API keys and roles

An API key lets a program call your app without a person's password. A role is a name your policies ask
about (`actor.has_role("manager")`). This page bootstraps the first owner, creates and uses an API key,
assigns roles, lists keys, and revokes or rotates a key.

## Before you start

- An app with `database` and `auth` on. The `organizations` feature changes how roles work, and each
  step says where.
- A registered user to make the first owner. Register one with `POST /api/auth/register` (a password that
  meets the [password policy](../features/auth.md#password-policy): by default, at least 12 characters).
  Without `organizations`, a new user has **no roles**, so nobody can do anything role-guarded yet.

## Steps

1. **Make the first owner.** Roles are granted over the API by an owner or admin, so the first owner comes
   from the command line:

    ```sh
    panther users:grant ada@example.com owner
    ```

    ```text
    Granted owner to ada@example.com
    ```

    With `organizations` on, a role belongs to a membership, and the command takes the organization's slug:
    `panther users:grant ada@example.com owner --organization acme`. A user who registers there creates
    an organization and is its `owner` already, so you rarely need it.

2. **Create an API key** as an owner or admin. The key has one role:

    ```sh
    curl -s -X POST localhost:8000/api/auth/api-keys -H "Authorization: Bearer $TOKEN" \
      -H "X-Organization: 1" -d '{"name":"ci","role":"clerk"}'
    ```

    ```json
    {"id":1,"name":"ci","prefix":"FrAKKDFy","role":"clerk","api_key":"bast_FrAKKDFy_..."}
    ```

    - **The key is shown once**, in `api_key`. Bast stores only a hash, so a lost key cannot be shown
      again: create another.
    - With `organizations` on, send `X-Organization` too (the example does; leave the header out when the
      feature is off). Without it the owner acts in no organization and gets `403`. The key is bound to that organization, and
      naming another one with it is refused.
    - An owner may grant any role, an admin any role except `owner` (`Only an owner can grant the owner
      role`). A role name is a lower-case letter, then letters, digits, `_` or `-`, at most 64.
    - The policy is `api_keys.create`: owner or admin. A caller with another role gets `403`, unless your app
      [replaces the policy](../policies.md#replacing-basts-own-policies); `roles.grant` then says which roles their keys may have.

3. **Use the key.** Send it in `X-API-Key`, instead of a bearer token:

    ```sh
    curl -s localhost:8000/api/notebooks -H "X-API-Key: $API_KEY"
    ```

    Sending both `Authorization` and `X-API-Key` is refused, not resolved:

    ```json
    {"error":{"code":"validation_error","message":"Send either an Authorization header or an X-API-Key header, not both","details":null}}
    ```

    A key acts as an actor of type `api_key` with its one role. It is not a user: a policy that needs a
    person (`actor.type == "user"`) refuses it. By default an API key can create no API keys unless its
    role is owner or admin:

    ```json
    {"error":{"code":"forbidden","message":"You are not allowed to do this","details":null}}
    ```

4. **List the keys.** An owner or admin sees the keys of the organization they act in (without
   `organizations`, every key), oldest first:

    ```sh
    curl -s -X POST localhost:8000/api/auth/api-keys/list -H "Authorization: Bearer $TOKEN" \
      -H "X-Organization: 1"
    ```

    ```json
    [{"id":1,"name":"ci","prefix":"FrAKKDFy","role":"clerk","last_used_at":null,"created_at":"2026-12-05T10:11:48.845298Z","organization_id":1},{"id":2,"name":"deploy","prefix":"R96FTbP7","role":"clerk","last_used_at":null,"created_at":"2026-12-05T10:11:48.855459Z","organization_id":1}]
    ```

    The secret is never returned, only the `prefix`. Bast does not record when a key is used yet, so
    `last_used_at` is always `null`. `organization_id` is there only with `organizations` on. The policy
    is `api_keys.manage`: owner or admin.

5. **Assign a role to a user** (without `organizations`). An owner, or an admin for any role but
   `owner`, calls:

    ```sh
    curl -s -X POST localhost:8000/api/auth/roles -H "Authorization: Bearer $TOKEN" \
      -d '{"user_id": 2, "role": "manager"}'
    ```

    ```json
    {"user_id":2,"role":"manager"}
    ```

    A bad role name is a `422`. An unknown user is `404` `User not found`.

    With `organizations` on there is **no** `POST /api/auth/roles`. A member's role is part of the
    membership, set when they are invited:

    ```sh
    curl -s -X POST localhost:8000/api/auth/invitations -H "Authorization: Bearer $TOKEN" \
      -H "X-Organization: 1" -d '{"email": "clara@example.com", "role": "clerk"}'
    ```

    The invitee sends the token from the mail to `POST /api/auth/invitations/accept`. If the address
    already has an account, the invitee must also sign in as it or send its password. The `mail`
    feature must be on to deliver it. See [the organizations feature](../features/organizations.md).

6. **Use the role in a policy:**

    ```python
    # policies/notes.py
    from bast import Actor, policy


    @policy("notebooks.archive")
    def managers_archive(actor: Actor, notebook: object | None) -> bool:
        return actor.has_role("owner") or actor.has_role("manager")
    ```

    A system actor holds every role. See [Protect an action](protect-an-action.md).

## Revoke or rotate an API key

**Revoke** a key to cut it off. Send its `id` (from the list):

```sh
curl -s -X POST localhost:8000/api/auth/api-keys/revoke -H "Authorization: Bearer $TOKEN" \
  -H "X-Organization: 1" -d '{"id": 2}'
```

```json
{"ok":true}
```

The key is deleted. The next request with it answers `401`, and a job it queued before is refused when it
runs:

```json
{"error":{"code":"unauthenticated","message":"Invalid API key","details":null}}
```

**Rotate** a key to replace it with a new one of the same name and role. The old key is deleted and
refused from then on; the new key has a **new id** and is shown once:

```sh
curl -s -X POST localhost:8000/api/auth/api-keys/rotate -H "Authorization: Bearer $TOKEN" \
  -H "X-Organization: 1" -d '{"id": 1}'
```

```json
{"id":3,"name":"ci","prefix":"eADKC2i8","role":"clerk","api_key":"bast_eADKC2i8_..."}
```

That answer is after creating keys 1 and 2 and revoking 2: the new key gets id 3, not the revoked key's 2.
A deleted key's id is not given to a later key, on any supported database (MySQL 8.0 and later, MariaDB
10.2.4 and later). A SQLite database made by an earlier Bast release is the exception: it keeps reusing
ids until you rebuild its tables, as
[`UPGRADE.md`](https://github.com/moluwole/Bast/blob/main/UPGRADE.md#sqlite-no-longer-hands-out-a-deleted-rows-id-again) shows.

- Both need the `api_keys.manage` policy: owner or admin. That includes an API key with the `admin`
  role, which can list, revoke and rotate the organization's keys other than owner keys: keep such keys
  as safe as an admin's password.
- An unknown id, or the id of a key in another organization, is `404` `API key not found`. An id that is
  not a whole number from 1 to 9223372036854775807 is `422`. When two requests revoke or rotate the same
  key at once, one succeeds and the other gets the `404`.
- An owner's key can be revoked or rotated only by an owner: an admin gets `403` `Only an owner can revoke
  an owner key` (`rotate` for a rotation). Any other key needs a caller who may grant its role (`roles.grant`): an
  owner or admin by default.
- A rotation is one transaction: the new key is saved and the old one deleted together, or neither.
- With `audit` on, both are audited. The audit entry of a rotation does not hold the new key.
- The caller is resolved once per request. A key that revokes or rotates itself inside one GraphQL
  request can finish the rest of that request; its next request is refused.

If an app has no HTTP access (a script run on the server), delete the row instead; a deleted key is
refused on its next use. In a script run from the project root (see
[Write scripts and seeds](scripts-and-seeds.md)):

```python
# revoke.py
import asyncio
import sys

import bast
from bast.auth.models import ApiKey

from app import app


async def main(key_id: int) -> None:
    async with bast.context(actor=bast.system("ops"), org=None, label="revoke api key"):
        await (await ApiKey.find_or_fail(key_id)).delete()
    await app.database.engine.dispose()


asyncio.run(main(int(sys.argv[1])))
```

```sh
PYTHONPATH=. python revoke.py 2
```

`prefix` is the middle part of the key, `bast_<prefix>_<secret>`, so a key's id is found from the
prefix its owner still has. With `audit` on, the context that deleted the row is audited under its label.

## What a sign-out does not end

Logging a user out, or a password reset, ends their sessions but **not their API keys**, which are not
tied to sessions. Queued jobs also keep running as the user who queued them while the account exists and
is active. To stop a user's jobs, deactivate the account or remove the membership.

Removing a member ([Members](../features/organizations.md#members)) ends their access to that organization,
including their personal MCP tokens there. It leaves the organization's API keys alone: revoke or rotate
any the person knew.

## Verify

- `panther users:grant` prints `Granted <role> to <email>`.
- The key creation response has an `api_key` that starts with `bast_`, and a call with it as
  `X-API-Key` answers `200`.
- The list shows the key, with its `prefix` and no secret.
- After revoking, the same call answers `401` `Invalid API key`. After rotating, the old key answers
  `401` and the new one works.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `403 organization_required` creating a key | With `organizations` on: the request has no `X-Organization` header |
| `403 forbidden` creating a key | The caller is not an owner or admin: grant a role first (step 1) |
| `Only an owner can grant the owner role` | An admin tried to grant `owner` |
| `422` with a role-name message | A role name is a lower-case letter, then letters, digits, `_` or `-` |
| `422` `Send either an Authorization header or an X-API-Key header, not both` | Send one credential |
| `404` `API key not found` | Revoking or rotating: the id does not exist, or the key belongs to another organization. List the keys for the right id |
| `403` `Only an owner can revoke an owner key` (or `rotate`) | An admin tried to act on an owner's key. Ask an owner |
| `401` `Invalid API key` | The key is wrong, was revoked or rotated, or the `bast_<prefix>_<secret>` was cut short |
| `404` on `POST /api/auth/roles` | `organizations` is on: roles come from memberships. Invite the user with a role |
| A role-guarded action refuses everyone | New users have no roles. Run `panther users:grant` |

## Related

- [The auth feature](../features/auth.md)
- [Protect an action](protect-an-action.md)
- [Testing auth, policies and tenancy](../testing/auth-and-tenancy.md#seed-users-organizations-and-api-keys)
- [Not in Bast yet](../project/not-yet.md)
