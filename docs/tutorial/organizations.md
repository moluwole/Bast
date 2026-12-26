# Teams

!!! note "Where we are in the notes app"
    **Start:** the end of [Validation and errors](validation-and-errors.md): the `database` and `auth`
    features are on, Ada and Bob are registered, and Ada has notes. **End of this page:** the
    `organizations` and `mail` features are on. Ada, Bob and the notes belong to an organization called
    Acme, notebooks are shared inside it, notes stay private to their author, and Ada can invite a new
    member by email. Arriving here first? Follow chapters 1 to 5 (about fifteen minutes), or copy
    [`examples/notes`](https://github.com/moluwole/Bast/tree/main/examples/notes) and read this
    chapter against it.

!!! tip "A `401` on a call that used to work?"
    Access tokens last 15 minutes. Run the `TOKEN=` and `AUTH=` lines again (below, they gain a
    header).

So far every user of the notes app sees the same notebooks. A real team wants a space of its own: its
notebooks, its people, and nothing leaking in from other teams. Bast calls that space an
**organization**. In this chapter you turn the feature on in an app that already has data, which is
the part most guides skip.

## What an organization changes

With the `organizations` feature on:

- Every model gets an `organization_id` column, set from the request when a row is saved, and every
  query is limited to the organization of the request. Another organization's row is `404`, before
  any policy runs.
- A request names its organization with the `X-Organization` header. The caller must be a member of it.
- A user's **role** (`owner`, `admin`, `member`, or a name you choose) belongs to a membership, so Ada can
  be an owner in one organization and a member in another.
- Registering creates an organization too, and makes the new user its owner.

[Organizations](../features/organizations.md) covers the feature in full. Here you turn it on.

## Turn it on

Add `organizations` to `config/app.py`. Invitations are sent by email, so the app also needs the
`mail` feature; Bast will not serve the invite action without it.

```python
# config/app.py
features: list[str] = ["database", "auth", "organizations", "mail"]
```

The tables already hold rows (Ada's notebook and notes), and every row needs an organization now.
`panther migration:create` knows that and refuses to guess:

```sh
panther migration:create -m teams
```

```text
Error: Turning on organizations for existing tables needs a backfill: run 'panther organizations:backfill --name <organization name>'
```

The backfill command writes a migration that creates one organization, moves every existing row and
every user into it, and makes `organization_id` required:

```sh
panther organizations:backfill --name "Acme"
```

```text
Generating .../migrations/versions/20261205_64ca641fce4d_organizations_backfill.py ...  done
Created migrations/versions/20261205_64ca641fce4d_organizations_backfill.py
Every existing row and user moves into the organization 'Acme' (acme).
Review it, then run `panther migration:run`.
```

Read the file it wrote before running it. Then apply it:

```sh
panther migration:run
```

```text
Migrated to head
```

Every user in the database became a **member** of Acme, because the app had no roles before. Nobody
owns it yet. Make Ada the owner, with the organization's slug:

```sh
panther users:grant ada@example.com owner --organization acme
```

```text
Granted owner to ada@example.com in acme
```

If your app starts empty, none of this is needed: turn the feature on before the first migration and
register users afterwards.

## Name the organization in every call

Calls now carry the organization. Update the `AUTH` array from
[Configuration](../configuration.md#turning-on-the-database-and-sign-in) with one more header (the
organization's id is `1`):

```sh
TOKEN=$(curl -s localhost:8000/api/auth/login -H 'content-type: application/json' \
  -d '{"email":"ada@example.com","password":"correct horse battery"}' | jq -r .access_token)
AUTH=(-H "Authorization: Bearer $TOKEN" -H 'X-Organization: 1' -H 'content-type: application/json')
```

Ada's notes are still there, now with their organization:

```sh
curl -s localhost:8000/api/notes "${AUTH[@]}" | jq -c '.items | map({id, title, organization_id})'
```

```json
[{"id":1,"title":"Plan the week","organization_id":1},{"id":2,"title":"Groceries","organization_id":1},{"id":3,"title":"Two","organization_id":1},{"id":4,"title":"Three","organization_id":1},{"id":5,"title":"Four","organization_id":1}]
```

A call without the header is refused, because notes now belong to an organization:

```sh
curl -s -w ' [%{http_code}]\n' localhost:8000/api/notes -H "Authorization: Bearer $TOKEN"
```

```text
{"error":{"code":"organization_required","message":"This action needs an organization: send the X-Organization header","details":null}} [403]
```

Name an organization you do not belong to, and the call is refused before anything runs:

```text
{"error":{"code":"forbidden","message":"You are not a member of this organization","details":null}} [403]
```

(`X-Organization: abc` is a `422`: the header must be an integer id.)

Registering also changes. It needs an `organization_name`, and a user who registers gets an
organization of their own:

=== "REST"

    ```sh
    curl -s localhost:8000/api/auth/register -H 'content-type: application/json' \
      -d '{"email":"dee@example.com","password":"yet another passphrase","name":"Dee","organization_name":"Dee Co"}' \
      | jq -c 'del(.access_token, .refresh_token)'
    ```

    ```json
    {"token_type":"bearer","organization_id":2}
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql -H 'content-type: application/json' \
      -d '{"query":"mutation { register(email: \"eve@example.com\", password: \"correct horse battery\", name: \"Eve\", organizationName: \"Eve Co\") }"}' \
      | jq -c '{organization_id: .data.register.organization_id}'
    ```

    ```json
    {"organization_id":3}
    ```

Without `organization_name`, registering is a `422` (`"details":{"organization_name":[{"code":"missing","message":"Field required"}]}`).

## Isolation, shown

Dee is in organization 2. She cannot see Acme's notebook, even by id:

```sh
DEE=$(curl -s localhost:8000/api/auth/login -H 'content-type: application/json' \
  -d '{"email":"dee@example.com","password":"yet another passphrase"}' | jq -r .access_token)
curl -s -w ' [%{http_code}]\n' localhost:8000/api/notebooks/1 \
  -H "Authorization: Bearer $DEE" -H 'X-Organization: 2'
```

```text
{"error":{"code":"not_found","message":"Notebook not found","details":null}} [404]
```

It is `404`, not `403`: for Dee, Acme's notebook does not exist. Your policies never check the
organization, because Bast has already removed everyone else's rows from every query.

## Roles: who may create a notebook

Organizations give you roles, so use one. Until now every signed-in user could create a notebook.
Let only owners and admins do that. In `policies/notes.py`, take `"notebooks.create"` out of the
list of names that use `signed_in`, and add this to the same file (it needs no new imports: `Actor`
and `Any` are already imported there):

```python
--8<-- "examples/notes/policies/notes.py:managers"
```

`actor.has_role(...)` answers for the organization of the current request. Restart the server, and
try as Bob, who is a member:

```sh
BOB=$(curl -s localhost:8000/api/auth/login -H 'content-type: application/json' \
  -d '{"email":"bob@example.com","password":"another good passphrase"}' | jq -r .access_token)
BOBAUTH=(-H "Authorization: Bearer $BOB" -H 'X-Organization: 1' -H 'content-type: application/json')
curl -s -w ' [%{http_code}]\n' localhost:8000/api/notebooks "${BOBAUTH[@]}" -d '{"name":"Bobs"}'
curl -s localhost:8000/api/notebooks "${BOBAUTH[@]}"
curl -s localhost:8000/api/notes "${BOBAUTH[@]}"
```

```text
{"error":{"code":"forbidden","message":"You are not allowed to do this","details":null}} [403]
{"items":[{"id":1,"name":"Work","organization_id":1,"created_at":"...","updated_at":"..."}],"next_cursor":null}
{"items":[],"next_cursor":null}
```

Bob cannot create a notebook, can read Acme's shared one, and sees none of Ada's notes: the
`own_notes_only` scope from [Policies](../policies.md#scopes) still applies inside the
organization. Ada, the owner, can create one:

=== "REST"

    ```sh
    curl -s localhost:8000/api/notebooks "${AUTH[@]}" -d '{"name":"Home"}'
    ```

    ```json
    {"id":2,"name":"Home","organization_id":1,"created_at":"...","updated_at":"..."}
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"mutation { createNotebook(name: \"Home\") { id name organizationId } }"}'
    ```

    ```json
    {"data":{"createNotebook":{"id":2,"name":"Home","organizationId":1}}}
    ```

## Invite a member

Owners and admins can invite someone by email. The invitation holds a one-time token, and Bast sends
it by mail. The `mail` feature needs a **mailer**: a named way to send. With none configured it uses
`console`, which sends nothing and does not even log a message's body (bodies hold tokens), so you
could not read the invitation. For development, the notes app writes each message to a file. That
takes a small custom **transport**, the class a mailer sends through:

```python title="mailers/outbox.py"
--8<-- "examples/notes/mailers/outbox.py"
```

A transport has two methods, `send` and `close`; see [Write a mail transport](../how-to/mail-transport.md)
for the rules. Make the name `outbox` known before the app is built, by registering it in `app.py`.
Bast builds its mailers when the app is built, so the registration has to come first:

```python title="app.py"
from bast import Bast
from bast.mail import register_transport

from mailers.outbox import make_file_transport

# The mailers are built when the app is, so register the transport first.
register_transport("outbox", make_file_transport)

app = Bast(modules=["models", "policies", "actions"])
```

Then name the mailer in `config/mail.py`, and make it the default in `.env`. `MAIL_MAILER` must name
one of the mailers in that file:

```python title="config/mail.py"
from typing import Any

mailers: dict[str, dict[str, Any]] = {
    "console": {"transport": "console"},  # records messages and logs their recipients and subject
    "memory": {"transport": "memory"},  # keeps messages for tests
    # The development transport in mailers/outbox.py: one file per message in outbox/.
    "outbox": {"transport": "outbox", "directory": "outbox", "from": "Notes <notes@example.com>"},
}
```

```sh
echo 'MAIL_MAILER=outbox' >> .env
```

(The finished app's `config/mail.py` also imports `get_settings` and adds an `smtp` mailer for
production; [Shipping](shipping.md) adds that.) Restart the server, and invite Carol:

=== "REST"

    ```sh
    curl -s -w ' [%{http_code}]\n' localhost:8000/api/auth/invitations "${AUTH[@]}" \
      -d '{"email":"carol@example.com","role":"member"}'
    ```

    ```text
    {"id":1,"email":"carol@example.com","role":"member","expires_at":"2026-12-11T23:48:56.518429+00:00"} [200]
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"mutation { inviteMember(email: \"carol2@example.com\", role: \"member\") }"}'
    ```

    ```json
    {"data":{"inviteMember":{"id":2,"email":"carol2@example.com","role":"member","expires_at":"2026-12-11T23:48:57.553097+00:00"}}}
    ```

The mail is a file in `outbox/`:

```sh
cat outbox/*.txt | head -9
```

```text
From: Notes <notes@example.com>
To: carol@example.com
Subject: You are invited to join Acme

You have been invited to join Acme as member. To accept, use this invitation
token: X3uLEtkpJF85St_UeOCJtnVcQSJbbTM_ysm92PXkhck

It expires in 7 days.
```

Only people who may invite can invite: Bob's attempt is `403`. Carol accepts with the token. She has
no account yet, so she gives a password and a name, and the account is created with the invitation:

```sh
curl -s -w ' [%{http_code}]\n' localhost:8000/api/auth/invitations/accept -H 'content-type: application/json' \
  -d '{"token":"X3uLEtkpJF85St_UeOCJtnVcQSJbbTM_ysm92PXkhck","password":"carol passphrase one","name":"Carol"}'
```

```text
{"ok":true,"organization_id":1} [200]
```

If Carol already had an account at that address, the token alone would not be enough. She would sign in
as that account and send its bearer token, or send its `password` (no `name` needed). Use your own token
from `outbox/`. The token works once, and it expires after seven days. Using it a
second time is refused:

```text
{"error":{"code":"validation_error","message":"Invalid or expired invitation","details":{"token":[{"code":"invalid_or_expired","message":"Invalid or expired"}]}}} [422]
```

Carol can now log in and list Acme's notebooks:

```sh
CAROL=$(curl -s localhost:8000/api/auth/login -H 'content-type: application/json' \
  -d '{"email":"carol@example.com","password":"carol passphrase one"}' | jq -r .access_token)
curl -s localhost:8000/api/notebooks -H "Authorization: Bearer $CAROL" -H 'X-Organization: 1' | jq -c '.items | map(.name)'
```

```json
["Work","Home"]
```

!!! note "Mail is sent in the request, for now"
    The app has no `jobs` feature yet, so Bast sends the mail itself, right after the invitation
    commits, and the request waits for it. A failed send is logged and not retried. The next
    chapter moves mail onto a queue.

## The notes app so far

```text
notes/
├── app.py                  registers the "outbox" transport, then Bast(modules=[...])
├── config/app.py           features = ["database", "auth", "organizations", "mail"]
├── config/mail.py          console, memory and outbox mailers
├── mailers/outbox.py       the development transport
├── policies/notes.py       notebooks.create needs owner or admin (is_manager)
├── .env                    MAIL_MAILER=outbox
├── outbox/                 one file per mail (add it to .gitignore)
└── migrations/             initial, notes, organizations_backfill
```

Ada is the owner of Acme, Bob and Carol are members, and Dee has an organization of her own.

**Next:** [Background work](background-work.md) turns on `jobs`, so a note can mail its author without
making the request wait.
