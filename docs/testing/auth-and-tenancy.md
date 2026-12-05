# Testing auth, policies and tenancy

Access rules are the part of an app that is most worth testing and easiest to get wrong. Bast makes
them testable at three levels: a policy as a plain function, an action with a chosen actor, and a
request with real credentials. This page assumes the fixtures from
[Testing a Bast app](index.md) and the `register` helper from [Testing over HTTP](http.md#get-a-token).

## What to expect: 401, 403 or 404

Which status a caller gets depends on the step of the [pipeline](../architecture/action-pipeline.md)
that stops them. Test each one you rely on.

| Situation | Status | `code` |
|---|---|---|
| Credentials are present but invalid or expired | 401 | `unauthenticated` |
| The record does not exist, is in another organization, or a scope hides it from this caller | 404 | `not_found` |
| The policy returned `False` (or your code raised `PolicyDenied`) | 403 | `forbidden` |
| The `X-Organization` header names an organization the user does not belong to | 403 | `forbidden` |
| No credentials at all, on an action whose policy needs a signed-in caller | 403 | `forbidden` |

The record is loaded (through the scopes) before its policy runs. So **404 means "for you, it does not
exist"** and **403 means "you can see it, but may not do this"**. A test that sees 404 where it
expected 403 has usually found a scope or an organization doing its job.

## Policies as functions

A policy is a function of `(actor, record)`, so test it with an `Actor` and an unsaved model. This
needs no app and no database:

```python
# tests/test_policies.py
from bast import Actor

from models.notes import Note
from policies.notes import can_edit

ADA = Actor("user", "1")
BOB = Actor("user", "2")
KEY_1 = Actor("api_key", "1")  # the same id as Ada, but an API key


def test_only_the_author_edits_an_unpinned_note() -> None:
    note = Note(notebook_id=1, title="Plan", author_id="1")
    assert can_edit(ADA, note)
    assert not can_edit(BOB, note)
    assert not can_edit(KEY_1, note)
    note.pinned = True
    assert not can_edit(ADA, note)
```

Cover the callers that are easy to forget: an API key whose id equals a user's, the anonymous
actor (`Actor("anonymous", None)`), and `None` as the record (what a `list` or `create` policy
receives). See [the rules that compare ids](../policies.md#scopes) for why the type must be checked
alongside the id. A system actor, `bast.system("name")`, holds every role (`actor.has_role(...)`
is true for any name), so a policy that only tests roles lets one through; test that you intend it.

A policy that is `async` (it queries the database) runs inside a context, so call it from a test that
has the `app` fixture, inside `async with bast.context(...)`.

## Policies and scopes through an action

`bast.run_action` runs the policy and the scopes as a real call would, for any actor you build. It
is the quickest way to see 404 and 403 side by side:

```python
# tests/test_auth_tenancy.py
import httpx
import pytest

import bast
from bast import Actor, Bast, NotFound, PolicyDenied

from models.notes import Note, Notebook
from tests.helpers import register


async def test_a_scope_hides_the_note_a_policy_would_refuse(app: Bast) -> None:
    """Bob is in the same organization as Ada, but a scope hides her note from him: 404, not 403."""
    async with bast.context(actor=bast.system("seed"), org=1):
        notebook = Notebook(name="Work")
        await notebook.save()
        await Note(notebook_id=notebook.id, title="Plan", author_id="1").save()
    get_note = next(s for s in app.specs if s.name == "get_note")
    update_note = next(s for s in app.specs if s.name == "update_note")
    ada, bob = Actor("user", "1"), Actor("user", "2")

    found = await bast.run_action(get_note, {"note_id": 1}, actor=ada, organization_id=1, via="internal")
    assert found.title == "Plan"

    with pytest.raises(NotFound):
        await bast.run_action(get_note, {"note_id": 1}, actor=bob, organization_id=1, via="internal")

    # Ada can see the note but not edit it once it is pinned: that is a policy, so 403.
    async with bast.context(actor=bast.system("seed"), org=1):
        note = await Note.find_or_fail(1)
        note.pinned = True
        await note.save()
    with pytest.raises(PolicyDenied):
        await bast.run_action(update_note, {"note_id": 1, "title": "Later"}, actor=ada, organization_id=1, via="internal")
```

The names come from the model: `expose = ["list", "get", "update"]` on `Note` generates `list_notes`,
`get_note` and `update_note`, and the record's id is the `note_id` input. A system actor
(`bast.system(...)`) skips scopes, so seed with one but test with the actor you mean.

## Status codes over HTTP

```python
async def test_no_credentials_is_401_for_a_bad_token_and_403_from_the_policy(client: httpx.AsyncClient) -> None:
    bad = await client.get("/api/notes", headers={"Authorization": "Bearer not-a-token"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "unauthenticated"

    anonymous = await client.get("/api/notes")  # no credentials at all: the policy decides
    assert anonymous.status_code == 403
    assert anonymous.json()["error"]["code"] == "forbidden"


async def test_a_pinned_note_is_403_not_404(client: httpx.AsyncClient) -> None:
    headers = await register(client, "ada@example.com", "Acme")
    await client.post("/api/notebooks", json={"name": "Work"}, headers=headers)
    await client.post("/api/notes", json={"notebook_id": 1, "title": "Plan"}, headers=headers)
    await client.post("/api/notes/1/pin", headers=headers)

    response = await client.patch("/api/notes/1", json={"title": "Later"}, headers=headers)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
```

An expired access token is also `401`, with the message `Invalid or expired access token`. To test
one, build the app with `Settings(access_token_ttl=-1, ...)`: every token it issues is already
expired. (Run that in a test of its own, with its own app fixture.)

## Organization isolation

With the `organizations` feature on, every query a caller makes is confined to the organization they
act in, named by the `X-Organization` header. A row in another organization is `NotFound`, before any
policy runs. Test that, with two organizations:

```python
async def test_another_organization_cannot_see_the_notebook(client: httpx.AsyncClient) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    bob = await register(client, "bob@example.com", "Beta")
    await client.post("/api/notebooks", json={"name": "Work"}, headers=ada)

    # Bob acts in his own organization: Ada's notebook does not exist for him.
    hidden = await client.get("/api/notebooks/1", headers=bob)
    assert hidden.status_code == 404
    assert hidden.json()["error"]["code"] == "not_found"
    assert (await client.get("/api/notebooks", headers=bob)).json()["items"] == []

    # He cannot act in hers either: he is not a member.
    borrowed = await client.get("/api/notebooks/1", headers={**bob, "X-Organization": ada["X-Organization"]})
    assert borrowed.status_code == 403
    assert borrowed.json()["error"]["message"] == "You are not a member of this organization"
```

Each call to `register` makes a new user and a new organization, so Ada and Bob start in
separate ones. The example uses notebooks because they have no scope: a `404` there is the organization
alone. For notes, Bob would also be hidden by the author scope.

The header has its own rules, worth one test each:

```python
async def test_the_organization_header_needs_credentials(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/notes", headers={"X-Organization": "1"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


async def test_a_malformed_organization_header_is_422(client: httpx.AsyncClient) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    response = await client.get("/api/notes", headers={**ada, "X-Organization": "abc"})
    assert response.status_code == 422
    assert response.json()["error"]["details"] == {"X-Organization": "Must be an integer"}
```

- A user who sends no header acts in no organization. Queries on organization models then find
  nothing, and an action that needs an organization (creating an API key, say) is refused.
- A `public` action ignores the header altogether.
- Without the `organizations` feature, a request that carries the header is refused with `422` (and
  the message `organizations are not enabled in this app`).

### In a context

`bast.context(org=...)` confines code the same way, which is how you check a query of your own:

```python
async def test_queries_are_confined_to_one_organization(client: httpx.AsyncClient) -> None:
    await register(client, "ada@example.com", "Acme")  # organization 1
    await register(client, "bob@example.com", "Beta")  # organization 2

    async with bast.context(actor=bast.system("test"), org=1):
        await Notebook(name="Work").save()

    async with bast.context(actor=bast.system("test"), org=2):
        assert await Notebook.find(1) is None
        assert await Notebook.query().count() == 0
    async with bast.context(actor=bast.system("test"), org=1):
        assert await Notebook.query().count() == 1
```

Even a system actor, which skips scopes, cannot read another organization's rows: scopes are policy,
the organization is isolation. See [Tenant isolation](../architecture/tenant-isolation.md).

## API keys

An API key is an actor of type `api_key` with one role, bound to one organization when
`organizations` is on. Create one through the API as an owner or admin and send it in `X-API-Key`:

```python
async def test_an_api_key_acts_in_its_own_organization(client: httpx.AsyncClient) -> None:
    ada = await register(client, "ada@example.com", "Acme")
    bob = await register(client, "bob@example.com", "Beta")
    await client.post("/api/notebooks", json={"name": "Work"}, headers=ada)
    created = await client.post("/api/auth/api-keys", json={"name": "ci", "role": "admin"}, headers=ada)
    assert created.status_code == 200
    key = {"X-API-Key": created.json()["api_key"]}

    listed = await client.get("/api/notebooks", headers=key)  # no X-Organization: the key has one
    assert [n["name"] for n in listed.json()["items"]] == ["Work"]

    # A note policy needs a person: the key may list notes (and sees none) but not create one.
    assert (await client.get("/api/notes", headers=key)).json()["items"] == []
    refused = await client.post("/api/notes", json={"notebook_id": 1, "title": "Plan"}, headers=key)
    assert refused.status_code == 403

    # Naming another organization is refused, and so is a key that does not exist.
    other = await client.get("/api/notebooks", headers={**key, "X-Organization": bob["X-Organization"]})
    assert other.status_code == 403
    assert (await client.get("/api/notebooks", headers={"X-API-Key": "bast_nope_nope"})).status_code == 401
```

The key's plaintext (`api_key` in the response) is shown once; a test reads it from the creation
response. Sending both `Authorization` and `X-API-Key` is a `422`, not a choice. See
[Manage API keys and roles](../how-to/api-keys-and-roles.md).

## Roles

Roles decide a lot of policies (`actor.has_role("manager")`). Test a role through the real flow when
the flow is part of what you ship, and through a built `Actor` when only the policy matters:

- **Without `organizations`:** `await bast.run_action(...)` with `Actor("user", "1", roles=frozenset({"manager"}))`,
  or, over HTTP, grant one with `POST /api/auth/roles` from an owner (the first owner comes from
  `panther users:grant`).
- **With `organizations`:** a role belongs to a membership. The user who registered is the `owner`
  of the organization they created, so `register` already gives you an owner; invite others with
  `POST /api/auth/invitations` (a message to the `outbox` carries the token).

## Related

- [Testing a Bast app](index.md)
- [Testing over HTTP](http.md)
- [Policies](../policies.md)
- [Protect an action](../how-to/protect-an-action.md)
