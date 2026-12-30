# Tenant isolation

With the `organizations` feature on, Bast keeps one organization's data from another's. (This is the
one place the page uses the word "tenant": a tenant model is a model whose rows belong to an
organization.) This page says where the filter is applied, what it cannot see, and the ways a
developer can still step around it.

Source: [`models/query.py`](https://github.com/moluwole/Bast/blob/main/src/bast/models/query.py),
[`models/persistence.py`](https://github.com/moluwole/Bast/blob/main/src/bast/models/persistence.py),
[`organizations/request.py`](https://github.com/moluwole/Bast/blob/main/src/bast/organizations/request.py),
[`storage/disks.py`](https://github.com/moluwole/Bast/blob/main/src/bast/storage/disks.py),
[`actors.py`](https://github.com/moluwole/Bast/blob/main/src/bast/actors.py).

The model is **shared database, shared schema, one `organization_id` column.** Bast does not give
each organization its own database or schema.

```mermaid
flowchart TD
    req[Request with X-Organization] --> step["organization step<br/>user an active member? app's check?<br/>API key's own org?"]
    step -->|no| deny[403 forbidden]
    step -->|yes| ctx["Context<br/>organization_id fixed"]
    ctx --> read["Reads: query gets<br/>organization_id = ctx.organization_id<br/>after the scopes"]
    ctx --> write["Writes: flush check<br/>row.org = ctx.organization_id, refs exist<br/>in ctx.organization_id"]
    ctx --> disk["Files: disk view<br/>stores under org-id/"]
    ctx --> job["Jobs: ActorRef carries<br/>the organization"]
    read -->|row of another org| nf[not found]
    write -->|row of another org| pd[PolicyDenied or InvalidInput]
```

## What the feature switches on

With `organizations` on, every model gets an `organization_id` column, except models declared
`Meta.global_model = True`. With it off, no model has the column and none of what follows applies. A
model's `tenant` flag is `not global_model and "organizations" in features`.

The organization of a request comes from the organization header after the membership check (see the
[request lifecycle](request-lifecycle.md#the-organization-step)). From then on it is fixed in the
`Context`. An action cannot change it, and it is not read from input.

## Reads: the filter is added last

Every query on a tenant model, however it is built (`Model.where`, `Model.query()`, `find`, the record
loader of the pipeline, a GraphQL relation field), goes through one function that assembles its
conditions:

1. The model's [scopes](auth-and-policies.md#scopes) narrow the query. System actors skip this step.
2. The filter `organization_id = <the context's organization>` is added, **after** the scopes.

Because it is added after, no scope can remove or widen it, and a scope that drops the conditions it
was given is a `ConfigurationError`. System actors bypass scopes but not this filter.

When the context has no organization, the condition is `false`: the query returns nothing. So a
`system` actor opened with `org=None` sees no tenant rows. It must name an organization to work on
tenant data.

A call that came through a door is refused at that point instead: `403` `organization_required`, or `401` for a
signed-out caller. Finding nothing is safe, but it hides the client's mistake. An action with
`needs_organization = False` finds nothing, as a script does. See
[A call that names no organization](../features/organizations.md#a-call-that-names-no-organization).

### Other organizations' records are `not_found`

A record outside the organization is invisible to the query, so loading it is `NotFound`
(`404 not_found`), exactly as for an id that never existed. A client cannot tell the two apart. That
is deliberate: a `403` would confirm the record exists.

A `403` in this area never depends on a record. A call that names no organization gets `organization_required`,
whether or not the record exists. And in the organization step, a **user** who sends an organization header
naming an organization they are not a member of gets `403 forbidden`. An organization that does not
exist answers the same, so it reveals nothing about which organizations exist, and nothing in one.
`ORGANIZATION_REFUSAL=not_found` makes it `404` `organization_not_found`, "Organization not found", instead.

### A suspended member is a non-member

Only an **active** membership counts. The status is a condition of the join in the one query that reads
the membership, so a suspended membership comes back exactly as no membership does, and from there the
caller takes the non-member's path: the same error, message, status code and audit entry, at the same
cost of one query. The app's own check (`Bast(membership_check=...)`) runs after that query, only for an
active membership, and a refusal takes the same path. Every place that resolves a membership does this:
the organization step and its rules for custom MCP steps, personal MCP tokens, page sessions and switching
organization, and a job's stored actor. See
[suspending members](../features/organizations.md#suspending-members).

### The organization from an argument

An action declaring `organization_argument` (see
[the organizations guide](../features/organizations.md#the-organization-as-an-argument)) takes the
organization from that input field. The safety rules:

- **The pipeline opens the context, never app code.** The doors read the argument before the caller
  steps run and give it to them as the organization header. The same steps (membership and role, an API
  key's or token's own organization) decide, so a custom step is not bypassed.
- **One source.** A header that names another organization is refused; the argument is the
  organization of the call, and its value must equal the context's (the pipeline checks it again after
  validation, so a page, a job or code passing another is refused).
- **One answer.** An unknown organization, a non-member, a suspended member and another organization's
  key all get the same `404`, from the same single query, audited as `denied`.

## Writes: the flush check

Writes are checked at the flush, by a `before_flush` listener on every Bast session. It checks
everything about to be written, however it got into the session: `save()`, an attribute changed
without `save()` and then autoflushed or committed, a cascade, `session.add`. The rules:

- A new tenant row takes the context's organization. With none in the context: `PolicyDenied`.
- `organization_id` never changes, and must equal the context's organization, for inserts, updates and
  deletes alike. Else `PolicyDenied`.
- **A link stays inside one organization.** This covers every new or changed belongs-to id that points at a tenant
  model, or at a global model whose rows each belong to one organization: one that declares an `organization_id` or a
  belongs-to `Organization`, such as `Membership` and `Invitation`. The row it points at must be of the same organization as
  the row that holds the link, and not soft-deleted. Else `InvalidInput` naming the field.
    - A tenant row is of the context's organization.
    - A global row that belongs to an organization is of its own, whatever the context's. If it links to a tenant model, the
      context must be in that organization too.
    - A global row of no organization follows the context's. With none in the context, the link is `PolicyDenied`.
- When a global row moves to another organization, every link it keeps is checked again. The rows that link to it are not.
- `Query.update()` checks the links it sets in the same way (`bast.models.bulk`), for the organizations of the rows it finds.
- Nothing at all is written in a read-only context (`ConfigurationError`).

`save()` and `delete()` also pre-check the organization rule without I/O, so a foreign instance is
refused even when it has no pending changes.

The belongs-to rule is what stops this: a client sends `notebook_id` for a notebook of another
organization when creating a note. The note would be created in the caller's organization, pointing
at a foreign notebook. The check refuses it.

## Global models

A model with `Meta.global_model = True` gets no automatic `organization_id` and is shared by every organization.
The filter does not apply, and the flush checks its links only. Use it for data that is the same for everyone, such as
the built-in `User` (an account belongs to no single organization). What such a model returns is
limited only by its scopes and the policies of the actions that expose it.

Some global models still have an owner per row: they declare an `organization_id` or a belongs-to
`Organization`, as `Membership` and `Invitation` do. Queries on them in your own code are not filtered. **The generated
`list` and a search are** (`in_organization` in `bast.models.ids`): they hold the rows of the context's organization, never a
row of none. A call that names no organization is refused, and a script with none finds nothing. A search takes
`across_organizations=True` to find every organization's rows. **A record a client names is held too:**
`load_record` (`bast.models.ids`) adds the organization to the same one query, so another organization's row, a row of none, and any row in a call with no organization are the
`NotFound` of an unknown id. It loads every record parameter (on each door, at a job's dispatch and at its run) and
checks a subscription to one record; `find_by_key` does the same when realtime re-reads a changed record for a
subscriber. An action opts a parameter out with
[`across_organizations`](../actions.md#records-that-belong-to-an-organization).

The generated `create` sets that column from the context, and refuses a call with no organization, as for a tenant model.
Neither it nor the generated `update` takes the column as an input (`ModelInfo.never_inputs`, `is_input` in
`bast.models.schema`). A `save()` in your own code may still write any organization, and the row's links must be of that one.

## Files

With `storage` and `organizations` on, `disk()` called in a context that acts in an organization
returns that organization's view. Every path is stored under `org-<id>/`, and links are given only to
paths there. Paths are cleaned first: `..`, a leading `/`, backslashes, control characters and
percent-escapes are refused, and `org-2/x` used in organization 1 is stored as `org-1/org-2/x`.

Where Bast cannot tell whose files are meant, `disk()` fails closed with `PolicyDenied`: with no
context (event handlers run with none), in a context that came through a door without an
organization (such as a `public` action), and in an anonymous context without an organization. The
explicit ways out are `disk(unscoped=True)` (the whole disk, paths as given) and
`.for_organization(id)` on it.

## Jobs

A queued job keeps who queued it as an `ActorRef`: type, id and organization, never the roles. When the
job runs, the actor is looked up again, so a user removed from or suspended in the organization, or
deactivated, is refused. The job then runs in the organization it was queued in, so its queries, writes and disk
are scoped like the request that queued it. A schedule entry with `per_organization` queues one job in
each organization. See [jobs](jobs.md).

## What you can still get wrong

The filter protects the paths that go through Bast's model API with a context. It cannot protect what
bypasses that API.

| You do | Result |
|---|---|
| Run raw SQL, or build a SQLAlchemy `select` yourself | No filter and no flush check. You must add `organization_id` yourself. To lock rows, use the query's [`for_update()`](../orm/bulk-and-locks.md#take-turns-with-a-lock), which keeps the filter |
| Run an `update()` or `delete()` statement on `ctx.session` yourself, instead of the query API's [`update()`](../orm/bulk-and-locks.md#change-every-match) | The flush check sees ORM objects in the session, not these statements |
| Use a system actor with a context that names the wrong organization | The filter applies faithfully to that organization. System actors have every role |
| Take an organization id from request input to open a context or a disk view | You have replaced the header's membership check with whatever you read. Never do it: declare `organization_argument` instead, which the pipeline checks as it checks the header |
| Declare a model global when it holds customer data | Your own queries on it read every organization's rows, subject only to scopes. With no `organization_id` or belongs-to `Organization`, so do its generated actions |
| Use `disk(unscoped=True)` with a path from client input | The whole disk is open to that path |
| Queue a job from a request that has no organization, then use paths from client input in it | The job runs without an organization: its disk is unscoped |
| Write a policy that ignores the record | The record was found under the filter, so the record is in the caller's organization. The policy only decides on top of that |
| Put organization-specific data in an event payload and handle it with no context | Handlers run with no context: they must open one with the payload's organization |

The belt and braces are the same in each case: **the organization id must come from the `Context`, not
from input.**

!!! note "What is not tested here"
    The behaviour of reads and writes above is covered by the repository's tests and was checked on
    SQLite. Cross-organization behaviour on the other databases relies on the same SQLAlchemy code, not
    on database features such as row-level security. Bast does not set up row-level security on any
    database.

## Related

- [Authentication and policies](auth-and-policies.md): scopes, and the actor.
- [Request lifecycle](request-lifecycle.md): where the organization comes from.
- [Jobs](jobs.md): the organization of a queued job.
- [Known limitations](../limitations.md#data-and-databases).
