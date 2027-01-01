# Policies

!!! note "Where we are in the notes app"
    **Start:** the end of [Actions](actions.md): notes are created with an author, pinned and counted,
    and every policy lets any signed-in user through. **End of this page:** people see and edit only
    their own notes, a pinned note is locked, and the rules have tests. Arriving here first? The
    start state is the end of [Actions](actions.md): `actions/notes.py` and `actions/pin_note.py`
    are there in full, and the models and first policies are in [Models](models.md#defining-a-model).

!!! tip "A `401` on a call that used to work?"
    Access tokens last 15 minutes. Run the `TOKEN=` and `AUTH=` lines from
    [Configuration](configuration.md#turning-on-the-database-and-sign-in) again for a fresh one.

A **policy** is a named rule that answers one question: *may this caller do this, to this record?*
Every action names a policy, and so does every model operation you expose. Bast checks the policy
on every call, whether it comes in over REST or GraphQL, before your code runs. That means a rule
is written once, in one place, and cannot be skipped by calling the API a different way.

Policies live in `policies/`. Every file there is imported when the app starts.

## Writing a policy

A policy is a function of the caller and the record that returns `True` (allowed) or `False`
(refused), registered under a name with `@policy`:

```python
from bast import Actor, policy

from models.notes import Note


@policy("notes.update")
def can_edit(actor: Actor, note: Note | None) -> bool:
    """The author, while the note is not pinned."""
    return note is not None and note.author_id == actor.id and not note.pinned
```

- **`actor`** is who is calling; see [The actor](#the-actor).
- **`record`** is what is being acted on. For a `get`, `update` or `delete`, and for an action
  with a record parameter, it is the loaded record. For a `list`, a `create`, or an action without
  a record parameter, it is `None`, so write `Note | None` and handle `None`. An action's record is
  its *first* record parameter, whatever the policy is called: `CreateNote` uses `notes.create`, but
  the record its policy gets is the `notebook`.
- **Return a real `bool`.** Anything else, even a truthy value, stops the call with a configuration
  error, so a typo can never quietly let people in.
- **It may be `async`** when the rule needs the database. It runs inside the call's context, so
  model queries work in it.
- **A name is registered once.** Registering the same name twice stops the app (see
  [Common errors](#common-errors)). To use one function under several names, call `policy(name)`
  as a function: `policy("notes.get")(owns)`.

You can also generate a policy file:

```sh
panther create:policy PinNote
```

This writes `policies/pin_note.py` with a policy named `notes.pin` that allows any signed-in
caller. Read the `@policy("...")` line it writes, and tighten the rule before you ship.

### Built-in policies

| Name | Allows |
|---|---|
| `public` | everyone, signed in or not. A `public` action also ignores the organization header |
| `authenticated` | any caller who is not anonymous |
| `email.verified` | a user whose email counts as verified, and a system actor. API keys, the anonymous actor, and an inactive or soft-deleted user are denied. A user whose `email_verified` is NULL counts as verified. See [email verification](features/auth.md#email-verification) |

Features register a few more for their own actions, such as `jobs.view` from `jobs` and `mcp_tokens.manage` (any
signed-in user, for their own [personal MCP tokens](features/mcp-tokens.md)) from `mcp` with `auth`. You do not write
those. The ones for members, invitations, API keys and roles have a default that you can
[replace with your own](#replacing-basts-own-policies).

### Every name must exist

When the app starts, Bast collects every policy name that your actions and exposed models use. If
any is missing, it refuses to start and lists them all at once:

```text
ConfigurationError: Unregistered policies: notes.get, notes.update. Register each with @bast.policy("<name>") (or run 'panther create:policy <Name>')
```

### Naming

Names are just strings, but sticking to one pattern keeps them easy to find:

- **Exposed model operations** must be named `<plural>.<operation>`: `notes.list`, `notes.get`,
  `notes.create`, `notes.update`, `notes.delete`. `<plural>` is the model's `Meta.plural`.
- **Actions** are best named `<plural noun>.<verb>`: `notes.pin`, `orders.approve`. This is what
  `create:action` and `create:policy` generate.

## The actor

`actor` (also `ctx.actor` in an action) describes the caller:

| Member | Meaning |
|---|---|
| `actor.type` | `"user"` (signed in with an access token, or an AI client acting for a user with a personal MCP token), `"api_key"` (an `X-API-Key` header), `"system"` (your own code, `bast.system("name")`), `"anonymous"` (no credentials), or `"agent"` (reserved and unused: a tool call over [MCP](features/mcp.md) keeps the caller's own actor type: `"user"` for a person and for their [personal MCP token](features/mcp-tokens.md), `"api_key"` for a key; so a policy cannot tell an agent from its user, and gives it exactly the user's rights) |
| `actor.id` | The user's or API key's id, as a string (`"1"`). `None` when anonymous |
| `actor.roles` | The caller's roles |
| `actor.has_role("manager")` | Whether the caller holds that role. A system actor holds every role |

Roles come from the `auth` feature. Without `organizations`, they are app-wide. `POST
/api/auth/roles` assigns one, and so does `panther users:grant EMAIL ROLE` from the command line.
With `organizations`, a role belongs to one organization; see [Organizations](#organizations).

For example, if `Notebook` also exposed `delete`:

```python
from bast import Actor, policy

from models.notes import Notebook


@policy("notebooks.delete")
def managers_delete(actor: Actor, notebook: Notebook | None) -> bool:
    return actor.has_role("owner") or actor.has_role("manager")
```

## The notes app's rules

The notes app needs these rules:

- **Anyone signed in** may list and count notes (they see only their own) and use notebooks.
- **Only people** may write notes: a user signed in with a token, not an API key. A note's
  `author_id` is a user's id.
- **Only the author** may read or pin a note.
- **Only the author** may edit a note, and only while it is not pinned.
- **People see only their own notes**, in lists and counts too.

The last rule is not about one record, but about which records a caller can see at all. That is
what a **scope** is for (next section). Here is the whole file. It replaces both
`policies/notes.py` and the generated `policies/pin_note.py`, so **delete `policies/pin_note.py`**:

```python
# policies/notes.py
from typing import Any

from bast import Actor, Query, policy, scope

from models.notes import Note


def signed_in(actor: Actor, record: Any | None = None) -> bool:
    """Anyone who is signed in: a user or an API key."""
    return actor.type != "anonymous"


def is_user(actor: Actor, record: Any | None = None) -> bool:
    """A person signed in with a token (not an API key, a system actor or an anonymous caller)."""
    return actor.type == "user"


for name in ["notebooks.list", "notebooks.get", "notebooks.create", "notes.list", "notes.count"]:
    policy(name)(signed_in)

policy("notes.create")(is_user)


def owns(actor: Actor, note: Note | None) -> bool:
    """The note's author: a user whose id is the note's author_id."""
    return is_user(actor) and note is not None and note.author_id == actor.id


policy("notes.get")(owns)
policy("notes.pin")(owns)


@policy("notes.update")
def can_edit(actor: Actor, note: Note | None) -> bool:
    """The author, while the note is not pinned."""
    return owns(actor, note) and note is not None and not note.pinned


@scope(Note)
def own_notes_only(actor: Actor, query: Query[Note]) -> Query[Note]:
    """People see only the notes they wrote; API keys and anonymous callers see none."""
    if not is_user(actor):
        return query.where(id__in=[])
    return query.where(author_id=actor.id)
```

Notebooks have no owner and no scope, so they are **shared**: every signed-in caller sees every
notebook, and in this app anyone can register. Keep private things out of notebook names. To make
notebooks private as well, give `Notebook` a read-only `owner_id` and a scope like the one on
`Note`.

If you leave `policies/pin_note.py` in place, `notes.pin` is registered twice and the app will not
start:

```text
ConfigurationError: Policy 'notes.pin' is already registered
```

## Scopes

A policy decides about one call. A **scope** decides which rows a caller can see at all. `@scope(Model)`
registers a function that narrows every query on that model for the given actor:

- **Lists, counts and record loads all apply it.** That covers `GET /api/notes`, `CountNotes`'s
  `Note.query().count()`, and the note that `PinNote` or `PATCH /api/notes/{id}` loads.
- **A hidden row does not exist** as far as that caller is concerned. Reading or acting on one is
  `404 not_found`, not `403`, so the response does not even reveal that the row exists.
- **A scope can only narrow.** It must return the query it was given, with conditions added. Those are
  about the model's own fields: a scope cannot [filter by a relation](orm/queries.md#filter-by-a-relation).
- **Several scopes on one model all apply.**
- **System actors (`bast.system(...)`) bypass scopes**, so scripts and jobs can see everything they
  need. Bypassing a scope is not bypassing a policy: `is_user` and `owns` refuse a system actor, so
  running `PinNote` or `CreateNote` as one is a 403. A script that must write notes saves `Note(...)`
  directly inside `bast.context(actor=bast.system("seed"), org=None)`. Do not relax the rules for it.

With the scope in place, a second user, Bob, sees nothing of Ada's. Restart the server, then register
Bob and keep his token:

```sh
curl -s localhost:8000/api/auth/register -H 'content-type: application/json' \
  -d '{"email":"bob@example.com","password":"another good passphrase","name":"Bob"}' > /dev/null
BOB=$(curl -s localhost:8000/api/auth/login -H 'content-type: application/json' \
  -d '{"email":"bob@example.com","password":"another good passphrase"}' | jq -r .access_token)
```

```sh
curl -s localhost:8000/api/notes/1 -H "Authorization: Bearer $BOB"
```

```json
{"error":{"code":"not_found","message":"Note not found","details":null}}
```

```sh
curl -s localhost:8000/api/notes -H "Authorization: Bearer $BOB"
```

```json
{"items":[],"next_cursor":null}
```

`POST /api/count-notes` answers `{"notes":0}` for Bob, and pinning Ada's note is a 404 as well.

The scope also narrows the queries in your own actions. `CreateNote`'s duplicate-title check now
sees only the caller's notes, so Ada and Bob can each have a note called "Plan the week" in the
same notebook. Here that is what we want, because titles only need to be unique for one author.

!!! warning "Rules that compare ids must check the actor's type"
    `actor.id` identifies a caller only together with `actor.type`:

    - **User ids and API key ids are counted separately**, both from 1. If the rules compared
      only ids, an API key with id `"2"` would pass for user 2: it could read, edit and pin user
      2's notes, and the notes it created would show up as theirs.
    - **An anonymous caller's `actor.id` is `None`.** `where(author_id=None)` means
      `author_id IS NULL`, so the scope would *reveal* every note that has no author (one saved by a
      script, say) to anyone without a token. `note.author_id == actor.id` would be `None == None`,
      so `owns` would *allow* reading, editing and pinning those notes.

    Records are loaded before the policy runs. A row that the scope wrongly reveals is therefore
    protected only by the policy, so write both defensively. That is why `owns` starts with
    `is_user(actor)`, why the scope returns `query.where(id__in=[])` (no rows) for anyone who is
    not a user, and why only users may create notes.

## When access is refused

Ada's own note is pinned, so editing it is refused by `can_edit`:

```sh
curl -s -X PATCH localhost:8000/api/notes/1 "${AUTH[@]}" -d '{"title":"Plan next week"}'
```

```json
{"error":{"code":"forbidden","message":"You are not allowed to do this","details":null}}
```

Each kind of refusal has its own status. Which one a caller gets depends on the step of the
pipeline that stops them:

| Situation | Status | `code` | Audited (with `audit` on) |
|---|---|---|---|
| Credentials present but invalid | 401 | `unauthenticated` | yes, as denied |
| A token that was valid and has expired | 401 | `session_expired` | yes, as denied |
| The record does not exist, is in another organization, or a scope hides it from this caller | 404 | `not_found` | no (nothing was attempted) |
| The policy returned `False` | 403 | `forbidden` | yes, as denied |
| Your code raised `PolicyDenied` | 403 | `forbidden` | yes, as denied |
| Your policy raised a subclass of `PolicyDenied` with its own `code` | its own (403 unless the class sets `status`) | its own | yes, as denied, with the class name |

"Audited" applies to actions that change data, and to read-only ones that set `audit_reads = True`.
A refused call writes nothing and delivers no events.

The record is loaded, through the scopes, before the policy runs. So **404 means "for you, it does
not exist"**, and **403 means "you can see it, but you may not do this"**. In the notes app:

| Caller | `GET`, `PATCH` or pin on Ada's note 1 | List, create or count |
|---|---|---|
| Ada (the author) | 200; 403 for `PATCH`, because it is pinned | 200 |
| Bob (another user) | 404: the scope hides it, so `owns` never runs | 200 (he sees only his own) |
| An API key (even one whose id is `"1"`) | 404: the scope hides every note from non-users | 200 with no notes for list and count; 403 for create (`is_user` refuses) |
| No token | 404: the scope hides every note | 403: `signed_in` refuses list and count, `is_user` refuses create (404 if the notebook does not exist, because it is loaded first) |
| An expired or invalid token | 401 | 401 (`session_expired` for an expired one) |

### Refusing with your own code

A policy that returns `False` is a `403` `forbidden`. To tell a client why, raise a subclass of
`PolicyDenied` with a `code` and a `default_message` of your own:

```python
from bast import Actor, policy
from bast.errors import PolicyDenied


class EmailNotVerified(PolicyDenied):
    code = "EMAIL_NOT_VERIFIED"
    default_message = "Verify your email address first"


@policy("billing.verified")
def verified(actor: Actor, record: object | None) -> bool:
    if "verified" not in actor.roles:
        raise EmailNotVerified()
    return True
```

Every door sends the status, the code and the message as they are: a `403` with `EMAIL_NOT_VERIFIED` over
REST, GraphQL and MCP, and the same code in a realtime error frame. The call is audited as `denied`, with
the class name. A job guarded by the policy is parked as `denied` and not retried, and a
[GraphQL subscription](features/graphql-subscriptions.md) push guarded by it is not delivered. Any other
exception a policy raises is still an error, not a refusal. See [Errors](reference/errors.md#your-own-codes).

### Checking a policy yourself

Inside an action, check any policy by name with `policies.check`. It raises `PolicyDenied` (403) when
the answer is no. Use it for a second record parameter, or for a rule that depends on the input:

```python
from bast import policies

await policies.check("notebooks.get", ctx.actor, notebook)
```

### Replacing Bast's own policies

Bast's actions for members, invitations, API keys and app-wide roles let an **owner or admin** through. If your app
has roles of its own, register your own policy under the same name and it takes the place of Bast's, on every door.
Leave a name alone and it stays "owner or admin".

| Name | Asked by |
|---|---|
| `members.invite` | inviting someone, and resending, editing or cancelling an invitation |
| `members.manage` | listing, removing, suspending and reinstating members, and listing invitations |
| `api_keys.create` | creating an API key |
| `api_keys.manage` | listing, revoking and rotating API keys |
| `roles.assign` | assigning an app-wide role (without `organizations`) |

These say who may use an action. Two more say **how far** that person may go, and you can replace them too:

| Name | Record it gets | Question | Without your own |
|---|---|---|---|
| `roles.grant` | the role's name | May this caller hand out this role? | an owner or admin: any role (`owner` only for an owner). Anyone else: only a role they hold |
| `members.act_on` | the `Membership` | May this caller remove, suspend or reinstate this person? | an owner or admin: anyone. Anyone else: only people with a role they hold |

!!! warning "Replacing `members.invite` alone is not enough"
    `roles.grant` still decides **which** roles an invitation may give. A team lead you let in with `members.invite`
    can invite other team leads, and is refused everyone else (`403` `Your role cannot grant this role`), plain
    members included, until your `roles.grant` says otherwise. Bast does not know how your app ranks its roles, so it
    allows only what it can tell is not a step up. The same goes for `members.manage` and `members.act_on`.

In this app a team lead may invite plain members, and remove or suspend them, but not touch an admin or another lead:

```python title="policies/team.py"
from bast import Actor, policy
from bast.organizations import Membership


def is_manager(actor: Actor) -> bool:
    return actor.has_role("owner") or actor.has_role("admin")


# Who may use the actions.
@policy("members.invite")
def may_invite(actor: Actor, record: object | None) -> bool:
    return is_manager(actor) or actor.has_role("team_lead")


@policy("members.manage")
def may_manage(actor: Actor, record: object | None) -> bool:
    return is_manager(actor) or actor.has_role("team_lead")


# How far they may go.
@policy("roles.grant")
def may_grant(actor: Actor, role: str | None) -> bool:
    return is_manager(actor) or (actor.has_role("team_lead") and role == "member")


@policy("members.act_on")
def may_act_on(actor: Actor, membership: Membership | None) -> bool:
    if membership is None:
        return False
    return is_manager(actor) or (actor.has_role("team_lead") and membership.role == "member")
```

- **`roles.grant` is asked whenever a role changes hands:** an invitation, a resend, an edit (about both roles), a cancel, a new, rotated or
  revoked API key, and an assigned role. So someone who may not give a role cannot cancel an invitation to it or
  revoke a key with it either.
- **Both are asked about owners and admins too.** Return `False` for them to protect a role you rank above `admin`.
- **The owner rules are not yours to change.** Whatever your policies answer, only an owner can grant `owner`, remove an
  owner, or revoke or rotate an owner's key. No owner can be suspended, an organization keeps its last owner, and
  nobody can remove or suspend themselves. Two things are not on that list, so policies that answer `True` to everyone
  allow them: cancelling an invitation to `owner`, and reinstating a suspended owner.
- **Your own subclasses of these actions ask them too,** whatever `policy` you give them, as long as they keep Bast's
  `handle` or call `super().handle(...)`. One that replaces `handle` skips these checks, and Bast's owner rules.
- **Suspending or removing someone also cancels the open invitations they sent,** whatever role those are for.
  `roles.grant` is not asked about them.
- **A suspension holds only against people who may not undo it.** By default two team leads you let in with
  `members.manage` can reinstate each other. An API key outlives the suspension or removal of whoever made it, and Bast
  does not record who that was: a lead who kept a `team_lead` key can use it to reinstate themselves, or to invite
  themselves back. Revoke that role's keys when you suspend or remove someone, or refuse API keys in your policies
  (`actor.type == "api_key"`).
- **The two lists are all or nothing.** `members.manage` opens the whole list of members and of invitations, with
  every email address.
- **An API key or an agent is asked the same way** as a person, by the roles it holds.
- **They may be `async` and [refuse with a code of your own](#refusing-with-your-own-code).** Both can run
  while rows are locked, the organization's among them, so keep them to a quick query.
- **`members.invite` alone reveals who is a member:** inviting an address that is already one says so. Resending or
  cancelling by id also tells whether that invitation is open, accepted or cancelled, though not its address.

`email.verified` and `jobs.view` cannot be replaced. `panther create:policy InviteMember` refuses too: the
stub it writes lets any signed-in caller through, so write these policies yourself.

## Testing policies

A policy is a plain function, so test it as one. You need no server and no database. Build an
`Actor` and an unsaved model instance. `panther new` makes no `tests/` folder, so create one
(`mkdir tests`) and add this file:

```python
# tests/test_policies.py
from bast import Actor

from models.notes import Note
from policies.notes import can_edit

ada = Actor("user", "1")
bob = Actor("user", "2")
key_1 = Actor("api_key", "1")  # same id as Ada, but an API key


def test_author_can_edit_unpinned_note() -> None:
    assert can_edit(ada, Note(notebook_id=1, title="Plan", author_id="1"))


def test_nobody_edits_a_pinned_note() -> None:
    note = Note(notebook_id=1, title="Plan", author_id="1")
    note.pinned = True
    assert not can_edit(ada, note)


def test_others_cannot_edit() -> None:
    assert not can_edit(bob, Note(notebook_id=1, title="Plan", author_id="1"))


def test_an_api_key_is_not_the_user_with_its_id() -> None:
    assert not can_edit(key_1, Note(notebook_id=1, title="Plan", author_id="1"))
```

Run it from the project directory with `python -m pytest`, which puts the project on the import
path (plain `pytest` would fail with `No module named 'models'`):

Install pytest in the project's virtual environment (`python -m pip install pytest`, or `uv pip install pytest` in a uv one), then run it:

```sh
python -m pytest -q tests/test_policies.py
```

```text
....                                                                     [100%]
4 passed in 0.58s
```

`pinned` is read-only to *clients*, not to your code, so a test (or an action) can set it directly.

## Organizations

With the `organizations` feature on, every request acts inside one organization, named by the
`X-Organization` header:

- Every model gets an `organization_id`, unless it sets `Meta.global_model = True`.
- Every query is limited to the current organization automatically. Another organization's records
  are `404`, before any policy runs, so your policies never need to check the organization.
- A user's roles belong to each organization separately: Ada can be `owner` in one and `clerk` in
  another. `actor.has_role(...)` answers for the organization of the current request.

Registering then creates an organization too, with the new user as its `owner`. The
[Quickstart](quickstart.md) runs a multi-organization app end to end, and
[Features](features/organizations.md) covers invitations, membership and turning organizations on
in an existing app.

## Common errors

| Error | Cause and fix |
|---|---|
| `Unregistered policies: notes.get, ...` | A name used by an action or by `expose` has no `@policy`. Register it |
| `Policy 'notes.pin' is already registered` | Two files register the same name, often a generated file and your own. Delete one. For a name of Bast's, such as `email.verified`: only [some of them](#replacing-basts-own-policies) can be replaced |
| A configuration error about the return value | The policy returned something other than `True` or `False`. Return a `bool` |
| 404 where you expected 403 | A scope (or the organization) hides the record. That is intended: the caller cannot see it |
| 403 on lists, creates and counts, 404 on every note | No token was sent, so the caller is anonymous. Send `Authorization: Bearer <token>` |
| `401` `Invalid or expired access token` | The access token is wrong. Log in again ([Configuration](configuration.md#turning-on-the-database-and-sign-in)) |
| `401` `session_expired`, "Your session has expired; sign in again" | Access tokens last 15 minutes. Log in again, or use the refresh token |

## The notes app so far

The notes app now has its data, its actions and its rules:

```text
notes/
├── app.py                  Bast(modules=["models", "policies", "actions"])
├── config/app.py           features = ["database", "auth"]
├── models/notes.py         Notebook, Note
├── actions/notes.py        CreateNote, CountNotes, log_pin
├── actions/pin_note.py     PinNote
├── actions/ping.py         Ping (public)
├── policies/notes.py       the rules above, and the own_notes_only scope
├── policies/ping.py        unused since Ping became public; safe to delete
├── tests/test_policies.py
└── migrations/
```

Each of `models/`, `actions/` and `policies/` also keeps the `__init__.py` that `panther new` wrote.

Next, [Validation and errors](tutorial/validation-and-errors.md) tightens what a note may
contain and shows what each kind of refusal looks like. The later chapters add teams, background
work, attachments, tests and a production set-up. The finished app is
[`examples/notes`](https://github.com/moluwole/Bast/tree/main/examples/notes) on GitHub.
