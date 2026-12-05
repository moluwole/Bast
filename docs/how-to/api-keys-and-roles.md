# Manage API keys and roles

An API key lets a program call your app without a person's password. A role is a name your policies ask
about (`actor.has_role("manager")`). This page bootstraps the first owner, creates and uses an API key,
assigns roles, and revokes a key. Bast has **no revoke endpoint yet**: the last section shows what to
do instead.

## Before you start

- An app with `database` and `auth` on. The `organizations` feature changes how roles work, and each
  step says where.
- A registered user to make the first owner. Register one with `POST /api/auth/register` (a password of
  at least 12 characters). Without `organizations`, a new user has **no roles**, so nobody can do
  anything role-guarded yet.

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
    {"id":3,"name":"ci","prefix":"olrwkFM5","role":"clerk","api_key":"bast_olrwkFM5_..."}
    ```

    - **The key is shown once**, in `api_key`. Bast stores only a hash, so a lost key cannot be shown
      again: create another.
    - With `organizations` on, send `X-Organization` too (the example does; leave the header out when the
      feature is off). Without it the owner acts in no organization and gets `403`. The key is bound to that organization, and
      naming another one with it is refused.
    - An owner may grant any role, an admin any role except `owner` (`Only an owner can grant the owner
      role`). A role name is a lower-case letter, then letters, digits, `_` or `-`, at most 64.
    - The policy is `api_keys.create`: owner or admin. A caller with another role gets `403`.

3. **Use the key.** Send it in `X-API-Key`, instead of a bearer token:

    ```sh
    curl -s localhost:8000/api/notebooks -H "X-API-Key: $API_KEY"
    ```

    Sending both `Authorization` and `X-API-Key` is refused, not resolved:

    ```json
    {"error":{"code":"validation_error","message":"Send either an Authorization header or an X-API-Key header, not both","details":null}}
    ```

    A key acts as an actor of type `api_key` with its one role. It is not a user: a policy that needs a
    person (`actor.type == "user"`) refuses it. An API key can create no API keys unless its role is
    owner or admin:

    ```json
    {"error":{"code":"forbidden","message":"You are not allowed to do this","details":null}}
    ```

4. **Assign a role to a user** (without `organizations`). An owner, or an admin for any role but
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

    The invitee sends the token from the mail to `POST /api/auth/invitations/accept`. The `mail`
    feature must be on to deliver it. See [the organizations feature](../features/organizations.md).

5. **Use the role in a policy:**

    ```python
    # policies/notes.py
    from bast import Actor, policy


    @policy("notebooks.archive")
    def managers_archive(actor: Actor, notebook: object | None) -> bool:
        return actor.has_role("owner") or actor.has_role("manager")
    ```

    A system actor holds every role. See [Protect an action](protect-an-action.md).

## Revoke an API key

There is no endpoint to revoke a key yet; a revocation action is planned. Today, delete the key's row. A deleted key is refused on its next use. List the keys, then delete one,
in a script run from the project root (see [Write scripts and seeds](scripts-and-seeds.md)):

```python
# list_keys.py
import asyncio

import bast
from bast.auth.models import ApiKey

from app import app


async def main() -> None:
    async with bast.context(actor=bast.system("ops"), org=None):
        for key in await ApiKey.query().order_by("id").get():
            print(key.id, key.name, key.role, key.prefix, key.last_used_at)
    await app.database.engine.dispose()


asyncio.run(main())
```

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
PYTHONPATH=. python list_keys.py
PYTHONPATH=. python revoke.py 3
```

```text
2 gql viewer BqFctd7W None
3 ci clerk olrwkFM5 None
```

After the delete, the key answers `401`:

```json
{"error":{"code":"unauthenticated","message":"Invalid API key","details":null}}
```

`prefix` is the middle part of the key, `bast_<prefix>_<secret>`, so a key's id is found from the
prefix the owner still has. With `audit` on, the context that deleted the row is audited under its label.

## What a sign-out does not end

Logging a user out, or a password reset, ends their sessions but **not their API keys**, which are not
tied to sessions. Queued jobs also keep running as the user who queued them while the account exists and
is active. To stop a user's jobs, deactivate the account or remove the membership.

## Verify

- `panther users:grant` prints `Granted <role> to <email>`.
- The key creation response has an `api_key` that starts with `bast_`, and a call with it as
  `X-API-Key` answers `200`.
- After revoking, the same call answers `401` `Invalid API key`.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `403 forbidden` creating a key | With `organizations` on: no `X-Organization` header, so the caller acts in no organization and holds no role. Otherwise the caller is not an owner or admin: grant a role first (step 1) |
| `Only an owner can grant the owner role` | An admin tried to grant `owner` |
| `422` with a role-name message | A role name is a lower-case letter, then letters, digits, `_` or `-` |
| `422` `Send either an Authorization header or an X-API-Key header, not both` | Send one credential |
| `401` `Invalid API key` | The key is wrong, was deleted, or the `bast_<prefix>_<secret>` was cut short |
| `404` on `POST /api/auth/roles` | `organizations` is on: roles come from memberships. Invite the user with a role |
| A role-guarded action refuses everyone | New users have no roles. Run `panther users:grant` |

## Related

- [The auth feature](../features/auth.md)
- [Protect an action](protect-an-action.md)
- [Testing auth, policies and tenancy](../testing/auth-and-tenancy.md#who-is-calling)
- [Not in Bast yet](../project/not-yet.md)
