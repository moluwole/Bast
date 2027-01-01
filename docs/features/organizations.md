# Organizations

The `organizations` feature gives you **tenancy**: many customers (organizations; elsewhere called
tenants) share one app and one database, and none can see another's data. Every tenant model gets an
`organization_id` column, every query and save is confined to the caller's organization, and another
organization's record is `not_found`, never `forbidden`, so its existence is not revealed. Naming an organization that is not yours is `organization_not_found`.
Registering creates an organization and makes the registrant its owner; roles are per organization,
and invitations bring in others.

Turn it on when one app serves several separate groups (companies, teams, shops). Leave it off for an
app with one owner of all the data.

## Turning it on

```python
# config/app.py
features = ["database", "auth", "organizations"]
```

Needs: `auth` (and so `database`). There is nothing to install beyond `auth`. The settings are the
header's name, `ORGANIZATION_HEADER` (default `X-Organization`), and how a caller naming an organization
that is not theirs is refused, `ORGANIZATION_REFUSAL` (see [One answer for "not yours"](#one-answer-for-not-yours)).
The invitation action also needs `mail`.

If the project already has rows, switching `organizations` on is a data migration: see
[Turning organizations on later](#turning-organizations-on-later).

With `organizations` **off**, models are plain tables with no `organization_id`, and a request
that carries the organization header is refused (422 `validation_error`, "organizations are not
enabled in this app; remove the X-Organization header"), so a client that expects tenancy never silently gets
unscoped data.

## A basic example

Every model is a tenant model unless it says otherwise. The shop's models need nothing extra to be
scoped:

```python title="examples/shop/models.py"
--8<-- "examples/shop/models.py:13:18"
```

Register an account (this creates organization 1 and makes Ada its owner), then name the organization
on each request:

=== "REST"

    ```sh
    curl -s localhost:8000/api/auth/register -H 'content-type: application/json' \
      -d '{"email": "ada@example.com", "password": "correct-horse-battery", "name": "Ada", "organization_name": "Acme"}'
    # {"access_token": "...", "refresh_token": "...", "token_type": "bearer", "organization_id": 1}

    curl -s localhost:8000/api/customers -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
      -H 'content-type: application/json' -d '{"name": "Ada", "email": "ada@example.com"}'
    # {"id": 1, "name": "Ada", ..., "organization_id": 1, ...}
    ```

=== "GraphQL"

    ```graphql
    # POST /graphql with the same Authorization and X-Organization headers
    { customers { items { id name } } }
    # {"data": {"customers": {"items": [{"id": 1, "name": "Ada"}]}}}
    ```

By default the header says which organization a request is for; an action can take it from an
argument instead ([The organization as an argument](#the-organization-as-an-argument)). These were run
against the shop. A second user (Bob, who registered his own organization 2) gets:

```text
GET /api/customers/1   with  X-Organization: 2   ->  404 not_found   "Customer not found"
GET /api/customers     with  X-Organization: 1   ->  403 forbidden   "You are not a member of this organization"
GET /api/customers     with  X-Organization: abc ->  422 validation_error   "X-Organization must be an organization id"
```

## How it works

- **A tenant model** is any model that is not `global_model = True`. It gets an `organization_id`
  column, and every query (`where`, `find`, relations, a record parameter's load) and every save is
  confined to the caller's organization. Another organization's id finds nothing: `not_found`.
- **The caller step.** After `auth` resolves who the caller is, the `organizations` step reads the
  header. A user must be an active member of that organization and gets *that membership's role*; an
  API key must name its own organization. A [suspended](#suspending-members) member is refused exactly as
  a non-member is. The role is what policies see (`actor.has_role("manager")`).
- **No header.** A signed-in call that needs an organization and names none is refused: `403`
  `organization_required`, "This action needs an organization: send the X-Organization header". See
  [A call that names no organization](#a-call-that-names-no-organization). Public actions still work.
- **Built-in models are global.** Users, organizations, memberships, invitations, the audit log and
  API keys carry no automatic `organization_id` (they are read before an organization is known).
- **Registering** creates the user, a new organization with a slug made from its name, and an `owner`
  membership, and returns tokens plus `organization_id`.
- **Jobs** run in the organization they were queued in; scheduled jobs in the organization of their
  entry ([scheduling](scheduling.md)). **Storage** is scoped per organization ([storage](storage.md#organization-scoping)).

## A call that names no organization

A client that forgets the header is told so, instead of getting an empty list:

```text
GET /api/customers     with no X-Organization  ->  403 organization_required
                       "This action needs an organization: send the X-Organization header"
```

The answer is the same on every door, and it never says whether a record exists. The message says what that door
needs: the header on REST, GraphQL and MCP (with your `ORGANIZATION_HEADER`), "name it when the connection
authenticates" on the WebSocket, and "Choose an organization first" on a [page](views.md).

**What needs an organization.** Bast works it out per call. A signed-in call is refused when it:

- runs a generated action of a tenant model (`list`, `get`, `create`, `update`, `delete`), or lists, creates or searches a row of a
  [global model whose rows belong to an organization](../actions.md#records-that-belong-to-an-organization);
- is given a record that belongs to an organization, unless the parameter is in
  [`across_organizations`](../actions.md#records-that-belong-to-an-organization);
- reads, searches or saves a tenant model in its own code, however deep, reads the organization's audit or change log
  (`for_current_org()`, `ChangeEntry.for_record()`), or opens its files (`disk()`);
- is refused by its policy with a plain "You are not allowed to do this" and no record. A user holds no role outside
  an organization, so the missing organization is the likelier reason. A policy that raises its own error or message
  keeps it.

An action that touches only global models (users, organizations, `my_organizations`) runs without one, unless it lists or
searches one whose rows belong to an organization. In GraphQL each
field is judged on its own: a global field in the same query still answers, and a relation to a tenant model is an
error on that relation.

**Signed out.** Without credentials nothing is refused up front: the call runs as usual, and answers `401`
"Authentication is required to act in an organization" when it reaches an organization's records. An action that takes
such a record reaches it before its policy is asked. For any other action the policy answers first.

**Say it yourself.** Set `needs_organization` on an action, or on a base class to cover a group of them:

| Value | What a call with no organization gets |
|---|---|
| `None` (default) | Bast works it out, as above |
| `True` | Always refused. For code Bast cannot see into, such as raw SQL or a `handle` that only reads `ctx.organization_id`. Not allowed with a `"public"` policy |
| `False` | Never refused. Queries on tenant models, and a search of a global model whose rows belong to an organization, find nothing, and the policy's own answer is kept |

```python title="app/actions.py"
from bast import Action, Context


class CloseStore(Action):
    """For the platform's own staff, who belong to no organization."""

    policy = "staff.only"
    needs_organization = False  # a refusal stays "You are not allowed to do this"

    async def handle(self, ctx: Context) -> str:
        return "closed"
```

Use `False` for such "staff only" actions: without it, a user who is not staff is told to send an organization, which
would not help them. A generated action has nowhere to set it: for a global model only staff may change, have the policy
raise a message of its own.

**Not affected:** public actions, jobs, scripts, `bast.context(...)` and system actors. With no organization, a query on
a tenant model there still finds nothing, and so does a search of a global model whose rows belong to an organization. Three answers also stay as they are: `job_status` is `404` for a job queued in
an organization when the call names none, and a [realtime](realtime.md) channel or a GraphQL subscription to a JSON event
gives its policy's own refusal.

## The organization as an argument

An API whose clients name the organization in each call's arguments (`organizationId: 1` in GraphQL,
`"organization_id": 1` in a REST body) declares `organization_argument` on its actions. That input field,
not the header, then says which organization the call acts in:

```python title="app/actions.py"
from bast import Action, Context

from app.models import Customer


class TenantAction(Action, abstract=True):
    organization_argument = "organization_id"  # every action below takes the organization from it


class ListCustomers(TenantAction):
    """The organization's customers."""

    policy = "authenticated"
    mutates = False

    async def handle(self, ctx: Context, organization_id: int) -> list[Customer]:
        return await Customer.where().order_by("name").get()
```

```sh
curl -s localhost:8000/api/list-customers -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"organization_id": 1}'
```

```graphql
{ listCustomers(organizationId: 1) { id name } }
```

- **The pipeline resolves it, as it resolves the header.** The doors read the argument before the caller
  steps run and hand it to them in place of the header, so membership, the membership's role, an API
  key's own organization and a personal MCP token's are checked exactly as for the header, on REST,
  GraphQL, MCP, WebSocket calls and pages. Tenancy, the policy and the audit entry then use that
  organization. Your code never opens a context from the value.
- **One answer for "not yours".** An organization that does not exist, one the user is not a member of,
  and another organization than an API key's or token's all get `404 organization_not_found` "Organization not
  found", after the same single query: a client cannot learn which organizations exist or who belongs
  to them. The refusal is audited as `denied` with the claimed organization, as for the header.
- **The header, if sent too, must agree.** A header naming exactly that id (once, with no padding:
  `07` is not `7`) is accepted; any other is `422` "X-Organization and organization_id name different
  organizations". A WebSocket connection that chose an organization when it signed in counts as sending
  that header.
- **The value** is an organization id: an integer, or a string of 1-18 digits. Anything else, or no
  value, is `422` "organization_id must be an organization id", after the credentials are checked (a bad
  token is still `401`). GraphQL types the argument `Int`, which holds ids up to 2,147,483,647.
  With [public ids](../models.md#public-ids) on `Organization`, the value is the organization's public
  id instead (GraphQL types it `ID`) and an integer is refused with `422`. `handle` still receives the
  organization's integer key, equal to `ctx.organization_id`, and so does a job's argument.
- **In depth.** The pipeline checks that the validated argument equals the organization the call runs
  in, whoever runs it. A page runs in the signed-in session's organization: the argument cannot switch
  it, and a page passing another is refused with the same `404`. So is `bast.run_action(...)` given a
  different `organization_id`. A job must name the organization it is queued in: `dispatch` refuses
  another with `OrganizationNotFound` and queues nothing (and one that reaches the queue anyway is parked
  `denied` when it runs). An action that dispatches such a job into the wrong organization is a coding
  error in that action, but its own caller sees the `404` "Organization not found".
- **Custom caller steps.** Any `CallerDenied` that one of your own steps (`mcp_caller_steps`) raises for
  such an action is answered with the same `404`, whatever its reason (an IP block or a suspended account
  too): your step's own message does not reach the caller of an argument action. For header callers under `ORGANIZATION_REFUSAL=not_found`,
  raise `bast.hooks.organization_refused(message, actor, hidden=True)` from your step to give the same
  answer.
- **Declaring it.** The field must be a required `int` parameter of `handle` (not a record or upload
  parameter), the action may not be `public`, and the action needs `organizations` (it is not served
  without it). Each is checked when the class is declared (`ConfigurationError`). The value reaches
  `handle` too; it always equals `ctx.organization_id`.

### Public organization ids

With [public ids](../models.md#public-ids) (`public_ids = "uid"` for the app), `Organization` has a `uid`
too, and every place a client names an organization takes it instead of the integer: the `X-Organization`
header, an organization argument, the realtime door's `auth` message and the GraphQL WebSocket's
`connection_init`. An integer there names no organization: the header is `422` "Must be an organization id",
the WebSocket `auth` an error `bad_request`. An unknown public id and another organization's still get the
same answer as each other. Answers name the organization by its public id too (`organization_id` in a
record, and the realtime `ready` and `connection_ack` messages). The `organizations` feature's own actions
(members, invitations) still answer with integer ids; see the [limitations](#limitations).

### One answer for "not yours"

The header's answer does not change by default: `ORGANIZATION_REFUSAL` is `forbidden`, so a non-member
still gets `403` "You are not a member of this organization" (an organization that does not exist
answers the same). Only an organization argument always answers not-found. Set
`ORGANIZATION_REFUSAL=not_found` to give header callers the argument's answer as well: `404
organization_not_found`, "Organization not found" for an unknown organization, a non-member and an API key or token of another
organization alike. On the [realtime door](realtime.md) a connection refused this way still closes
`4403`, and an open one whose member was removed still closes `4442`; the refusal's body says
`organization_not_found`.

A [suspended member](#suspending-members), and one your [membership check](#your-own-membership-check)
refuses, get exactly this answer too, whichever setting you choose: the same status, code, message and
audit entry as a non-member, from the same single query. Nothing in the answer says the membership exists.

## Invitations

An owner or admin invites someone to the current organization. The invitation is mailed (so this needs
`mail`) and lasts seven days (`INVITATION_LIFETIME`) from when its mail is handed over:

```sh
curl -s localhost:8000/api/auth/invitations -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"email": "clara@example.com", "role": "clerk"}'
# {"id": 1, "email": "clara@example.com", "role": "clerk", "expires_at": "2026-12-11T23:44:30.535856+00:00"}
```

Bast refuses an invitation to an address that is already a member of the organization, and a second one to an
address that already has an open invitation here (unaccepted, uncancelled, and unexpired or held), with `422` on
`email`: `This address is already a member of the organization` or `An invitation to this address is already
open`. Resend or cancel the open one instead. An app that gives `members.invite` to a role without
`members.manage` lets that role learn who is a member this way.

**To let other roles invite,** register your own `members.invite` policy. `roles.grant` still decides which roles they
may give: until you replace it too, someone who is not an owner or admin can invite people only to a role they hold
themselves. See [Replacing Bast's own policies](../policies.md#replacing-basts-own-policies) for a worked example.

Bast records which user sent each invitation, so [removing that user](#members) cancels it. The
sender is stored in the `invited_by_id` column, and `list_invitations` shows it as `invited_by`. An invitation sent with
an API key, by an agent or by the system records no sender. Whoever [edits an invitation](#editing-an-invitation)
becomes its sender, so `invited_by` names the person who last decided what it gives. A resend does not change it.

The invitee sends the token from the mail to `POST /api/auth/invitations/accept`. An accept page can first ask
[what the link is for](#what-a-link-is-for-before-accepting).

- **No account has the address yet.** Send `{"token": "...", "password": "...", "name": "..."}`. Bast
  creates the account, stores it as verified, and adds it to the organization. The password must meet
  the [password policy](auth.md#password-policy) (by default, at least 12 characters).
- **An account already has the address.** The token alone is not enough, because it proves only who
  reads the mailbox. Someone else may have registered the address first. The caller must prove control
  of that account in one of two ways:
    - Be signed in as the invited account: send its access token as a bearer (REST and GraphQL), or
      use its personal MCP token on the MCP door. Then no password is needed, and one you send is not checked.
    - Send `{"token": "...", "password": "..."}` with that account's current password.

  An API key or an agent is not proof. An AI client that uses the user's own personal MCP token does
  count as the user, because it is signed in as them. Being signed in as a different account is not proof
  either, but the invited account's password still works. A client that proves control by password should
  not send a stale or expired bearer token with it: the request layer refuses that with `401` `Invalid or
  expired access token` before the password is checked. An account that is already a member needs proof too.
  The account's email verification is left as it is.

If the proof is missing, the request is refused with `422` and nothing is written. The invitation stays
usable, so the invitee can try again. Without proof the message is `This invitation is for an existing
account: sign in as that account, or send its password` (details: `password`). A wrong password gives
`Incorrect password`. A password reset that commits while the request runs makes the old password fail.

**If someone else registered the address first,** a password reset alone does not give the account
back. Follow these steps in order:

1. Reset the password. The reset mail goes to the address, so only the real owner can finish it. The reset
   signs out every session.
2. Revoke the account's personal MCP tokens. A reset does not revoke them. In each organization the account
   belongs to, list them with `POST /api/auth/mcp-tokens/list` and revoke each with
   `POST /api/auth/mcp-tokens/revoke` (see [List and revoke](mcp-tokens.md#list-and-revoke)).
3. Review the API keys in each organization the account administers, with `POST /api/auth/api-keys/list`,
   and revoke or rotate any created while someone else held the address, with
   `POST /api/auth/api-keys/revoke` (see
   [Manage API keys and roles](../how-to/api-keys-and-roles.md#revoke-or-rotate-an-api-key)). API keys
   belong to the organization and record no creator, so check them by creation date. In an organization
   you share with others, the keys are not yours alone: ask its administrators.
4. Deal with any organization the real owner did not create. The squatter may have made
   organizations where the account is the owner, with keys and tokens bound to them. Bast has no action
   to leave or delete an organization, and [removing a member](#members) refuses your own user id, so
   this needs a script or another owner.
5. Accept the invitation.

The token is stored only as a hash and appears only in the mail. An unknown, used, expired or cancelled token,
and the token of an invitation that is held or not yet sent (see [delivery](#delivery-resend-and-cancel)), is
refused with `Invalid or expired invitation`. A resend gives the invitation a new token, and the old one stops
working. An invitation works once: if two accepts of the same
invitation run at the same time, one succeeds and the other gets this error. The invitation role is checked like any
grant (`roles.grant`): only an owner can invite an `owner`, whatever your policies say.

### What a link is for, before accepting

Someone who opens an invitation link often has no account yet, so your accept page has only the token to go on. Send it
to `lookup_invitation`, which needs no sign-in:

```sh
curl -s localhost:8000/api/auth/invitations/lookup -H 'content-type: application/json' -d '{"token": "..."}'
# {"organization": "Acme", "email": "clara@example.com", "role": "clerk", "expires_at": "2026-12-11T23:44:30.535856Z",
#   "has_account": false, "details": {}}
```

`has_account` says which form to show: `false`, ask for a password and a name; `true`, ask the person to sign in, or for
that account's password. `details` holds [your app's own fields](#extending-the-invitation-flow), and is empty until you
add some. Looking changes nothing: the link can be looked up again, and accepted afterwards.

| The token | The answer |
|---|---|
| opens a live invitation | `200`, as above |
| is unknown, used, cancelled, expired or replaced by a resend, or its invitation is held or not yet sent, or its organization is deleted | `422` `Invalid or expired invitation` (`invalid_or_expired` on `token`) |
| opens a live invitation, but the account with that address is disabled | `422` `This account is disabled` (`account_disabled` on `token`) |

These are the refusals `accept_invitation` gives. A page cannot tell an expired link from a cancelled one: suggest asking
for a new invitation.

**What a link reveals.** Whoever holds a live link sees what the invitation says: the organization's name, the invited
address, the role and the expiry. About the account they learn nothing beyond what `accept_invitation` already tells. A
link that no longer works reveals nothing.

**Keep the token out of URLs.** Put it in the link after a `#` (`https://app.example.com/invitation#<token>`): a browser
never sends that part to a server. On the page, read it from `location.hash`, remove it from the address bar with
`history.replaceState`, and send it in the request body only. Over GraphQL, pass it as a variable of the
`lookupInvitation` query. Bast writes the token to no log, trace, audit entry or error report.

The call is not audited. With the `rate_limits` feature it is
[limited](rate-limiting.md#the-built-in-auth-limits) to 20 a minute per client address, counted apart from
`accept_invitation`. The WebSocket serves it too, and it is not an MCP tool.

## Members

An owner or admin can list the members of the current organization and remove one. Both actions use the
`members.manage` policy and act in the organization named by the header. A plain member gets `403`, and so
does a call with no organization. An app can open them to [its own roles](../policies.md#replacing-basts-own-policies): `members.manage` says who may
use them, and `members.act_on` on whom.

List the members, oldest membership first:

```sh
curl -s -X POST localhost:8000/api/auth/members/list -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1"
# [{"user_id": 1, "name": "Ada", "email": "ada@example.com", "role": "owner", "status": "active", "joined_at": "2026-12-04T23:44:30.535856Z"}, ...]
```

Each entry has the user's `user_id`, `name`, `email`, the `role` they hold in this organization, the
membership's `status` (`active` or `suspended`, see [suspending members](#suspending-members)) and when
they joined (`joined_at`). Nothing else of the account is returned. Listing is
[audited](audit.md) although it only reads, because it returns every member's email address.

Remove a member by their `user_id`:

```sh
curl -s -X POST localhost:8000/api/auth/members/remove -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"user_id": 2}'
# {"ok": true, "user_id": 2}
```

Who can remove whom:

- An **owner** can remove anyone except the last owner. An organization always keeps at least one owner,
  even when two owners remove each other at the same moment. Only an owner whose account can sign in counts:
  an inactive or soft-deleted user's owner membership is not one.
- An **admin** can remove anyone except an owner. As with granting a role, that includes any role your app defines and
  ranks above `admin`: guard such a role with your own [`members.act_on` and `roles.grant`](../policies.md#replacing-basts-own-policies).
- **Anyone else** your own `members.manage` lets in can remove only members with a role they hold themselves, until
  your `members.act_on` says otherwise. Suspending and reinstating follow the same rule.
- **No user can remove themselves.** Leaving an organization voluntarily is not supported yet.
- An **API key** with the `owner` or `admin` role passes `members.manage` too, and follows the same
  rules: an admin key can remove anyone but an owner, and an owner key can remove an owner, though not
  the last one. A key has no user id, so the rule about removing yourself does not apply to it. A leaked
  admin key can therefore remove people and read every member's email address: give keys the lowest
  role that works, and [revoke](../how-to/api-keys-and-roles.md#revoke-or-rotate-an-api-key) a leaked one.

What removal does:

- The membership row is deleted. That is the whole cut-off. The person loses access to this organization on
  their next request, on REST, GraphQL and MCP, on the next attempt of a queued job they started, and on
  the next call with a personal MCP token. They are not signed out. A request or job attempt that is
  already running when the membership is deleted finishes with the old role.
- Their account, their sessions and their memberships in other organizations are untouched.
- Their personal MCP tokens in this organization are deleted ([MCP tokens](mcp-tokens.md#what-cuts-a-token-off)), and so
  are their [OAuth connections](mcp-oauth.md#what-a-connection-can-do) there.
- Invitations in this organization that were never accepted are cancelled (`cancelled_at` is set; the rows
  stay), expired or not, if they are
  to the person's current email address or if the person sent them, to any address. Accepted invitations
  stay as history. Invitations other members sent to other addresses are not touched.
  An invitation the person sent that was already accepted is not undone: whoever accepted it stays a
  member, so check the list of members (`POST /api/auth/members/list`) and remove them separately if needed.
- API keys stay. They belong to the organization, not to a person, and record no creator. Revoke any a
  removed member knew ([manage API keys](../how-to/api-keys-and-roles.md#revoke-or-rotate-an-api-key)).
- The event `member.removed` is raised after the removal commits, with the payload
  `{"organization_id": 1, "user_id": 2, "role": "admin"}`. The [audit](audit.md) entry records only the
  `user_id` sent and the membership is gone, so the event is where the role that was removed survives:
  [handle it](events.md) to keep a record of it.
    - `member.removed` is a built-in event name. Do not emit your own event with that name: your handlers
      would run for both.
    - It is raised whoever removed the member: a user, or an owner or admin API key. The payload has no
      actor. The audit entry records who did it.
    - Like every [event](events.md#limitations), it is at most once. Handlers run after the commit, a
      handler that fails is logged and not retried, and if the process stops between the commit and the
      handlers the event is lost. The audit entry is the durable record.

!!! warning "Some invitations a removed owner or admin sent are not cancelled"
    Removal cancels the invitations the person sent only when Bast recorded them as the sender. Three
    kinds slip through, and any of them could let the person back in (through another mailbox of
    theirs, say) until it is accepted or expires:

    - **Invitations sent before you upgraded.** They have no recorded sender, so only those to the
      person's own address are cancelled. Invitations last seven days, so this applies only during the
      first seven days after the upgrade. In that window, when you remove an owner or admin you do not
      trust, list the organization's invitations (`POST /api/auth/invitations/list`) and cancel the
      unaccepted ones you did not expect (`POST /api/auth/invitations/cancel`).
    - **Invitations sent with an API key.** A key has no user, so an invitation the person sent with one
      records no sender. API keys stay when a member is removed: review the keys the removed person could
      have used and [revoke](../how-to/api-keys-and-roles.md#revoke-or-rotate-an-api-key) them.
    - **An invitation sent while the removal is running.** Removal and invitation both lock the organization
      row first, so they take turns. An invitation that got the lock first commits before the removal and is
      cancelled by it. One whose permission was checked before the removal committed, but which waited for
      the lock, is saved after the cancelling and is missed. List and cancel it as above.

| Message | Status | Cause |
|---|---|---|
| `You cannot remove yourself from the organization` | 422 | `user_id` is the caller's own (details: `user_id`) |
| `An organization must keep at least one owner` | 422 | the target is the last owner (details: `user_id`) |
| `Only an owner can remove an owner` | 403 | someone who is not an owner tried to remove an owner |
| `Your role cannot act on this member` | 403 | the caller is below admin and the member has a role they do not hold (the default `members.act_on`) |
| `Member not found` | 404 | the user is not a member of this organization, or does not exist; the two look the same |
| `The member changed while being removed; try again` | 503 `busy` | the member's role changed to owner while the request ran; nothing was changed, with a `Retry-After` header |

The `503` is rare. Send the same request again and it succeeds. Two requests that remove the same person at
the same time give one success and one `Member not found`.

### Adding a member from your code

Invitations are the built-in way in. To make someone a member from your own action, a seeder or a job, call
`add_member(user_id, organization_id, role)` in a context. It returns `(membership, added)`:

```python
from bast.organizations import add_member

membership, added = await add_member(user.id, organization.id, "viewer")
```

- **Not a member yet:** a new membership with the role, `active`. `added` is `True`.
- **Removed earlier** (under `DELETE_MODE=soft`, removal soft-deletes the row): the same row comes back, with the
  same id and public id, so anything of yours that points at the membership stays linked. It gets the new role,
  an `active` status and a new join date, exactly as a fresh add would. `added` is `True`.
    - The old role, status and join date are overwritten. A suspension from before the removal does not come back,
      and neither do the member's old MCP tokens or cancelled invitations.
    - Bast keeps no copy of the old values on the row. What survives elsewhere: the role that was removed is in
      the `member.removed` event's payload ([handle it](events.md) to keep a record, see
      [Members](#members) above); with [audit](audit.md) on, the entries of the removal, of any suspension or
      reinstatement and of the accepted invitation record who did each and when; an accepted invitation stays as
      a row, with its role and `accepted_at`.
- **Already a live member,** active or suspended: nothing changes, and `added` is `False`. Change their role or
  status yourself if that is what the re-add means in your app.

Accepting an invitation and `panther users:grant --organization` re-add a removed member the same way.

`add_member` checks nothing, so the action that calls it must:

- **Authorise the caller.** It does not look at who is acting.
- **Validate the role.** It takes any string, `"owner"` included: do not let an admin pass `"owner"`.
- **Check the organization and the user if it matters.** It adds or restores a membership in a soft-deleted
  organization, or of a soft-deleted user, as asked. Such a membership gives no access while the organization or
  the account stays deleted.

**What your app keys to the membership comes back with it.** Bast clears its own MCP tokens and invitations on a
re-add, but rows of yours that point at the membership's id or public id (per-member grants, assignments) are
live again under the new role. Clear them in a [`member.removed` handler](events.md), or after `add_member`
returns `added` for a member who was removed.

There is one membership row per user and organization: a unique key refuses a second one, removed or not. So do
not save a new `Membership(...)` yourself. When the user already has a row in the organization, removed or live,
Bast refuses that save before anything is written, with `This user already has a membership in this
organization.` (422, details: `user_id`), and the context stays usable: call `add_member` instead, which restores a
removed member. The message is the same for a removed member and a live one, so a client cannot tell them apart by
it, and it names no function, since it reaches API clients.

### One owner per organization

By default an organization may have any number of owners: an owner can invite or grant `owner`. To allow at most
one, set `ORGANIZATION_OWNERS=one`. The database itself then keeps the rule, with a unique index on memberships
named `uq_memberships_one_owner`:

- **PostgreSQL and SQLite:** a partial unique index.
- **SQL Server:** a filtered unique index.
- **MySQL:** a unique index over an expression.
- **MariaDB,** which has neither partial nor expression indexes: an invisible generated column of the same name,
  with a unique index on it. Autogenerate leaves the column alone.

The index counts every membership whose role is `owner` and that is not soft-deleted, whatever its status and
whatever the state of the user's account. A soft-deleted (removed) owner membership does not count.

Bast's own writes refuse a second owner before the database does, with 422, "This organization already has an
owner", and the detail code `owner_taken`:

- inviting someone as `owner`, or resending such an invitation (details: `role`): it could never be accepted.
  A held `owner` invitation that a release reaches stays held, with `delivery_failure` `owner_taken`;
- accepting an `owner` invitation made before the setting was on (details: `token`); the invitation stays open,
  so you can cancel it. Someone who is already a member accepts it and keeps their membership as it is;
- `add_member(..., role="owner")`, a new member or a restored one, and saving a `Membership` with role `owner`
  (details: `role`), from your code or `panther users:grant --organization`. The owner's own row
  saves as before.

Two writes that race past these checks meet the index, and the one it refuses gets the same answer (details:
`role`), on every database. So does any other write through Bast's models, such as a bulk update that makes a
second owner.

Until the migration below has run, only these checks hold. An organization that already has two owners then has
every save of an owner's membership refused, its owners' own included, until it has one.

`Register` still makes the registrant the owner of their new organization. Bast has no action yet to hand
ownership to another member (ClickUp 17tnw2bvqu6); until it does, change the owner from a script, in one
transaction, by demoting the current owner before promoting the new one.

The setting shapes the schema. After turning it on, or off again, make and run a migration:

```sh
panther migration:create -m "one owner per organization"
panther migration:run
```

`panther organizations:backfill` writes the organizations tables without the index, whatever the setting: after
`migration:run`, make and run the migration above to add it. The backfill makes every user with the app-wide role
`owner` an owner of the one organization, so give that role to a single user first:

```sql
SELECT user_id FROM user_roles WHERE role = 'owner';
```

The upgrade fails if an organization already has two live owners. Find them first, and give each one a single
owner:

```sql
SELECT organization_id FROM memberships
WHERE role = 'owner' AND is_deleted = false  -- 0 on SQLite, MySQL, MariaDB and SQL Server
GROUP BY organization_id HAVING COUNT(*) > 1;
```

The rollback removes the index (and, on MariaDB, its column). Turning the setting off writes a migration that
drops it on each database, and that migration's rollback puts it back (which fails, as the upgrade does,
while an organization has two owners).

### Suspending members

Every membership has a `status`. Only an `active` membership lets the user act in the organization. A
`suspended` one keeps the person's role, account, other memberships and personal MCP tokens, but every door
refuses them in this organization exactly as it refuses someone who is not a member: REST, GraphQL, MCP
(access tokens and personal tokens), the realtime and GraphQL WebSockets, pages, and the next attempt of a
job they queued. Reinstating them gives it all back, with the same role.

```sh
curl -s -X POST localhost:8000/api/auth/members/suspend -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"user_id": 2}'
# {"ok": true, "user_id": 2, "status": "suspended"}

curl -s -X POST localhost:8000/api/auth/members/reinstate -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"user_id": 2}'
# {"ok": true, "user_id": 2, "status": "active"}
```

- Both use the `members.manage` and `members.act_on` policies, as removal does: by default an owner or admin, or an API
  key with either role.
  Nothing records who suspended someone, so any admin can reinstate a member another admin, or an owner,
  suspended.
- **An owner cannot be suspended**, by anyone. Bast has no action to demote an owner, and this keeps an
  organization from losing its last active owner. No user can suspend themselves.
- Suspending a suspended member, or reinstating an active one, succeeds and changes nothing.
- The person's open [realtime](realtime.md#how-a-connection-learns-it-must-end) connections in the
  organization close at once (`4442`), in every process, as on removal. A request or job attempt already
  running finishes with the old role.
- The invitations the person sent in this organization that were never accepted are cancelled, to any
  address, so they cannot come back in as another account of theirs. Reinstating them does not restore those.
  Invitations to their own address stay: a suspended member who accepts a new invitation to the same
  organization stays suspended, because accepting never changes an existing membership.
- API keys stay, as on removal: they belong to the organization and record no creator. Revoke any a
  suspended member knew ([manage API keys](../how-to/api-keys-and-roles.md#revoke-or-rotate-an-api-key)), or
  their suspension does not stop them.
- The events `member.suspended` and `member.reinstated` are raised after the change commits, with the
  payload `{"organization_id": 1, "user_id": 2, "role": "member"}`. Suspending a suspended member raises
  nothing. Both are built-in event names, at most once, like `member.removed`.

The `status` column holds any string, and only `"active"` lets a member act, so a status of your own
(`"invited"`, say) is refused too until you set it back. In code, use `bast.organizations.MembershipStatus`
(`ACTIVE`, `SUSPENDED`). Code that suspends a member another way, by saving `membership.status` itself,
should emit `member.suspended` with the same payload, or the person's open connections close only at the
next periodic re-check (`REALTIME_RECHECK_INTERVAL`, 30 seconds). It should also
[cancel the invitations they sent](#cancelling-the-invitations-a-member-sent).

| Message | Status | Cause |
|---|---|---|
| `You cannot suspend yourself` | 422 | `user_id` is the caller's own (details: `user_id`) |
| `An owner cannot be suspended` | 422 | the target is an owner (details: `user_id`) |
| `Member not found` | 404 | the user is not a member of this organization, or does not exist |

### Cancelling the invitations a member sent

An action of yours that takes a member's access away should also close the invitations they handed out, or the
person can come back in as another account. `suspend_member` does this for you. In your own action, call
`cancel_invitations_sent_by(ctx, user_id)`. It returns how many it cancelled:

```python title="myapp/members.py"
from bast import Action, Context
from bast.errors import NotFound, PolicyDenied
from bast.organizations import Membership, MembershipStatus, cancel_invitations_sent_by


class PauseMember(Action):
    """Pause a member: they cannot act here, and the invitations they sent stop working."""

    policy = "members.manage"

    async def handle(self, ctx: Context, user_id: int) -> dict:
        cancelled = await cancel_invitations_sent_by(ctx, user_id)  # first: it locks the organization
        member = await Membership.where(user_id=user_id, organization_id=ctx.organization_id).first()
        if member is None:
            raise NotFound("Member not found")
        if member.role == "owner" or (ctx.actor.type == "user" and ctx.actor.id == str(user_id)):
            raise PolicyDenied("You cannot pause an owner or yourself")  # the cancelling is rolled back too
        member.status = MembershipStatus.SUSPENDED
        await member.save()
        ctx.emit(
            "member.suspended",
            {"organization_id": ctx.organization_id, "user_id": user_id, "role": member.role},
        )
        return {"ok": True, "cancelled": cancelled}
```

With [public ids](../models.md#public-ids) on, clients name people by their public id. Take that as the input, find the
user's primary key first, and answer an unknown one with the same `Member not found`.

- **What it cancels:** the invitations that user sent in the organization `ctx` acts in, to any address, that are
  neither accepted nor cancelled. Expired and [held](#held-invitations) ones are included.
- **What stays:** accepted invitations, the ones other people sent, the ones an API key sent (it records no sender),
  and everything in other organizations.
- **What it takes:** the user's primary key (`user.id`), not the public id a client sends. Anything but an
  `int` is a `TypeError`. A user with no open invitation here gives `0`. They need not be a member any more: what they
  sent is still cancelled.
- **What it refuses:** a `ctx` with no organization, with the same `403` as `suspend_member`.
- **What it does not check:** who is calling. Your action's policy does that.
- **Call it first.** It locks the organization row, then the invitations. Call it before you lock or write a user or a
  membership, to keep Bast's [lock order](../architecture/transactions-and-events.md#isolation-and-locking). It runs
  in your action's transaction, so if the action fails, nothing is cancelled.
- **An invitation the person sends at the same moment** can be missed and stay open. This happens when it was still
  waiting for the organization lock, so it is saved after the cancelling. On MySQL and MariaDB it also happens when it
  was saved after your action's first read of the database. If that matters, list the organization's invitations
  once your action has committed (`POST /api/auth/invitations/list`) and cancel any you did not expect.

### Delivery, resend and cancel

Each invitation records how its mail went, in `delivery_status`:

| Status | Meaning |
|---|---|
| `held` | not mailed: the app's `hold` hook kept it back (see [held invitations](#held-invitations)) |
| `queued` | the mail was handed over and its fate is not known yet |
| `sent` | the provider accepted the mail |
| `failed` | the mail could not be sent; `delivery_failure` says why (`mail`), and the invitation can be resent |

The status follows the mail's receipt: after the commit with the memory and console transports, when the
background send finishes without `jobs`, and when the `mail.send` job succeeds or is parked with `jobs`. A receipt
that never comes back (a worker that crashed, say) leaves the row `queued`; once `INVITATION_RECEIPT_TIMEOUT` has
passed since the delivery, the list shows it as `failed` with `stale`, so an owner can resend it.

Four actions manage the invitations of the current organization. An invitation id from another organization is
`404` `Invitation not found`.

```sh
curl -s localhost:8000/api/auth/invitations/list -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{}'
# [{"id": 1, "email": "clara@example.com", "role": "clerk", "delivery_status": "sent", "delivery_failure": null,
#   "sent_at": "...", "expires_at": "...", "accepted_at": null, "cancelled_at": null, "invited_by": 1}]
curl -s localhost:8000/api/auth/invitations/resend -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"invitation_id": 1}'
# {"ok": true, "expires_at": "..."}
curl -s localhost:8000/api/auth/invitations/cancel -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"invitation_id": 1}'
# {"ok": true}
curl -s localhost:8000/api/auth/invitations/edit -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"invitation_id": 1, "role": "manager"}'
# {"ok": true, "role": "manager"}
```

- **`list_invitations`** (`members.manage`, an audited read) lists every invitation here, newest first, accepted
  and cancelled ones included, in one answer with no paging: it grows with the organization's history. It never
  shows a token or its hash.
- **`resend_invitation`** (`members.invite`) mails the invitation again with a new token, and restarts its
  lifetime. An expired invitation can be resent; an accepted or cancelled one cannot (`422`). It is refused as
  `InviteMember` would refuse the invitation now: a role the caller may not grant (`403`, `roles.grant`; an admin cannot
  revive an owner's invitation), an address that has become a member, or one that has another open invitation
  (`422` on `email`), and an override's `check` (its role ceiling or seat count) with the caller as the inviter. A held invitation is refused (`422`, `Held`) while the override's `hold` still answers
  `True`. Within `INVITATION_RESEND_COOLDOWN` seconds (60) of the last delivery it is refused with `503` and a
  `Retry-After` of the seconds left. It runs the same delivery hooks as an invitation (an override's
  `before_delivery`, `credentials`, `message` and `delivered`).

The cooldown is per invitation. The [mail caps](#mail-caps) are what limit how much mail one address gets.

### Mail caps

Every invitation mail (an invite, a resend, a release) counts against two caps, in a rolling 24 hours:

| Setting | Default | Counts |
|---|---|---|
| `INVITATION_MAILS_PER_ADDRESS_PER_DAY` | `5` | the mails one organization sends one address; another organization has its own allowance |
| `INVITATION_MAILS_PER_ORGANIZATION_PER_DAY` | `0` (none) | every invitation mail of one organization |

Cancelling and inviting again counts as another mail to the same address. The address cap is per organization: there
is no cap across organizations, so an app that lets anyone create organizations should rate-limit that too. Over a cap, an invite or a resend is
refused with `422` `invitation_mail_limit` on `email` and nothing is saved; in a release the invitation stays held
with `delivery_failure` `limit`, and the others go on. In code, catch `bast.organizations.InvitationMailLimit`. The mail is counted after the app's `before_delivery` lets it
go, and never refunded: a refusal by a later hook, or a failure after it, still counts.

The caps count in the [rate-limit](rate-limiting.md) store (memory, or Redis for more than one process), keyed by an
HMAC under a key derived from `APP_KEY`, so no address is stored there. They need the `rate_limits` feature: without
it the address cap is skipped, with a warning at start-up, and a non-zero organization cap stops the app. When the
store cannot be reached, `RATE_LIMIT_FAIL` decides: `open` lets the mail go, `closed` refuses it with `503`.
- **`cancel_invitation`** (`members.invite`) sets `cancelled_at`, so the token stops working. Cancelling one
  already cancelled answers `{"ok": true}` again; an accepted one is refused (`422`). `roles.grant` decides
  which: by default an owner or admin may cancel any invitation, and anyone else your `members.invite` lets in, only one
  to a role they hold. An override's `check` can [refuse more](#extending-the-invitation-flow).
- **`edit_invitation`** (`members.invite`) changes the role of an open invitation: see
  [Editing an invitation](#editing-an-invitation).

**Expiry.** `INVITATION_EXPIRY_STARTS=queued` (the default) starts the lifetime when the mail is handed over, which
for an invitation that is not held is when it is created. `sent` starts it when the provider accepts the mail: until
the receipt, `expires_at` is null and the invitation cannot be accepted. `InviteMember` answers `expires_at: null` for
an invitation that is held, or whose lifetime starts at sending. Such an invitation still counts as open, `failed`
included: the address cannot be invited again until it is resent or cancelled.

### Editing an invitation

`edit_invitation` corrects the role of an invitation you already sent. The link in the first mail keeps working, and
whoever accepts it gets the new role. The expiry and the delivery status do not change.

**The person is not told.** Bast sends no mail for an edit, so the mail they already have still names the old role. There
are two ways to tell them:

- call `resend_invitation` afterwards. It mails the new role with a new link, the old link stops working, and the lifetime
  starts again. The resend cooldown and the [mail caps](#mail-caps) apply;
- send a mail of your own from the [`edited` hook](#extending-the-invitation-flow).

**Which invitations.** Any that is neither accepted nor cancelled. A [held](#held-invitations) one stays held, and its mail
names the new role once you release it. An expired one stays expired until you resend it. An accepted or cancelled one is
refused (`422`).

**Who may.** Whoever could cancel the invitation and invite the address again with the new role:

- `roles.grant` is asked about the role the invitation has and about the new one;
- only an owner can give the `owner` role, and with `ORGANIZATION_OWNERS=one` nobody can while there is an owner;
- an override's `InviteMember.check` runs with the new role, as it does on a resend, so a limit on roles there holds here;
- an override's `InviteMember.hold` is asked about the new role when the invitation was mailed already. If it answers
  `True`, the edit is refused (`422`, code `held`), because the link is out and would give the role at once. Cancel the
  invitation and invite again: the new one waits for your release. A rule in `hold` about your own fields must be in
  `EditInvitation.check` too: `hold` is not asked when the role stays, and it runs before `edited` writes your rows.

Two hooks are not asked: `InviteMember.before_delivery`, since nothing is delivered, and `CancelInvitation.check`. Put a rule
you keep there in `EditInvitation.check` too.

**Who answers for it.** Whoever edits an invitation becomes its sender (`invited_by`), whether or not the role changed, as if
they had cancelled it and invited again. So removing or suspending them cancels it, and removing the person who sent it first
no longer does. An edit by an API key, an agent or the system leaves no sender. The [audit log](audit.md) has the first sender, and everyone who
edited it.

Leave `role` out, or send `null`, to keep the role. The same checks then run on the role it has. That is how an app edits
only [its own fields](#extending-the-invitation-flow).

When the role changed, Bast raises the event `invitation.role_changed` after the commit, with the payload
`{"organization_id": 1, "invitation_id": 1, "role": "manager", "previous_role": "clerk"}`. The [audit](audit.md) entry
records only the new role, so [handle the event](events.md) to keep the old one.

**From an action of your own.** To change the role together with other things, call
`change_invitation_role(ctx, invitation_id, role)`. It returns the invitation and the role it had:

```python title="myapp/team.py"
from bast import Action, Context
from bast.organizations import Invitation, change_invitation_role


class MoveInvitee(Action):
    """Give someone who has not joined yet another role and another desk."""

    policy = "members.invite"

    async def handle(self, ctx: Context, invitation: Invitation, role: str, desk_id: int) -> dict:
        invitation, previous = await change_invitation_role(ctx, invitation.id, role)  # first: it takes the locks
        await assign_desk(invitation, desk_id)
        return {"ok": True, "previous_role": previous}
```

A client names the invitation by the id `list_invitations` shows, as `POST /api/invitations/{id}/move-invitee` with
`{"role": "clerk", "desk_id": 4}`. Bast finds the [record](../actions.md#record-parameters) in the current organization, by its
public id if you turned [public ids](../models.md#public-ids) on.

- **It makes every check above,** for the caller in `ctx`, and refuses a string that is no role name. The caller becomes the
  sender. It does not ask
  `members.invite`: your action's policy says who may call it.
- **It does not run the hooks of an `EditInvitation` override.** If yours has a rule in `check`, apply it here too.
- **It takes the invitation's primary key** (`invitation.id`), not a public id. Anything but an `int` is a `TypeError`.
- **On MySQL and MariaDB, a count in your `InviteMember.check`** can miss an invitation saved after your action's first read
  of the database, and finding the record above is one. If a limit must be exact there, use an `EditInvitation` override
  instead: it reads nothing before the lock.
- **Call it first.** It locks the organization, then the invitation. Call it before you lock or write a user or a
  membership, to keep Bast's [lock order](../architecture/transactions-and-events.md#isolation-and-locking). It runs in your
  action's transaction, so if the action fails, the role stays as it was.

Do not write `Invitation.role` yourself: that skips the rules about who may give which role.

### Held invitations

An override's `hold` hook can keep an invitation back: it is saved as `held`, with no mail, no usable token and no
expiry. Release the held invitations of an organization, once the app is ready for them, with
`release_invitations(ctx)`, inside the action that makes it ready:

```python title="myapp/setup.py"
from bast import Action, Context
from bast.organizations import Invitation, InviteMember, release_invitations


class ShopInvite(InviteMember, override=True):
    async def hold(self, ctx: Context, invitation: Invitation) -> bool:
        return not await setup_complete(ctx, invitation.organization_id)


class CompleteSetup(Action):
    async def handle(self, ctx: Context) -> dict:
        await mark_setup_complete(ctx)
        release_invitations(ctx)
        return {"ok": True}
```

After that action commits, each invitation still held in the organization is delivered in a transaction of its
own, as the internal action `deliver_invitation` (audited, the system actor `invitations`): with `jobs`, one
`invitations.deliver` job each, retried by the job engine; without, after the commit in the same process, before
the caller's request ends. One failure does not stop the rest. Each delivery asks `hold` again: one it still keeps
back stays held, so release only once `hold` answers `False`. An invitation accepted, cancelled or already
delivered by then is skipped, so calling `release_invitations` again is safe: it delivers what is still held, which
is the way to recover after a crash. It needs an organization in `ctx` (`ConfigurationError` otherwise).

Without `jobs`, one release delivers at most 100 invitations (each takes a few tens of
milliseconds plus the hooks) and logs a warning when more are held: the rest wait for the next
`release_invitations`. Invitations no delivery has refused go first, so ones still refused (over a mail cap, say)
never hold back the ones behind them. Use `jobs` for a large backlog. With `jobs`, each delivery locks the organization row, so
the deliveries of one organization run one after another however many workers there are.

## Extending the invitation flow

An app whose invitations are close to Bast's but not the same subclasses `InviteMember`, `LookupInvitation`, `AcceptInvitation`,
`CancelInvitation` or `EditInvitation` with `override=True` and overrides named hooks. The subclass is served under the built-in's name, path and policy, in its
place; Bast's own `handle` still runs, and calls the hooks at fixed points. A subclass without `override=True` is a
separate action of its own, as before.

```python title="myapp/team.py"
from bast import Context, ExtraInput, InvalidInput
from bast.organizations import InvitationDraft, Invitation, InviteMember


class ShopInvite(InviteMember, override=True):
    """Invite a member of staff, with the projects they will work on."""

    class Extra(ExtraInput):
        project_ids: list[int] = []

    async def check(self, ctx: Context, draft: InvitationDraft, extra: ExtraInput) -> None:
        # A resend and an edit ask too: do not count the invitation they are about.
        if await seats_left(ctx, draft.organization_id, besides=draft.invitation_id) == 0:
            raise InvalidInput("No seats left", details={"email": "No seats left"})

    async def created(self, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
        assert isinstance(extra, ShopInvite.Extra)
        for project_id in extra.project_ids:
            await InvitationProject(invitation_id=invitation.id, project_id=project_id).save()
```

| Hook | When | Gets |
|---|---|---|
| `InviteMember.check` | after Bast's checks (the role ceiling), before the invitation is saved, and again on each resend and edit; the organization row is locked, so invites to one organization queue (tenant writes do not) | `ctx`, an `InvitationDraft` (organization, email, role, inviter, and the invitation's id on a resend or an edit), `extra` |
| `InviteMember.created` | after the invitation is saved (as `held`, with no expiry), before its mail | `ctx`, the saved `Invitation`, `extra` |
| `InviteMember.hold` | after `created`; return `True` to keep the invitation back, `False` (the default) to mail it now. Anything else is a `TypeError`. Asked again on a resend or a release of a held one, and on an edit that changes the role of one already mailed: `True` refuses that edit | `ctx`, the `Invitation` |
| `InviteMember.before_delivery` | before each delivery: on invite, resend and release; the organization and the invitation are locked | `ctx`, the `Invitation` |
| `InviteMember.credentials` | after Bast mints the new token, to add values of the app's own to the mail | `ctx`, the `Invitation`, the `Credentials` |
| `InviteMember.message` | to write the mail; return an `InvitationMail(subject, text, html=None)` (anything else is a `TypeError`). The default is Bast's mail | `ctx`, the `Invitation`, the `Organization`, the `Credentials` |
| `InviteMember.delivered` | after the mail is handed over and the row saved as `queued` | `ctx`, the `Invitation` |
| `LookupInvitation.details` | for a live token only, after Bast's checks; nothing is locked, and nothing can be written. Return a dict (anything else is a `TypeError`): it is the answer's `details` | `ctx` (read-only, no organization), the `Invitation`, the `Organization`, `extra` |
| `AcceptInvitation.check` | once the invitation is live and the account proven, before the invitation is spent; the organization, the invitation and an existing account are locked | `ctx` (no organization), the `Invitation`, the `User` (unsaved, `id` None, when Bast is about to create it), `extra` |
| `AcceptInvitation.new_account` | only when Bast creates the account, before it is saved; the organization and the invitation are locked | `ctx`, the `Invitation`, the unsaved `User`, `extra` |
| `AcceptInvitation.accepted` | after the invitation is spent and the account and membership are written; the same rows are locked | `scoped`, the `Invitation`, the `User`, the `Membership`, `extra` |
| `CancelInvitation.check` | after Bast's checks (`roles.grant` last), before the invitation is cancelled; the organization and the invitation are locked | `ctx`, the `Invitation`, `extra` |
| `EditInvitation.check` | after Bast's checks, before the role is written; the organization and the invitation are locked | `ctx`, the `Invitation` (with the role it has), `role` (the one it is to have), `extra` |
| `EditInvitation.edited` | after the role is written, changed or not; the same rows are locked | `ctx`, the `Invitation` (with its new role), `previous_role`, `extra` |

Every hook runs inside the action's transaction. To refuse, raise `InvalidInput`, `PolicyDenied`, `NotFound` or
`Busy`: everything rolls back, Bast's own writes included, and no mail goes out. A delivery hook may instead raise
`DeliveryRefused(reason)` (a snake_case reason of up to 64 characters, such as `daily_cap`; any other is a
`ValueError`): on invite and resend it refuses the action like `InvalidInput` (`422` on `email`, "The invitation
could not be delivered now" unless you pass a message), and the reason is the code of the `email` entry, so the
caller sees it: name the rule, never a fact about the recipient;
in a release, the invitation stays held with the reason in `delivery_failure`, and the others go on. Raised by
`credentials`, `message` or `delivered`, after Bast minted the new token, it is an ordinary refusal: the delivery
rolls back in a release too, and the invitation stays as it was.

The delivery hooks run on resend and release too, which have no `Extra` input, so they get no `extra`. A resend also
runs `check`, as a new invite would, and so does an edit. The `InvitationDraft` then names the caller as the inviter, and
its `invitation_id` is the invitation being resent or edited (None on a new invite), so a seat count can leave it out. On an
edit its `role` is the new one. The `extra` is the override's `Extra` with every field at its default, never what the
client sent. When a field has no default it is an empty `ExtraInput`, so check with `isinstance` before you read a field. On
release,
`ctx` is the system actor's (`invitations`), in the invitation's organization.

**Who may cancel.** `CancelInvitation.check` is where an app that keeps its own data with an invitation says who may
take it back:

```python title="myapp/team.py"
from bast import Context, ExtraInput, PolicyDenied
from bast.organizations import CancelInvitation, Invitation


class ShopCancel(CancelInvitation, override=True):
    """Cancel an invitation, only to projects the caller works on."""

    async def check(self, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
        for row in await InvitationProject.where(invitation_id=invitation.id).get():
            if not await works_on(ctx.actor, row.project_id):
                raise PolicyDenied("This invitation is to a project you do not work on")
```

- **Already cancelled: the hook runs again**, so a caller it refuses gets the same answer before and after someone
  else's cancel. `invitation.cancelled_at` is then set: a hook that writes or counts must look at it first.
- **Missing, another organization's, or accepted: the hook does not run.** Bast has answered already.
- **Only `cancel_invitation` runs it.** Removing or suspending a member, deleting an account and
  [`cancel_invitations_sent_by`](#cancelling-the-invitations-a-member-sent) cancel without asking, so a refusal cannot
  keep open the invitations of someone who has lost access.

**Editing the app's own fields.** An `EditInvitation` override takes them in its `Extra`, and writes them in `edited`:

```python title="myapp/team.py"
from bast import Context, ExtraInput, PolicyDenied, record_event
from bast.organizations import EditInvitation, Invitation


class ShopEdit(EditInvitation, override=True):
    """Edit an invitation: its role, its projects, or both."""

    class Extra(ExtraInput):
        project_ids: list[int] | None = None  # None: leave the projects as they are

    async def check(self, ctx: Context, invitation: Invitation, role: str, extra: ExtraInput) -> None:
        assert isinstance(extra, ShopEdit.Extra)
        rows = await InvitationProject.where(invitation_id=invitation.id).get()
        for project_id in [*(row.project_id for row in rows), *(extra.project_ids or [])]:
            if not await works_on(ctx.actor, project_id):
                raise PolicyDenied("You do not work on this project")

    async def edited(self, ctx: Context, invitation: Invitation, previous_role: str, extra: ExtraInput) -> None:
        assert isinstance(extra, ShopEdit.Extra)
        rows = await InvitationProject.where(invitation_id=invitation.id).get()
        before = sorted(row.project_id for row in rows)
        after = before if extra.project_ids is None else sorted(set(extra.project_ids))
        for row in rows:
            if row.project_id not in after:
                await row.delete()
        for project_id in after:
            if project_id not in before:
                await InvitationProject(invitation_id=invitation.id, project_id=project_id).save()
        if (previous_role, before) != (invitation.role, after):
            await record_event(
                "invitation.edited",
                invitation,
                before={"role": previous_role, "project_ids": before},
                after={"role": invitation.role, "project_ids": after},
            )
```

- **Both hooks see the old and the new role.** Your own old values are in your own rows: read them before you write, as
  above.
- **Both run when the role stays the same too,** so a client may send only your fields. Give each field a default that means
  "not sent".
- **Bast writes nothing to the [change log](../how-to/change-log.md) for an edit.** `record_event`, as above, keeps the
  old and the new value of what changed. It needs the `audit` feature.
- **Check the fields you are sent in `EditInvitation.check`,** as above. `InviteMember.check` runs too, but sees only the
  defaults of its own `Extra`, never these fields.
- **A rule on who may cancel belongs in `EditInvitation.check` too,** or someone may edit an invitation they cannot cancel.

!!! warning "A plain subclass does not run the override's `check`"
    A subclass of `CancelInvitation` or `EditInvitation` without `override=True` is an action of its own, and runs no hooks. That includes
    one you offer as an MCP tool (`tool = True`): neither the built-in nor its override is a tool. Apply the same rule in
    that subclass's own `handle`, or it does what the override refuses.

**What the accept page shows.** `LookupInvitation.details` adds your app's own fields to
[the lookup](#what-a-link-is-for-before-accepting):

```python title="myapp/team.py"
from typing import Any

from bast import Context, ExtraInput
from bast.organizations import Invitation, LookupInvitation, Organization, invitation_rows


class ShopLookup(LookupInvitation, override=True):
    """Read what an invitation is for, with the projects it gives access to."""

    async def details(
        self, ctx: Context, invitation: Invitation, organization: Organization, extra: ExtraInput
    ) -> dict[str, Any]:
        rows = await invitation_rows(invitation, InvitationProject)
        return {"projects": len(rows)}
```

Your fields are under `details`, so they never replace one of Bast's; in GraphQL `details` is `JSON`, whole. Anyone who holds the link sees them, signed in or
not: return only what you would put in the invitation mail.

**What a hook may lock.** `created`, the delivery hooks, all three `AcceptInvitation` hooks, `CancelInvitation.check` and both `EditInvitation`
hooks run with the invitation's organization and the invitation locked; `InviteMember.check` runs with the organization locked. A hook
may:

- lock the same organization again, which it already holds, to count seats or read a plan:
  `await Organization.where(id=invitation.organization_id).for_update(key_share=True).first_or_fail()`. Keep
  `key_share=True`: without it PostgreSQL takes a stronger lock, which waits for every transaction that is adding a
  row to the organization, and can deadlock with one;
- then lock rows that come later in the [lock order](../architecture/transactions-and-events.md#isolation-and-locking):
  memberships, then the app's own tables, always in the same order.

It must not lock another organization, or an invitation of one: two hooks that each hold their own and want the
other's would deadlock. Every invite, resend, edit, cancel, accept, suspension and removal in the organization waits while
a hook runs, so keep slow calls (a provider's API, say) out of them.

**`Credentials`** holds the token Bast minted (`credentials.token`, read-only) and the app's own values:
`credentials.add("pin", "4821")`, `credentials.get("pin")`, `credentials.names()`. A name may be added once; `token`
and an empty name are refused (`ValueError`). Its `repr` shows the names only. Bast stores none of the values: what
the app adds is in the mail and nowhere else, unless the app stores it. A hook can add refusals and writes;
it cannot remove Bast's checks, which run before it.

**`scoped`.** `AcceptInvitation` is public and runs in no organization. `accepted` gets a child context in the
invitation's organization, acting as the new member with the membership's role, sharing the action's transaction:
write the app's tenant rows through it (`await Row(...).save()` inside the hook runs under it). Its events, cache
invalidations and search changes go out with the action's commit, in that organization, and the action's audit
entry records the invitation's organization. `scoped` is None when the membership is not active (a suspended member
accepting again): write no tenant rows then. No action can be run from inside it. `check` and `new_account` run
before anyone is a member: read the invitation's own rows with `invitation_rows(invitation, Model)`, which reads a
tenant model that belongs to `Invitation`, filtered by the invitation and its organization.

**`Extra`.** An override may declare `class Extra(ExtraInput)`: its fields join the action's input on every door,
documented and validated, and every hook gets them as one `Extra` instance in `extra` (an empty `ExtraInput` when
the override declares none). Bast's `handle` never sees them, and they are validated before Bast's own fields, so
a validator inside an Extra field's type sees none of Bast's input. Refused at start-up: a field the built-in already has,
an alias, a validator, serializer or computed field, a `model_config` of its own, and a record or `Upload` type. A
field typed `Password` or `Token` (`bast.auth.actions`) is redacted from the audit log by its type.

**What an override cannot change.** Its spec is the built-in's: the name, policy, path, features, rate limits,
switch, GraphQL name and the rest. Setting any of them, `handle`, `__init__`, `__new__`, `__getattribute__`,
`__getattr__`, `__setattr__` or any `__bast_*__` name, on the class or on a mixin before the built-in, is a
`ConfigurationError` when the class is made, and so is a metaclass of its own. A hook must be a plain `async def`
with the built-in's parameter names. A second override of the same built-in is refused, and so is a subclass of the
override (its hooks would never run): put every hook on the override itself. This catches mistakes; app
code is trusted, and a hook that logs or stores a secret itself is the app's to answer for.

**The switch still applies.** `organization_actions={"invite_member": False}` turns the override off too. The
registry is process-wide: once the override's module is imported, every app built in that process serves it.

## Turning built-in actions off

An app with its own invitation flow (its own mails, its own rules for who may invite, its own member screens) keeps
Bast's organizations, memberships and tenant checks and serves its own `invite_member`, `list_members` and the
rest. It turns Bast's actions of those names off with `organization_actions`, in `config/app.py` or as
`Bast(organization_actions=...)`. The argument wins over the file.

```python title="config/app.py"
features = ["database", "auth", "organizations"]

organization_actions = {
    "invite_member": False,
    "accept_invitation": False,
}
```

To drop Bast's invitation flow, turn **both** `invite_member` and `accept_invitation` off, as the example does.
`resend_invitation` and `edit_invitation` follow `invite_member` unless you name them, so turning `invite_member` off
turns them off too: a resend delivers through `InviteMember`'s delivery, and an edit goes by its rules. `lookup_invitation`
follows `accept_invitation` the same way; name it `True` if your own accept action takes the tokens Bast mails.
`list_invitations` and `cancel_invitation` stay, for the invitations
already in the table.
`organization_actions` takes:

- `True`, or nothing (the default): every built-in organization action is served, as before.
- `False`: none is.
- A dict of action names to `True` or `False`: the names set to `False` are off and the rest stay on.

A turned-off action is gone from every door at once: no REST route, no GraphQL field (nor its result type), no MCP
tool, no realtime call, and `app.specs` and the test client do not have it. `Bast.organization_actions_off` is the
set of names turned off.

| Name | GraphQL field | REST (`POST /api` plus) |
|---|---|---|
| `invite_member` | `inviteMember` | `/auth/invitations` |
| `accept_invitation` | `acceptInvitation` | `/auth/invitations/accept` |
| `lookup_invitation` | `lookupInvitation` | `/auth/invitations/lookup` |
| `list_members` | `listMembers` | `/auth/members/list` |
| `remove_member` | `removeMember` | `/auth/members/remove` |
| `suspend_member` | `suspendMember` | `/auth/members/suspend` |
| `reinstate_member` | `reinstateMember` | `/auth/members/reinstate` |
| `list_invitations` | `listInvitations` | `/auth/invitations/list` |
| `resend_invitation` | `resendInvitation` | `/auth/invitations/resend` |
| `cancel_invitation` | `cancelInvitation` | `/auth/invitations/cancel` |
| `edit_invitation` | `editInvitation` | `/auth/invitations/edit` |

The switch is separate from [`auth_actions`](auth.md#turning-built-in-actions-off): `auth_actions=False` does not
turn an organization action off, and `organization_actions=False` leaves the auth actions alone.

**What stays.** The `Organization` and `Membership` models, the organization header and argument, the membership
check, and the `Invitation` model with its `invitations` table and migration. The table stays whatever the switch
says, for three reasons: `remove_member` and `suspend_member` still cancel open invitations in it; a
table that appeared and disappeared with a switch would make a migration drop data the day someone flipped it; and
a table nothing writes to stays empty and costs nothing.

Bast's `remove_member` and `suspend_member` cancel only rows in Bast's `invitations` table. An app with its own
invitation store cancels its own invitations itself, for example in handlers of the `member.removed` and
`member.suspended` events.

**Serving your own under the same name.** An action of yours may take a built-in's name (`class InviteMember(Action)`).
It is accepted when your module is imported, and served once Bast's is off. While Bast's is still on, both would be
served, and the app does not start; the message names the switch:

```text
Action 'invite_member' (myapp.team.InviteMember) has the name of Bast's built-in 'invite_member' action, which this app serves: turn Bast's off with organization_actions={'invite_member': False} (Bast(organization_actions=...) or organization_actions in config/app.py), or give yours another name
```

A same-name replacement brings its own policy, and must provide the protections Bast's had: the role ceiling on
`invite_member`, proof of control of an existing account on `accept_invitation`, and `audit_reads` on a member list.
Bast's built-in rate limits do carry over by name; an `accept_invitation` of yours without a `token` input is
refused at start-up while `rate_limits` is on, unless it declares its own `rate_limits` or `config/rate_limits.py`
has an entry for that name (the same rule as [`auth_actions`](auth.md#turning-built-in-actions-off)).

A replacement of `remove_member` or `suspend_member` gives up what Bast's does besides changing the membership,
unless it does it itself: cancelling the person's invitations (both; `cancel_invitations_sent_by` cancels those
they sent), deleting their personal MCP tokens and OAuth connections in the
organization (`remove_member`, with the `mcp` and `oauth` features), and emitting `member.removed` or `member.suspended`, which
is what closes their open realtime connections and what handlers of those events hear.

**What start-up refuses.** Each of these is a `ConfigurationError` that names where the switch was given
(`Bast(organization_actions=...)`, or `config/app.py`):

- A bad value, a key that is not a string, a name that is not in the table (the message lists the names), or a
  value that is not `True` or `False` (`1` and `0` are refused too).
- `organization_actions` without the `organizations` feature, `True` included.
- `accept_invitation` off while Bast's `invite_member` stays on and the app has no `accept_invitation` action of its
  own. The invitation mail carries a token that nothing could accept. Turn `invite_member` off too, or define your
  own `accept_invitation`.

**What start-up warns about.** `invite_member` off while Bast's `accept_invitation` stays on, and the app has no
`accept_invitation` of its own, is allowed but logs one warning naming both. Bast's accept stays public, so
invitations already issued, or rows your own flow writes to `invitations`, can still be accepted, and an invitation
stays redeemable until it expires (`INVITATION_LIFETIME`, seven days by default). Turn `accept_invitation` off too to drop Bast's invitation flow.

## Turning organizations on later

If the project already has rows, switching `organizations` on is a data migration, not just a new
column. `panther migration:create` **refuses** (exit code 2) and points to the command that does
it (`Turning on organizations for existing tables needs a backfill: run 'panther organizations:backfill --name <organization name>'`):

```sh
panther organizations:backfill --name "Acme"
panther migration:run
```

`organizations:backfill --name NAME [--slug SLUG]` writes a migration that creates one
organization, puts every existing row and every user into it and makes the new column
`NOT NULL`. Each user becomes a member: a user with no app-wide roles becomes `member`, and a
user with several app-wide roles collapses to one (`owner` if held, else `admin`, else the first by name), which the migration
prints as it runs. The `user_roles` table is dropped. Review the generated migration before running it.
With `auth` and `mcp` on, existing [personal MCP tokens](mcp-tokens.md) move into the new organization and
keep working: the migration dates each new membership to its user's `created_at`, so no token counts as older
than its user's membership.

On MySQL, MariaDB and Oracle a migration cannot be rolled back part-way (DDL is not transactional),
and `organizations:backfill` prints a warning when it writes the migration: back up first. Undoing
the backfill refuses if other organizations already hold rows. The step-by-step version is
[Add organizations to an existing app](../how-to/add-organizations.md).

## Advanced use

- **Global models.** `class Meta: global_model = True` makes a model shared by everyone (a list of
  countries, say). It has no `organization_id` and no scoping. If its rows do belong to an organization, as
  `Membership`'s do, the generated `list`, a search and an action's record parameter are still
  [held to the caller's organization](../actions.md#records-that-belong-to-an-organization), and the generated `create`
  puts a new row in it, but your queries are not filtered.
- **Unique fields.** A unique field on a tenant model is unique *per organization*. Its `max_length`
  is capped at 766 (see [A unique or indexed string needs `max_length`](database.md#a-unique-or-indexed-string-needs-max_length)).
- **Scripts and seeds** pass the organization to `bast.context(actor=..., org=ID)`; without
  `organizations` `org` must be `None` or Bast refuses with `organizations are not enabled in this app:
  a context cannot act in organization ... (add 'organizations' to features in config/app.py, or pass org=None)`.
  See [scripts and seeds](../how-to/scripts-and-seeds.md).
- **A different header name:** set `ORGANIZATION_HEADER`.
- **Your own fields on organizations and memberships.** Pass
  `Bast(model_extensions={Organization: OrganizationFields, Membership: MembershipFields})` to add columns to
  their tables. To link a membership to many of its organization's records (the projects a member works on),
  use a tenant model with `membership: Membership`, the record, and a unique pair. `Invitation` takes an
  extension too, and a tenant sibling links an invitation to many records the same way; Bast refuses a link to
  another organization's membership or invitation. All of it is in
  [Adding fields to Bast's own models](../orm/extending.md#add-fields-to-user).

### Your own membership check

When an active membership is not enough (a member whose trial ended, a location rule, an app's own
"locked" flag), give Bast an `async` function. It is asked about every active membership a caller acts
through, after Bast's own checks, and only `True` lets the member act:

```python
from bast import Bast
from myapp.models import MemberFlags


async def membership_check(user_id: int, organization_id: int, role: str) -> bool:
    flags = await MemberFlags.where(user_id=user_id, organization_id=organization_id).first()
    return flags is None or not flags.locked


app = Bast(membership_check=membership_check)
```

- It runs wherever a membership is resolved: the organization header and an
  [organization argument](#the-organization-as-an-argument) on REST, GraphQL, MCP (personal tokens and your
  own [MCP caller steps](mcp.md) included) and the WebSockets, the page session and switching organization,
  and a queued job's next attempt.
- A member it refuses gets exactly a non-member's answer (see [one answer](#one-answer-for-not-yours)).
- It is not asked about a non-member or a suspended member, and never about an API key: keys belong to the
  organization, not to a membership.
- Anything but `True` refuses (`1` and `"yes"` too). An exception it raises is a `500`, never a pass.
- It runs in the caller lookup's read-only session: it may read models, never write. (At page sign-in and
  when a page switches organization it runs in that action's own transaction instead; it must not write there
  either.) That session holds a
  pooled database connection for as long as the check runs, and Bast puts no time limit on it, so a check
  that waits on something slow (an HTTP call, a cold cache) holds a connection on every request and can run
  the pool dry under load. Keep it to one indexed query, or an in-process cache, and give any network call
  a timeout of its own.
- Every active member pays the check's cost on every request; a non-member and a suspended member never
  run it. So a refused member's answer is the same as a non-member's in every byte, but not in time: a
  check slow enough to measure tells a member from a non-member by timing alone (on pages too). Keep it
  fast and steady if that matters to you.
- An open WebSocket learns of a change in your check's answer at its next re-check. Emit `member.suspended`
  (`{"organization_id", "user_id", "role"}`) when it changes, to close the person's connections at once.
- It needs the `organizations` feature, and must be `async` (`ConfigurationError` otherwise).
- It refuses the member, not what they handed out. Accepting an invitation does not ask the check about the
  person who sent it, so when your check starts refusing someone,
  [cancel the invitations they sent](#cancelling-the-invitations-a-member-sent), or they can bring in another account
  of theirs.

## Security considerations

- **Never take an organization id from client input** to open a `bast.context(org=...)`, or to
  call `disk(unscoped=True).for_organization(id)`. The header on a request is checked against the
  caller's memberships; an id you read from a body is not. To take the organization from an argument,
  declare `organization_argument`: the pipeline then checks it as it checks the header.
- **`not_found`, not `forbidden`,** for another organization's record (and `organization_not_found` for an organization that is not the caller's): nothing reveals that the id
  exists. A `403` appears only for naming, in the header, an organization the caller is not a member
  of, which the caller already knows; `ORGANIZATION_REFUSAL=not_found` makes that a `404` (`organization_not_found`) too.
- **A system actor holds every role.** Code that opens a context with a system actor in an
  organization bypasses role checks (not the organization scope). Keep those contexts small.
- **Roles are per organization.** A user can be an owner of one and a clerk of another; the header
  decides which role a request has.
- A header sent twice is refused (`InvalidInput`), as is one that is not an integer (or, with public
  ids, not the organization's public id).

## Limitations

- One organization per request: a request cannot span organizations.
- With [public ids](../models.md#public-ids), the feature's own actions (invitations, members, API keys and
  `register`'s answer) still name users, memberships, invitations and organizations by their integer ids.
- A user has one role per organization.
- Bast does not move records between organizations, and has no API to rename or delete an
  organization or to change a member's role (the models exist; write an action).
- A member cannot leave an organization on their own: removing yourself is refused, so an owner or admin
  removes you.
- Removing a member (`remove_member`) also closes their [realtime](realtime.md#how-a-connection-learns-it-must-end)
  connections in that organization at once (`4442`), in every process. Code of yours that deletes a
  `Membership` another way should emit the same `member.removed` event, or the connections close only at the
  next periodic re-check.
- A member's [personal MCP tokens](mcp-tokens.md#what-cuts-a-token-off) stop working when their
  `Membership` row is deleted ([removing a member](#members)) or while it is not active
  ([suspending them](#suspending-members)). Soft-deleting the row (`soft_delete()`, or `remove_member` under
  `DELETE_MODE=soft`) deletes them too. An app that "removes" a member by changing their role leaves those
  tokens working: set the status instead.
- An owner cannot be suspended, and a membership has one status: a member is suspended in the whole
  organization, not in part of it (use [your own check](#your-own-membership-check) for that). Only active
  owners count as the owner an organization must keep: `users:grant --organization` changes a role in place
  and keeps the status, so it can make a suspended member a suspended owner, who cannot act until reinstated.
- An [in-app notification](notifications.md) sent in an organization may still go to a suspended member,
  who can read it once reinstated. After a deleted membership, the old tokens stay refused even if the user rejoins.
- Turning the feature on for an existing app needs the backfill; turning it off again is a manual
  migration.
- No per-organization database or schema: all organizations share tables, separated by the column.

## Common errors

| Message | Status | Cause and fix |
|---|---|---|
| `You are not a member of this organization` | 403 | the header names an organization the user is not in, is suspended in, or that your membership check refuses |
| `This action needs an organization: ...` (`organization_required`) | 403 | the call names no organization: send the header ([A call that names no organization](#a-call-that-names-no-organization)) |
| `Choose an organization first` (`organization_required`) | 403 | a page was opened by a user who is in no organization, or in several and has not chosen one |
| `Authentication is required to act in an organization` (`unauthenticated`) | 401 | a signed-out call names an organization, or reaches an organization's records |
| `Organization not found` (`organization_not_found`) | 404 | an organization argument (or, with `ORGANIZATION_REFUSAL=not_found`, the header) names an organization that does not exist or is not the caller's |
| `X-Organization and organization_id name different organizations` | 422 | the header and the organization argument disagree |
| `organization_id must be an organization id` | 422 | the organization argument is missing or not an integer |
| `Action ...: organization_argument: ...` | start-up | the declared field is not a required `int` input, or the action is `public` |
| `Action ...: a public action runs in no organization, so its parameter ... would never be found` | start-up | a `public` action takes a record that belongs to an organization: [name the parameter in `across_organizations`](../actions.md#records-that-belong-to-an-organization), or use another policy |
| `Action ...: across_organizations names ...` | start-up | the parameter's model is a tenant model or belongs to no organization: remove the name |
| `membership_check needs the 'organizations' feature: it checks memberships` | start-up | `Bast(membership_check=...)` in an app without `organizations` |
| `membership_check must be an async function: ...` | start-up | the check is a plain function |
| `This API key belongs to another organization` | 403 | an API key sent with another organization's id |
| `Authentication is required to act in an organization` | 401 | the header without credentials |
| `X-Organization must be an organization id` | 422 | the header is not an integer |
| `organizations are not enabled in this app; remove the X-Organization header` | 422 | the header sent to an app with `organizations` off |
| `Customer not found` | 404 | the id does not exist in this organization, or exists in another |
| `Turning on organizations for existing tables needs a backfill: run 'panther organizations:backfill ...'` | exit 2 | `migration:create` on a project with rows; run the backfill |
| `'organizations' needs 'auth': add it to features in config/app.py` | start-up | add `auth` |
| `Invalid or expired invitation` | 422 | the token is unknown, used, replaced by a resend, cancelled, expired, or its invitation is held or not yet sent |
| `This address is already a member of the organization` | 422 | inviting a member; nothing is saved |
| `This organization already has an owner` (`owner_taken`) | 422 | with `ORGANIZATION_OWNERS=one`, an invitation, acceptance or membership that would make a second owner; nothing is saved |
| `This user already has a membership in this organization.` | 422 | a new `Membership(...)` saved for a user who has one there, removed or live; call [`add_member`](#adding-a-member-from-your-code) instead |
| `An invitation to this address is already open` | 422 | a second invitation to one address; resend or cancel the open one |
| `The invitation could not be delivered now` | 422 | a delivery hook raised `DeliveryRefused` |
| `Too many invitation mails to this address today; try again later` | 422 (`invitation_mail_limit`) | over `INVITATION_MAILS_PER_ADDRESS_PER_DAY` |
| `This organization has sent too many invitation mails today; try again later` | 422 (`invitation_mail_limit`) | over `INVITATION_MAILS_PER_ORGANIZATION_PER_DAY` |
| `This invitation has been accepted` | 422 | resending, editing or cancelling an accepted invitation |
| `This invitation has been cancelled` | 422 | resending or editing a cancelled invitation |
| `An invitation with this role is held until the app releases it: ...` (`held`) | 422 | editing an invitation already mailed to a role the override's `hold` keeps back: cancel it and invite again |
| `The invitation changed while being edited; try again`, `The invitation changed while being sent; try again` | 503 | someone accepted, cancelled, edited or resent it at the same moment (SQLite); nothing was changed or sent |
| `This invitation is held until the app releases it` | 422 | resending a held invitation while the override's `hold` answers `True` |
| `This invitation was just sent; try again shortly` | 503 | a resend within `INVITATION_RESEND_COOLDOWN` of the last delivery |
| `Invitation not found` | 404 | the id does not exist in this organization |
| `This invitation is for an existing account: sign in as that account, or send its password` | 422 | an account has the address and the caller sent no proof |
| `Incorrect password` | 422 | the password is not the existing account's current password |
| `The password does not meet the password policy` | 422 | a new account's password fails the [password policy](auth.md#password-policy); `details.password` lists why |
| `A password and a name are needed to create the account` | 422 | no account has the address and `password` or `name` is missing |
| `This account is disabled` | 422 | the account with the invited address is deactivated |
| `organization_actions turns Bast's built-in organization actions on or off: it needs the 'organizations' feature` | start-up | add `organizations` to features, or remove `organization_actions` |
| `... organization_actions must be True, False or a dict of action names to True/False, got ...`, `... organization_actions has no action 'x'; the names are ...` | start-up | fix `organization_actions` ([turning built-in actions off](#turning-built-in-actions-off)) |
| `... turns Bast's accept_invitation off but serves Bast's invite_member, whose mails link to it: ...` | start-up | turn `invite_member` off too, or define your own `accept_invitation` |
| `Action 'invite_member' (...) has the name of Bast's built-in 'invite_member' action, which this app serves: ...` | start-up | turn Bast's off with `organization_actions`, or rename yours |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `ORGANIZATION_HEADER` | `X-Organization` | the request header that names the organization |
| `INVITATION_LIFETIME` | `604800` | seconds an invitation lasts (seven days), from `3600` to `2592000`; a resend restarts it |
| `INVITATION_EXPIRY_STARTS` | `queued` | when the lifetime starts: `queued`, when the mail is handed over; `sent`, when the provider accepts it |
| `INVITATION_MAILS_PER_ADDRESS_PER_DAY` | `5` | invitation mails one organization may send one address in 24 hours ([mail caps](#mail-caps)) |
| `INVITATION_MAILS_PER_ORGANIZATION_PER_DAY` | `0` | invitation mails one organization may send in 24 hours; 0 for none |
| `INVITATION_RESEND_COOLDOWN` | `60` | seconds after a delivery before the invitation can be resent |
| `INVITATION_RECEIPT_TIMEOUT` | unset | seconds after a delivery before a missing receipt reads as `failed` (`stale`); unset, `MAIL_JOB_MAX_AGE` plus 600 with `jobs`, 3600 without |
| `ORGANIZATION_OWNERS` | `many` | how many owners an organization may have: `many`, any number; `one`, at most one, kept by the database ([one owner](#one-owner-per-organization)); make a migration after changing it |
| `ORGANIZATION_REFUSAL` | `forbidden` | how the header refuses an organization that is not the caller's: `forbidden` (the default) keeps `403` "You are not a member of this organization"; `not_found` answers `404` `organization_not_found`, "Organization not found", as an organization argument always does |

## Related

- Reference: [`bast.organizations`](../reference/organizations.md), [settings](../reference/settings.md).
- Guides: [add organizations to an existing app](../how-to/add-organizations.md),
  [manage API keys and roles](../how-to/api-keys-and-roles.md),
  [test auth and tenancy](../testing/auth-and-tenancy.md), [the organizations tutorial](../tutorial/organizations.md).
- Concepts: [tenant isolation](../architecture/tenant-isolation.md), [auth](auth.md), [storage](storage.md).
