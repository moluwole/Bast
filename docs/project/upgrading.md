# Upgrading from 1.x

This page covers moving to Bast 2 from Bast 1.x, and the rules for upgrading between Bast 2
releases later. The same guide is kept in the repository as
[`UPGRADE.md`](https://github.com/moluwole/Bast/blob/main/UPGRADE.md). Each section lists the
changes one release needs, and says how likely each is to affect you.

## The version policy

Bast follows [semantic versioning](https://semver.org) from 2.0.0:

- A new **major** version (3.0) is the only kind that may change the public API in a way that breaks
  your application.
- **Minor** releases (2.1) add features. **Patch** releases (2.0.1) fix bugs. Neither needs changes
  to your application.
- Until 2.0.0 is released, its pre-releases (`2.0.0a1`, then betas and release candidates) may change
  the public API. [API stability and versioning](stability.md) says what each stage promises.

To upgrade, change the Bast version your project requires (in `pyproject.toml`, or with
`uv add "Bast==2.0.0a1"`), then work through the section for the new version. See [Releases](releases.md)
for where the notes are.

!!! warning "Pin the exact version while Bast 2 is a pre-release"
    The `Bast` package on PyPI also holds 1.x, and a plain `pip install Bast` resolves to 1.x until 2.0.0
    is released. A range such as `Bast==2.*` behaves differently per tool until then: pip falls back to
    the newest pre-release, while uv refuses it unless you pass `--prerelease=allow`. Require the exact
    version, `Bast==2.0.0a1` (with your extras: `Bast[sqlite,auth]==2.0.0a1`), and move to the next one
    deliberately.

## Unreleased

These changes are on `main` after 2.0.0a1.

### The last assignment to a link or its id is the one saved

**Likelihood of impact: low.** Only for code that clears a belongs-to and sets its id on the same record before one save.

`note.notebook` and `note.notebook_id` write the same column. When one save both clears the link (`note.notebook = None` or
`del note.notebook`) and sets the id, the last of the two now counts:

- **The id last:** it is saved. Before, the link was saved empty, or the save was refused when the link names the organization
  the record belongs to. The record's other links are then checked against that organization.
- **The link cleared last:** it is saved empty, also when it names the organization the record belongs to, which was refused.
- **The arguments of a new record count in order:** `Note(notebook=None, notebook_id=2)` saves 2.
- **`created_by_id` set, then `created_by = None`, on a new record:** the acting user is saved, as for `created_by = None` alone.
  Before, nobody was.

Remove the assignment you do not mean. An id and a record that disagree are treated as before.

See [Relations](../orm/relations.md).

### The built-in actions answer typed results: GraphQL clients select their fields

**Likelihood of impact: high for a GraphQL client that signs in, registers, or calls another built-in action; low for the rest.**
REST, MCP and the WebSocket send the same keys and values as before.

- **GraphQL queries need a selection, and its keys are camelCase.** Every built-in auth, API key, invitation, member and MCP
    token action, and `setAiLimit`, answered the `JSON` scalar with snake_case keys:

    ```graphql
    mutation { login(email: "ada@example.com", password: "...") }                                 # before
    mutation { login(email: "ada@example.com", password: "...") { accessToken refreshToken } }   # after
    ```

    Without a selection the query is refused (`bad_request`, "must have a selection of subfields"). In the answer,
    `access_token` is now `accessToken`, `organization_id` is `organizationId`, and so on. An action that only says it worked
    is selected as `{ ok }`. A key REST leaves out is `null`, in the test client's `data` too (`client.call(..., via="graphql")`). The
    [table of types](../how-to/rest-and-graphql.md#what-the-built-in-actions-answer) has every field.
- **Ids are `Int`**, 32 bits, or `ID` with public ids. An id past 2,147,483,647 cannot be selected as an `Int`: turn on
    [public ids](../models.md#public-ids) before a table gets there.
- **A class of yours with the name of one of these types** (`AuthTokens`, `OkResult`, `MemberOut`, ...) in an action's result
    stops the app from starting, with "GraphQL type name clash". Rename it with `@bast.graphql_name("...")`.
- **A tool of yours that subclasses a built-in action** (`tool = True`) now declares an `outputSchema` and sends
    `structuredContent`, if it answers one object. Its text is unchanged.
- **A subclass that writes its own `handle` with `-> dict[str, Any]`** still works, and its result stays `JSON`. A type
    checker may now report that the return type differs from the built-in's. If you change it to `LookupInvitationResult`, pass what
    you put in `details` through `model_dump(mode="json")` first: a serializer with `when_used="json"`, such as one that masks a
    value, does not run there.
- **Code that calls `lookup_invitation` with `run_action`** gets the `details` of your hook as JSON values (dicts, strings), no
    longer the objects the hook returned.

### A serializer for extra fields is refused in a typed result

**Likelihood of impact: low.** It concerns an app that returns a Pydantic model or a `TypedDict` that takes extra fields (`extra="allow"`,
`extra_items=`) and has a `field_serializer` for `"*"` or for a name that the class does not declare.

- **The app stops at start, and the error names the action, the class and the serializer.** Pydantic does not run such a serializer
    on an extra field. Before, the app started and the field was sent as it is.
- **What to do for a name:** declare the field.
- **What to do for `"*"`:** name the declared fields in the serializer, and give the extra ones a type with a serializer:
    `__pydantic_extra__: dict[str, Masked]` in a model, `extra_items=Masked` in a `TypedDict` (from `typing_extensions` before Python 3.15).
- **Then check each child class.** `"*"` also covered each field that a child adds, and a list of names does not. Give each of those
    fields a mask of its own (`ssn: Masked`), or it is sent as it is.
- **A class with `defer_build=True` is checked at start as any other is.** Before, a serializer that
    would not apply was not found in one: this one, one with `when_used="json"`, and one that looks at the mode.
- **A serializer that masks nothing** is refused too, such as one that rounds every number: Bast cannot tell them apart.
- **A child that the return type does not name is not checked.** See
    [the limitations](../limitations.md#hidden-fields).

### A serializer that looks at the mode is refused in a typed result

**Likelihood of impact: low.** It concerns an app with a Pydantic serializer that takes `info` and looks at `info.mode` or
`info.mode_is_json()`, in a class or a type that an action's return type names.

- **The app stops at start, and the error names the action, the class and the serializer.** Before, the app started, and the
    serializer was told `python` although the answer is JSON. What it does for JSON, such as a mask, was skipped, and the value was
    sent as it is.
- **A serializer that a type adds with `__get_pydantic_core_schema__`** is refused too. It may have masked on REST, MCP and the
    WebSocket, but GraphQL and pages still got the value.
- **What to do:** let the serializer do the same in every mode. To mask a value, mask it always.
- **A class from a library** can have such a serializer too, for example one that leaves out empty fields in JSON. Return the
    values you need in a class of your own.
- **Check your helpers and decorators yourself.** Bast sees only the serializer's own code. If the check on the mode is in a helper,
    under a decorator or in a `functools.partial`, the app starts and the value is sent as it is, as before.
- **A serializer with `when_used="json"` on a member of a union that has a `Tag`** is now refused too, as it already was
    everywhere else.
- Pydantic's own types, such as `SecretStr` and `HttpUrl`, work as before, and so does a serializer that takes `info` for something
    else, such as `info.field_name`.

### A global model's links stay inside one organization

**Likelihood of impact: medium** for an app with `organizations` that has a model with `Meta.global_model = True` and a
belongs-to a tenant model, or a belongs-to a global model with an `organization_id` or a belongs-to `Organization`. None for any
other app.

Bast already checked the links of a tenant model. It now checks those of a global model too, when a row is created, when the
link changes and when the row moves to another organization. A link to another organization's row is `InvalidInput` naming the
field, as for a row that does not exist, and nothing is written.

- **A row that belongs to an organization** links to rows of that organization, whatever the context's. To link to a tenant
  model, the context must be in the same one.
- **A row that belongs to none** links to rows of the call's organization. A script or a job in no organization now gets
  `PolicyDenied` when it saves such a link: run it in one, with `bast.context(actor=bast.system("import"), org=1)`.
- **A row whose organization is `NULL`** cannot be linked to.
- **A row that moves to another organization** must change or empty its links in the same `save()`, those to soft-deleted rows
  included.
- **`update()`** that sets such a link refuses rows of several organizations: make one call for each.

Links already stored stay as they are until they change. This query finds those that the check would refuse, for a table
`parcels` with a `depot_id` (an illustration: use your own tables and columns, and the column of the belongs-to `Organization` if
that is what your model declares). Run it for each such link, then correct or empty what it finds:

```sql
SELECT p.id FROM parcels p JOIN depots d ON d.id = p.depot_id
WHERE d.organization_id IS NULL OR d.organization_id <> p.organization_id;
```

It skips a parcel whose own organization is `NULL` when its depot has one: check those by hand.

See [Linking to an organization's records](../models.md#linking-to-an-organizations-records).

### The list and search of a global model hold one organization's rows

**Likelihood of impact: medium** for an app with `organizations` that lists or searches a model with
`Meta.global_model = True` and an `organization_id` or a belongs-to `Organization`. None for any other app.

The generated `list` of such a model, `Model.search` and `search()` now find the rows of the caller's organization only, as
for a tenant model. The totals, the next pages and the facets follow. Before, they covered every organization's rows.

- **A row whose organization is `NULL` is left out.**
- **A call that names no organization** answers `organization_required`, or `401` when nobody is signed in. A script or a job in no
  organization finds nothing: run it in one.
- **A `public` action finds nothing, with no error,** whoever calls it: it runs in no organization. A public search passes
  `across_organizations=True`. So does an action with `needs_organization = False`.
- **A list that every organization shares** becomes an action of yours: take `list` out of `expose` and copy
  [the example](../actions.md#a-list-that-every-organization-shares).
- **A search of every organization** passes `across_organizations=True`:

```python
page = await Listing.search("bicycle")  # before
page = await Listing.search("bicycle", across_organizations=True)  # after
```

- **A cached list** (`Meta.cached`) in a store that outlives the deploy, such as Redis, may still hold the old answer until its
  `ttl` ends. Change `CACHE_PREFIX` as you deploy to start empty.
- **On a search backend other than `database`,** run `panther search:reindex` for such a model once every web process and
  worker runs the new release: until then a search in one organization finds nothing. Asking for the model's facets raises
  `ConfigurationError`, unless you pass `across_organizations=True`. A backend of your own must filter by any column of
  `Entry.values`, one that `Meta.search` does not name included.
- **A search filter or facet named `across_organizations`** stops the app at start: rename the field.
- **Any field named `organization_id` counts,** whatever it holds. If yours holds something else, rename it.

Your own queries (`Listing.where(...)`) have not changed: filter them by `ctx.organization_id`.

### SQL Server: `create_engine` takes no thread pool

**Likelihood of impact: very low.** Only if you call `create_engine` for SQL Server with `connect_args={"executor": ...}`.

It now raises a `ConfigurationError`: Bast runs each SQL Server connection on a thread of its own. Remove the argument.

### The change log cuts a large value instead of keeping only its length

**Likelihood of impact: low.** Only for code that does one of these: reads the mark of a value over 10,000 characters in the
change log, reads audit `inputs` that large, passes more than 10,000 characters to one argument of `record_event()`, or
records values nested more than 20 levels deep.

- **A value over 10,000 characters** was stored as its length alone, `"[12,345 characters]"`. A text now keeps its first
  1,000 characters before the mark, and a list or a dictionary keeps what fits in 10,000 characters:

    ```text
    "[12,345 characters]"                before
    "Dear Ada, ... [12,345 characters]"  after
    ```

    Code that looked for that mark now needs three checks, at any depth of the value: a cut text ends with ` characters]`, a cut list has a last item
    such as `"[4,295 more items]"`, and a cut dictionary has a key `"[more]"`.
- **`record_event()`** had that limit for each key of `metadata`, `before` and `after`. Each of the three now has it as a
  whole, so three texts of 9,000 characters in one `metadata` are each cut to their first 1,000. Store a large value in a
  record or a file, and put its id in the event.
- **Nesting** stops at 20 levels in both logs, in a value of any size: what is deeper is `"[nested too deep]"`.

The audit log had no limit, and now has the same one. Entries already stored are not rewritten. See
[Large values](../features/audit.md#large-values).

### `JOB_VISIBILITY_MARGIN` must be at least 20

**Likelihood of impact: low.** Only if you set `JOB_VISIBILITY_MARGIN` to a value from 10 to 19.

The app refuses to start with such a value. Set 20 or more, or remove the setting to use the default, 30. A job past its
time limit may now wait 5 seconds for the database to answer its commit, and 5 more for its audit entry and event handlers.

### The audit log can hold the outcome `unknown`

**Likelihood of impact: low.** Only if your code or a report expects every `AuditEntry.outcome` to be `succeeded`, `denied`
or `failed`.

`unknown` means that the call was cancelled while it was being committed and the database did not say in time whether the
change was saved. There is no migration to run.

### The organization of a global model's row is no longer an input

**Likelihood of impact: low.** Only for a model with `Meta.global_model = True` and an `organization_id` or a belongs-to
`Organization`: in an app with `organizations` that exposes its `create` or `update`, and in any app that calls its
`input_model()`.

The organization of such a row is now the call's, as it always was for a tenant model. It is no longer an input:

- **Clients stop sending it.** It is gone from the create and update inputs of REST, GraphQL and MCP. A client that still
  sends it is refused, as for any unknown field. Results and list filters keep it.
- **A `create` that names no organization** answers `organization_required`, or `401` when nobody is signed in. A script that
  runs the generated `create` in no organization gets `PolicyDenied`.
- **`Model.input_model()` leaves it out too.** An action of yours that uses it sets the organization itself, and declares
  `needs_organization = True`, so that a request that names no organization is refused:

```python
depot = Depot(**Depot.input_model().model_validate(values).model_dump())  # before
depot = Depot(organization_id=ctx.organization_id, **Depot.input_model().model_validate(values).model_dump())  # after
```

An input class built while your modules load leaves the column out in an app without `organizations` too: build it after
`Bast(...)`, or rename the field, to keep it.

An app that must create a row for another organization, or one that belongs to none, writes an action of its own and
checks there who may do it. Check that the rows you already have are in the organization you expect.

If your field named `organization_id` holds something else, rename it. If the first belongs-to `Organization` your model
declares is not the row's owner (a `supplier`, say), the generated `create` now sets it too: write an action of your own for
it, or declare the owner as `organization_id`. See
[Records that belong to an organization](../actions.md#records-that-belong-to-an-organization).

### An extension of a built-in model that would lose something is refused

**Likelihood of impact: low.** Only for an app whose `model_extensions` holds more than fields.

An extension only ever added its fields, relations, indexes and checks to `User`, `Organization`, `Membership` or
`Invitation`. Anything else was left out with no error. Now the app does not start, and the error says what to change:

- **It inherits `ChangeLogged`, `SoftDelete`, `CreatedBy` or `UserStamps`:** inherit `Model`. Nothing was recorded, soft-deleted
  or stamped before, so nothing is lost. To keep the column a stamp added, declare it yourself:
  `created_by: User | None = field(on_delete="set_null")`. Unlike a stamp, `input_model()` then takes `created_by_id`: leave
  it out of what a client may send. `SoftDelete` was already refused on all but `Invitation`. An `is_deleted` column on `Invitation` goes with the next migration.
- **It has a method, a property or a constant:** it now works on the built-in model
  ([an example](https://bast.readthedocs.io/en/latest/orm/extending/#add-a-method-or-a-property-to-user)). Rename one that has the name of
  something the model has, such as `save` or `is_active`: it never replaced that, and now stops the app from starting. So does
  a special method other than `__str__` and `__repr__`.
- **It inherits `abc.ABC`, a `Protocol` or a generic class, or has a metaclass or `__slots__`:** leave that out. The methods work
  without it.
- **It uses SQLAlchemy's `@validates` or `@reconstructor`:** remove it. Neither ran for the built-in model before. Use `Meta.checks`
  for a rule on your own fields, or call a plain method.
- **It has something named `organization_id` or `is_deleted`:** rename it. Bast reads these names on its own models.
- **Two extensions of one model have a method, a property or a constant of the same name:** rename one, or move it to a base that
  both inherit.
- **It has a `field(...)` with no type annotation:** add the type, then run `panther migration:create` and
  `panther migration:run`. There was no column.
- **It gives a field of its own base a new default with no annotation:** set the default where the field is declared. It changed
  nothing.
- **It has a name that starts with `_bast_` or `_sa_`:** rename it.

### `paginate()` refuses to sort by a hidden field

**Likelihood of impact: low.** Only for a query with `order_by()` on a `field(hidden=True)`, or on `is_deleted`, that ends in
`paginate()`.

It raises `ConfigurationError`, because a cursor holds the values the page is sorted by. Sort by another field, or use
`page()`, which has no cursor:

```python
page = await User.query().order_by("internal_score").paginate(after=cursor)  # before
page = await User.query().order_by("internal_score").page(number)  # after
```

### A result whose annotation cannot be read is refused

**Likelihood of impact: low.** Only for an action whose return type is or holds a `NamedTuple`, a `TypedDict` or a dataclass
with a field whose type names something Python cannot find when the app runs: usually a class imported under
`if TYPE_CHECKING:`. A field of a class it extends counts too, and so does an `InitVar` of a dataclass. A `ClassVar` of a
dataclass does not count; one of a class that extends a `NamedTuple` does, because Pydantic cannot build that class. A method,
a property or a constant of the class with the same name does not stand in for the missing type.

The app used to start, though Bast could not know what the result holds. Now it does not start, and the error names the
action, the class and the missing name. Import the name normally:

```python
if TYPE_CHECKING:
    from shop.money import Money  # before
```

```python
from shop.money import Money  # after
```

A class defined inside a function or inside another class is not found either when it is named in quotes, or with no quotes
under `from __future__ import annotations`: define it at the top level of its module. A class that names itself
(`next: "Chain | None"`) is fine.

### A `float` field is 64 bits on MySQL and MariaDB: run a migration

**Likelihood of impact: high** for an app on MySQL or MariaDB whose models have a `float` field. No other database is affected.

The column was a 32-bit `FLOAT`, which cannot hold most Python floats. A filter such as `where(score=0.1)` found nothing, and
paging a list sorted by a `float` repeated or skipped records. The column is now a `DOUBLE`, which holds every one.

Run these **with `DATABASE_URL` on MySQL or MariaDB**. On SQLite, `migration:create` answers "No changes detected":

```bash
panther migration:create -m "64-bit floats"
panther migration:run
```

- **Digits already lost do not come back.** The migration keeps what each row really holds. MySQL and MariaDB used to show it
  rounded to about 6 digits, so old rows read differently afterwards:

    | Saved | Read before | Read after |
    |---|---|---|
    | `0.1` | `0.1` | `0.10000000149011612` |
    | `1 / 3` | `0.333333` | `0.3333333432674408` |
    | `1234567.891` | `1234570.0` | `1234567.875` |

    Paging is right for old rows too. A filter for `0.1` finds an old row only after `0.1` is written to it again: set the
    field and save, or round the column. Loading a record and saving it as it is changes nothing.
- **You can round old rows yourself, after the migration, if you know how many places they had.** For a column that only ever
  held 2 places: `UPDATE items SET score = ROUND(score, 2)`. It is right only for numbers of about 7 digits in all, so below
  100,000 with 2 places: a saved `1234567.89` becomes `1234567.88`. Back up first. Bast does not round, because it cannot
  know the number of places.
- **Plan for a large table.** The database rewrites it, and writes to it may wait until that is done.
- **A rollback narrows the columns again, and the digits are lost for good.** Back up first. It fails at a value past about
  3.4e38, and the columns it changed before that one stay narrowed. Look for such values first:
  `SELECT COUNT(*) FROM items WHERE ABS(score) > 3.4e38`. A server without strict SQL mode does not fail: it stores 3.4e38.
- **If you also run your migrations on SQLite**, for development or tests, this revision fails there with a syntax error. SQLite
  has nothing to change. If the revision holds only these changes, start both `upgrade()` and `downgrade()` with:

    ```python
    if op.get_context().dialect.name == "sqlite":
        return  # already 64 bits
    ```

### `SENTRY_DSN` turns on Bast's own error reporting

**Likelihood of impact: low.** Only for an app whose environment already has `SENTRY_DSN`, for a `sentry_sdk.init` of its own.

Bast now reads `SENTRY_DSN` and reports the app's errors itself, with no personal data. Without `sentry-sdk` 3.1 or later the
app refuses to start: install `Bast[sentry]`. Then remove your own `sentry_sdk.init`, or each error arrives twice. To keep your own
and leave Bast's off, set `ERROR_REPORTERS=[]`. See [Error reporting](../deployment/error-reporting.md).

### A disk of your own needs `copy`, versions and `FileInfo`

**Likelihood of impact: low.** Only for an app with its own class that implements the `Disk` protocol, or that compares the
result of `info()` with a `StoredFile`.

- **Add `copy(source, target, *, version=None, content_type=None)`** to your disk.
- **Take `version: str | None = None`** in `read` and `stream`, and raise `FileChanged` when the file is not that version.
- **Return a `FileInfo` from `info()`**: a `StoredFile` with a `version` that changes when the file or its content type is replaced.
- **Compare fields, not objects.** A `FileInfo` is not equal to a `StoredFile` with the same values.

`bast.storage.testing.DiskContract` tests all of it. See [Copying a file](../features/storage.md#copying-a-file).

### `lookup_invitation` is a built-in action

**Likelihood of impact: low.** Only for an app with `organizations` and `mail` that serves Bast's `accept_invitation`
and has an action of its own named `lookup_invitation`, or one served at the same REST path or GraphQL field.

Bast now serves `lookup_invitation` (`POST /api/auth/invitations/lookup`): what an invitation link is for, read before
accepting it.

- Such an app does not start until you rename yours or move it, or turn Bast's off with
  `organization_actions = {"lookup_invitation": False}`.
- It is off whenever `accept_invitation` is turned off, so an app that did that has nothing to change. To keep it beside
  your own accept action, name it: `organization_actions = {"accept_invitation": False, "lookup_invitation": True}`.

See [What a link is for, before accepting](../features/organizations.md#what-a-link-is-for-before-accepting).

### An open invitation can be edited, and `InvitationDraft.resend_of` is `invitation_id`

**Likelihood of impact: low.** For an app whose `InviteMember` override reads `draft.resend_of`, that has an action of its own
named `edit_invitation`, or that keeps its own rules or data with an invitation. There is no migration.

Bast now serves `edit_invitation`, which changes the role of an invitation nobody has accepted yet. The link already mailed
keeps working, and Bast does not tell the person.

- **Rename `draft.resend_of` to `draft.invitation_id`** in `InviteMember.check`. It is still None on a new invitation, and is
  now set on an edit as well as on a resend. On an edit, `draft.role` is the new role, so a limit on roles in `check` holds
  there.
- **Leave `draft.invitation_id` out of a count** in `InviteMember.check` (seats, a quota). Otherwise a full organization
  cannot edit or resend an invitation it already counts.
- **`InviteMember.check` gets only the defaults of its `Extra`** on an edit, as on a resend, and an empty `ExtraInput` when a
  field has no default: test for that before you read a field.
- **If you have your own rule on who may cancel, add it to `EditInvitation.check`**, whether it is in `CancelInvitation.check` or
  in a cancel action of your own. Otherwise someone may edit an invitation they cannot cancel. A rule about roles in
  `InviteMember.before_delivery` belongs there too.
- **`InviteMember.hold` can now be called on an edit:** when the role of an invitation already mailed changes. `True` refuses the
  edit (`422`, `held`), because the link is out and would give the role with no approval. A rule in `hold` about your own fields
  must be in `EditInvitation.check` too.
- **If your own rows depend on the role**, change them in `EditInvitation.edited`.
- **Whoever edits an invitation becomes its sender** (`invited_by`): removing or suspending them cancels it.
- **To leave it out,** set `organization_actions = {"edit_invitation": False}`. It is already off in an app that turns
  `invite_member` off, unless you name it. An `edit_invitation` action of your own needs it off too.
- An action of yours that writes `Invitation.role` can call `change_invitation_role(ctx, invitation_id, role)` instead, which
  checks who may give which role.

See [Editing an invitation](../features/organizations.md#editing-an-invitation).

### `roles.grant` and `members.act_on` are policies Bast asks

**Likelihood of impact: low.** Only for an app that already registers a policy named `roles.grant` or
`members.act_on`, or whose own subclass of a Bast member, invitation, API key or role action has a `policy` that lets in
someone who is not an owner or admin.

Bast now asks `roles.grant` before a role is handed out (invitations, API keys, assigned roles) or taken back (a
cancelled invitation, a revoked key), and `members.act_on` before a member is removed, suspended or reinstated. An app's
own policy under either name takes the place of Bast's default, so if yours means something else, rename it.

Your subclasses ask them too, whatever `policy` they have, unless they replace Bast's `handle`. For example,
`class SupportInvite(InviteMember)` with `policy = "support.act"` let a `support` user invite a plain `member`; now it answers `403`
`Your role cannot grant this role`, because by default someone below admin hands out only a role they hold, and acts only
on people with one. Register your own `roles.grant` and `members.act_on` that allow what those callers may do. See
[Replacing Bast's own policies](../policies.md#replacing-basts-own-policies).

### SQL Server: a row lock counts as a write

**Likelihood of impact: low.** Only on SQL Server, for code that locks rows with a table hint.

On the other databases a row lock (`SELECT ... FOR UPDATE`) already counts as a write. On SQL Server the hint that does the
same was not noticed. Now a hint that holds a lock until the transaction ends counts as one: `UPDLOCK`, `XLOCK`,
`TABLOCKX`, `HOLDLOCK`, `SERIALIZABLE` and `REPEATABLEREAD`. What changes:

- **A read-only action (`mutates = False`) that sends one is refused**, with the same `ConfigurationError` as any write.
  Drop `mutates = False`, or the hint. `Query.for_update()` was already refused there.
- **A plain `bast.context()` that only locks rows is now audited**, as on the other databases.

### `save()` refuses a value its field does not hold

**Likelihood of impact: high** for every app that uses the `database` feature.

`save()` now checks a record against its model before the database sees it. A value the field does not hold is
`InvalidInput` (`422 validation_error`), naming every wrong field. Before, each database did something else: SQLite
stored almost anything, and the others converted, rounded or raised their driver's own error. See
[What `save()` checks](../models.md#what-save-checks).

Rows already stored are not touched, and they still save while you do not change the wrong field. No migration is needed.

If your code catches the error from saving a record it loaded, set all the changes again before the next save: the refused
save reads the record back as stored.

**A `Decimal` with too many places is refused, no longer rounded.** This is the change you are most likely to meet, in
amounts your code calculates. Round them yourself:

```python
order.tax = order.total * Decimal("0.075")  # before: the database rounded it, and not all of them alike
order.tax = (order.total * Decimal("0.075")).quantize(Decimal("0.01"))  # after
```

Trailing zeros do not count: `Decimal("10.500")` still saves to a field of 2 places.

**A `float` or text is not a `Decimal`.**

```python
order.total = 9.99  # before
order.total = Decimal("9.99")  # after; a whole number (order.total = 10) still works
```

**Text, a `float` or a `bool` is not an `int`, and text, a `Decimal` or a `bool` is not a `float`.**

```python
note.position = request["position"]  # before: "5" was stored as 5 on SQLite and MySQL, an error on PostgreSQL
note.position = int(request["position"])  # after
```

**A number or text is not a `bool`.**

```python
note.pinned = 1  # before
note.pinned = True  # after
```

**Text is not a `UUID`, a `datetime` or a `date`, and a `datetime` is not a `date`.**

```python
note.key = "0198c0de-0000-7000-8000-000000000000"  # before
note.key = UUID("0198c0de-0000-7000-8000-000000000000")  # after

invoice.due_on = datetime.now(UTC)  # before
invoice.due_on = datetime.now(UTC).date()  # after
```

**Text over `max_length`, and a value a `Literal` does not list, are refused on SQLite too.** SQLite stored both, and the
other databases stored a short enough wrong choice.

```python
note.title = title  # before
note.title = title[:200]  # after, if cutting it is right for your app; else tell the user
```

**Text with a NUL character is refused everywhere,** as PostgreSQL always did.

```python
note.body = body  # before
note.body = body.replace("\0", "")  # after
```

**`None` in a required field names the field.** It was already refused. Its entry in `details` is now `missing`, and
`error.database` is `None`, since the database is no longer asked.

```python
def title_is_missing(error: InvalidInput) -> bool:
    return error.database is not None and error.database.code == "23502"  # before
    return "title" in (error.details or {})  # after
```

**A default its field does not hold stops the app at start,** with a `ConfigurationError` naming the field.

```python
price: Decimal = 0.5  # before
price: Decimal = Decimal("0.5")  # after
```

**`Query.update()` gives the same codes as `save()`,** in place of `invalid_value`. Only a hidden field still gets
`invalid_value`. Text with a NUL character is refused there too.

```python
{"total": [{"code": "invalid_value", "message": "Invalid value"}]}  # before
{"total": [{"code": "decimal_max_places", "message": "Decimal input should have no more than 2 decimal places"}]}  # after
```

A belongs-to id of the wrong type (`customer_id="7"`) is `int_type`, no longer `not_found`.

**A `bast.context()` raises `InvalidInput` for a change the database refuses as it ends,** when you made the change without
calling `save()`. It raised SQLAlchemy's error. A lock wait and a lost connection are raised as before.

```python
REFUSED = sqlalchemy.exc.IntegrityError  # before: what to catch around `async with bast.context(...)`
REFUSED = bast.InvalidInput  # after
```

In an action, a value PostgreSQL or SQL Server refused could be a `500`. It is a `422` on every database.

To find what is affected, run your test suite: the check gives the same answer on SQLite as on your production database. A few
[limits of one database](../models.md#what-save-checks) still show only there.

### After the database refuses a statement, the context is finished

**Likelihood of impact: medium** for an app that catches a database error inside a context, an action or a job.

Any statement the database refuses now rolls back everything its context did, on every database, and every later use of the
context raises `bast.TransactionRolledBack`, its normal end included. Before, only a refused `save()` or `delete()` did. After a refused
`update()`, a lock that was not free, a deadlock or SQL of your own, SQLite, MySQL, MariaDB and SQL Server stored the rest of the work, and
PostgreSQL stored nothing but reported success.

If the error leaves your context, action or job, nothing changes. If you catch it inside and go on, run the statement in a savepoint:

```python
try:
    async with ctx.session.begin_nested():  # new: only this block is undone
        await Product.where(id=1).update(code="new")
except InvalidInput:
    ...  # the context goes on
```

- An action that catches a refusal without a savepoint and returns now answers `500` and is audited as `failed`. A job fails and is retried.
- Put the `try` around the savepoint. A block that catches the refusal inside now raises `TransactionRolledBack` as it ends.
- `except PendingRollbackError` becomes `except bast.TransactionRolledBack`. A context whose statement was cancelled raises it too.
- See [After a refusal, the context is finished](../reference/errors.md#after-a-refusal-the-context-is-finished).

### A `float` field refuses infinity and NaN

**Likelihood of impact: low.** It affects PostgreSQL apps that store infinity or NaN in a `float` field, and SQLite apps that
store infinity. MySQL, MariaDB and SQL Server never took them.

Setting one on a record and saving it is now `InvalidInput`, with the code `finite_number`. A field whose default is one stops
the app at start with a `ConfigurationError`. Use `None` for "no limit" or "not measured":

```python
limit: float = float("inf")  # before
limit: float | None = None  # after
```

Rows that hold infinity or NaN still load, and still save while you do not change that field. If a required field becomes
optional, as here, run `panther migration:create` and `panther migration:run`, then replace the stored values with SQL.

### The audit log and the change log store less personal data by default

**Likelihood of impact: high** for every app with the `audit` feature. From the next deploy, new entries in both logs
hold:

- **emails masked** under the keys `email` and `new_email` (`ada@example.com` is stored as `a***@example.com`), in
  the audit log's `inputs` and the change log's `changes` and `metadata`;
- **the caller's network, not the whole address** (`AUDIT_CLIENT_ADDRESS=truncate`: `203.0.113.7` is stored as
  `203.0.113.0`, an IPv6 address as its `/48`; a value that is no IP address, such as a test client's name, is not
  kept).

Entries already stored are not rewritten. No migration is needed: the columns are the same.

Both logs also have a retention now, **365 days** (`AUDIT_RETENTION_DAYS`, `CHANGE_LOG_RETENTION_DAYS`). Older
entries become prunable, but **nothing is deleted on its own**: they stay until you run `panther audit:prune` (and
`panther audit:prune --change-log`), as the database role that owns the tables. Schedule it to keep the retention.

- **To keep today's behaviour,** set `Bast(audit_redaction={})`, `AUDIT_CLIENT_ADDRESS=keep`,
  `AUDIT_RETENTION_DAYS=0` and `CHANGE_LOG_RETENTION_DAYS=0` (`0` keeps entries for ever).
- **If you look entries up by a full email or IP address,** search the masked form (`a***@example.com`, the
  network), or opt back in for that key: `Bast(audit_redaction={"new_email": "mask"})` keeps `email` whole.
- **Tests that assert an email or an address in an entry** see the masked forms; pin the old behaviour in those
  tests' own settings, or assert the new forms.
- **List your own personal keys** (`phone`, `name`, ...) to mask, remove or hash them:
  `Bast(audit_redaction={**bast.DEFAULT_AUDIT_REDACTION, "phone": "mask"})`. A mapping of your own replaces the
  default.
- See [Personal data](../features/audit.md#personal-data) and
  [Retention and pruning](../features/audit.md#retention-and-pruning).

### A call that needs an organization and names none is refused

**Likelihood of impact: high** for an app with `organizations` whose clients do not always send the organization header.
None for any other app.

Such a call used to get an empty list, a `404`, or `403` `forbidden` when a role or a save was involved. A signed-in
caller now gets **`403` `organization_required`** on every door. A signed-out one gets `401` where the call reaches an
organization's records. In GraphQL that includes a relation to an
organization's records; on a page, a user who has not chosen an organization sees "Choose an organization first". Jobs,
scripts and public actions do not change.

- **Send the organization header** from every client.
- **For an action that also works without an organization,** or is for your own staff, set `needs_organization = False`.
- **A client that checks for `forbidden`** may need to check for `organization_required` too.
- See [A call that names no organization](../features/organizations.md#a-call-that-names-no-organization).

### A global record's history hides other organizations' entries and people: run a migration

**Likelihood of impact: high** for every app with the `audit` feature: `bast_changes` has a new nullable column,
`acting_organization_id`. Run `panther migration:create` and `panther migration:run`. Until it has run, saving a
`ChangeLogged` record, `record_event()` and reading `ChangeEntry` fail.

The rest is for an app with `organizations` that reads the change log.

`for_record()` used to return every organization's entries when there was no organization. A signed-in call that names
none now gets `403` `organization_required`. A public action, an action with `needs_organization = False`, a script and
a job get the entries that belong to no organization, and nothing for a tenant model's record.

- **A script or support tool that needs every organization's entries** asks for them:
    `ChangeEntry.where(target_type="plans", target_id=plan.id).order_by("id")`. Keep it to your own staff.
- **An entry of a global record shows the person only to the organization they acted in.** For anyone else `actor_id`,
    `client_address` and `user_agent` are `None`. The user stamps are left out of `changes` for everyone. Entries of no
    organization from before the migration do not say where the person acted, so `for_record()` hides the person from
    everyone. An organization's own entries (`organization_id`) stay whole to it.
- **`aggregate()`, `for_update()` and ordering by a hidden field** are refused on a `for_record()` query. Use
    `ChangeEntry.where(...)`.
- **If an action showed `for_record()` of a global record,** treat what it sent as seen by other organizations.
- See [Read the log](../how-to/change-log.md#read-the-log) and
    [Who sees the person](../how-to/change-log.md#who-sees-the-person).

### An action's record of another organization is refused for global models too

**Likelihood of impact: medium** for an app with `organizations` whose actions or jobs take a record parameter of a
global model whose rows belong to an organization: `Membership`, `Invitation`, `ApiKey`, `AuditEntry`, or a model of
yours with `Meta.global_model = True` and an `organization_id` or a belongs-to `Organization`. None for any other app.

The documentation said that another organization's id is a `404` for every record parameter, but for these models Bast
loaded the row. It is now the same `404 not_found` as an unknown id, on every door and in jobs. To find what is
affected, search your actions, jobs and reports for a `handle` or `query` parameter typed as such a model.

- **An action that means to reach other organizations** (a support tool, "leave this organization" from a list of
  the caller's memberships) names the parameter: `across_organizations = ("membership",)`. It must then check for
  itself who may see the record.
- **A `public` action with such a parameter refuses to start** until it does the same, because a public action runs in
  no organization. The error names the action, the parameter and the line to add. An invitation landing page is the
  usual case.
- **A row whose organization is `NULL` is refused too.** If your app keeps rows that every organization shares, opt
  the parameter out and check `organization_id` in `handle`.
- **Code that runs an action or a job in no organization** (a script, `dispatch()` outside a context, a schedule entry
  with no `organization`) gets `NotFound` for such a parameter. Run it in the record's organization, or opt out.
- **Jobs already queued** when you deploy are checked when they run. One that names another organization's row, or
  that was queued in no organization, does not run its `handle`: it is parked as `failed` with `NotFound`, without a
  retry, and shows in `panther jobs:failed`. Add the opt-out and deploy, then queue it again with
  `panther jobs:retry JOB_ID`.
- **The generated `get`, `update` and `delete`** of such a model refuse another organization's row, with no opt-out.
  Write an action of your own if some callers may reach it. If the model's `get` policy lets anonymous callers in, they
  now always get `404`, because they act in no organization: serve them a `public` action that opts out.
- **Any field named `organization_id` counts,** whatever its type or meaning. If yours holds something else, such as
  another system's id, rename it (the column too, with a migration). Until then its records are refused: `404`, or
  `422` for a type that is not a number or text, such as a UUID.
- **A model of this kind that overrides `find_or_fail`:** Bast asks the override only about a row it already found in the
  caller's organization. The override can hide more rows, but no longer reach more, such as soft-deleted ones.
- **Realtime:** subscribing to such a record needs the same as `get`, and a change to another organization's row is no
  longer delivered. Before, it was only when code acting in the subscriber's own organization made the change.

Your own queries (`Membership.find(...)`, `Membership.where(...)`) have not changed: they get no organization filter on a
global model. The generated `list` has, see
[above](#the-list-and-search-of-a-global-model-hold-one-organizations-rows). A parameter typed `User` or `Organization` still loads any row. See
[Records that belong to an organization](../actions.md#records-that-belong-to-an-organization).

### Error messages never repeat the caller's value

**Likelihood of impact: low**, for a client or test that matches the text of a GraphQL `bad_request` about a value,
a few Pydantic messages, or a `details` path under a key that is not a name. Codes, statuses and the `details` shape
are unchanged: match on those.

- **GraphQL value errors read `<where>[ at <path>]: <rule>`.** `Variable '$flag' has invalid value: Boolean cannot
  represent a non boolean value: '...'` is now `Variable '$flag': a Boolean is true or false`; inside an input
  object or a list the field path follows (`Variable '$invite' at items.0.qty: ...`), for Bast's own scalars and
  enums too (`Variable '$invite' at role: not one of Role's values`, which named only `$invite` before). A literal
  reads `Argument 'flag': ...`. graphql-core's "found: ..." never reaches the client. See
  [the GraphQL error shape](https://bast.readthedocs.io/en/latest/reference/errors/#the-graphql-error-shape).
- **A key the input does not take is named only when it is a name:** `InviteInput has no field 'nickname'`, but
  `InviteInput has no such field` for a key such as `owner@example.com`. In REST, MCP and WebSocket `details`, an
  `extra_forbidden` entry, or an entry under a mapping's key, sits under the key's parent (or `__root__`) when the
  key is not a GraphQL-style name of at most 64 characters (a number or a UUID as a key included: `by_day`, not
  `by_day.5`). The input's own field names and aliases are always shown. A repeated query parameter or multipart
  part whose name is not a name reads `A query parameter was sent more than once` (or `A field ...`), under
  `__root__`.
- **Syntax errors stop before a quoted string or number:** `Syntax Error: Expected Name, found String.`
  Quoted punctuators stay (`Syntax Error: Expected ':', found Name.`).
- **Pydantic messages that quoted the input are the rule alone:** `Input should be a valid UUID` (it quoted the
  character the UUID stops at), `Input tag found using 'kind' does not match any of the expected tags: 'a', 'b'`,
  `List should have at least 2 items after validation` (without `not 1`), and the date, time, URL and JSON
  parsers' messages without their note on the input; Pydantic's own `zoneinfo_str`, `byte_size_unit`,
  `import_error`, `base64_decode` and `payment_card_number_brand` messages, and `EmailStr`'s
  `value is not a valid email address` without its reason. The codes are Pydantic's types, as before.
- **Your validators' messages are passed on as written:** never put the value in a `ValueError`'s message.

### An `auth` app outside local and test must turn on the sign-in protections, or name them

**Likelihood of impact: high** for every deployed app with the `auth` feature. A new setting, `APP_ENV`, says
where the app runs, and **unset it is `production`**. Outside `APP_ENV=local` and `APP_ENV=test`, start-up now
refuses an `auth` app (a `ConfigurationError` naming each setting) whose `EMAIL_VERIFICATION` is `off`, whose
`LOGIN_LOCKOUT_ATTEMPTS` is 0 or whose `SESSION_MAX_AGE` is unset. All three were the defaults, so an app that
never set them no longer starts.

- **A production sign-in app must turn on the `rate_limits` and `mail` features**, because the lockout needs
  `rate_limits` and email verification needs `mail`, then set `EMAIL_VERIFICATION` (`optional` or `required`),
  `LOGIN_LOCKOUT_ATTEMPTS` and `SESSION_MAX_AGE`. **Or opt out by name:** list each protection the app leaves off
  on purpose in `AUTH_PROTECTIONS_OFF` (`EMAIL_VERIFICATION`, `LOGIN_LOCKOUT_ATTEMPTS`, `SESSION_MAX_AGE`); start-up
  logs a warning for each. Each is required only while the app serves a Bast action it guards: an app that switches
  off `register`, every action that checks a password or `refresh` needs fewer or none. Every `panther` command
  that builds the app is refused the same way, so a deploy step that runs `panther migration:run` or
  `panther key:rotate` needs the settings too.
- On a developer's machine, set `APP_ENV=local` in `.env`. A project from `panther new` has it already in new
  projects; add it to an older project's `.env` (never to what you deploy).
- Test suites on the `bast_settings` fixture need nothing for the apps it builds: it sets `APP_ENV=test`. A suite
  that builds its own `Settings(...)` passes `app_env="test"`, and a `tests/conftest.py` that imports an `app.py`
  building `app = create_app()` at import sets `os.environ["APP_ENV"] = "test"` before it, as `panther new`'s does.
- **An existing project's own `tests/conftest.py` needs one line**, next to the other `os.environ[...]` lines
  `panther new` wrote there: `os.environ["APP_ENV"] = "test"`. New projects have it. Without it, a run with no
  `.env` (a fresh clone, CI) imports `app.py` as `production` and its `auth` app is refused.
- See [In production: the sign-in protections](../features/auth.md#in-production-the-sign-in-protections).

### On SQLite, deleting a record other rows still point at is refused

**Likelihood of impact: medium** for an app that uses SQLite, in development and tests above all. None on the other
databases, which already refuse it.

Bast leaves SQLite's foreign keys off, so deleting a record that rows still pointed at used to succeed there and
leave those rows pointing at nothing. PostgreSQL, MySQL, MariaDB and SQL Server refuse the same delete. Now SQLite does
too: `delete()`, `force_delete()` and the generated delete on every door raise `InvalidInput`
("This Order is still referenced by other records", a 422 on REST) when a row points at the record through a relation
with `on_delete="restrict"` or no `on_delete`. A tenant model's row counts for its organization. So does a row the caller
cannot see, such as another organization's or a soft-deleted one. A soft delete is not affected.

- **A test or a script that now fails would have failed on your production database.** Delete the rows that point at the
  record first, or give their relation an [`on_delete`](../models.md#when-the-target-is-deleted-on_delete).
- **Rows already left pointing at nothing are not repaired.** Find them with SQLite's own check, which changes nothing:

    ```bash
    sqlite3 app.db "PRAGMA foreign_key_check;"
    ```

    Each line is a row to fix: its table, its `id`, the table it points at, and the number of the foreign key (listed by
    `PRAGMA foreign_key_list(<table>)`). Delete the row, or point it at a record that exists.
- **One delete PostgreSQL allows is refused on SQLite,** as on SQL Server: a `cascade` that deletes two rows, one of them
  pointing at the other, when the one pointed at goes first. Delete the rows that point at the other first, or give
  that relation `on_delete="cascade"` or `"set_null"`. See
  [Who runs the action](../models.md#when-the-target-is-deleted-on_delete).
- **Removing a member is refused too** (not under `DELETE_MODE=soft`, which deletes nothing), when a row of
  yours points at the membership with `on_delete="restrict"` or no `on_delete`. The answer is the general one, "The request conflicts with existing data or contains an invalid value",
  as on the other databases. The member keeps their access: delete that row first, or end the access with
  `suspend_member`.
- **Only deletes through Bast are checked.** A raw SQL delete, and a save that points at a row that does not exist, still
  go through on SQLite.

### A blank setting means its default, and a refused setting is a `ConfigurationError` that withholds its value

**Likelihood of impact: medium** for an app or test that catches the error `Settings(...)` raises, or that sets a
variable to an empty value on purpose.

- **A blank value means the setting's default.** A variable that is empty or only whitespace, in the environment
  or in `.env`, now gives the default. Coolify and docker-compose hand a declared but unset variable to the app as an
  empty string; `DEBUG=`, `GRAPHQL_MAX_TOKENS=` and `ERROR_CODES=` used to stop the app at start-up, and now give
  the default. A blank real variable still hides `.env`'s value, as any real variable does: a `.env` left in a
  container by mistake never fills it. Values given in code (`Settings(app_name="")`) are kept as they are, and
  `bast.settings.env(name)` follows the same rule (a blank variable is `None`).
- **An empty value that meant something now means the default.** Write it another way:
    - `CORS_ALLOWED_METHODS`, `CORS_ALLOWED_HEADERS` and `CORS_EXPOSED_HEADERS`: empty was an empty list. Write `[]`
      for one now (a JSON list is already accepted).
    - Every other text setting with a default (`APP_NAME`, `APP_URL`, `ORGANIZATION_HEADER`, `MAIL_MAILER`,
      `MAILGUN_ENDPOINT`, `STORAGE_DISK`, `STORAGE_ROOT`, `VIEWS_TEMPLATES_DIR`, `VIEWS_STATIC_DIR`, `STATIC_URL`,
      `VIEWS_CSP`, `SIGN_IN_PATH`, `REALTIME_REDIS_CHANNEL`, `CACHE_STORE`, `SEARCH_BACKEND`, `CACHE_PREFIX`): empty
      was the empty text, which start-up refused for most of them; it is now the default. An empty text cannot be
      set from the environment any more.
    - `CACHE_PREFIX` with `config/cache.py`: an empty one gave each store the prefix `<name>:`; it now gives
      `bast:cache:<name>:`, so the cache starts cold. To keep the old keys, give each store its `prefix` in
      `config/cache.py` (`"prefix": "main:"`).
    - Every setting with no default (`APP_KEY`, `APP_KEY_NEXT`, `APP_KEY_PREVIOUS`, `DATABASE_URL`, `REDIS_URL`,
      `MAIL_HOST`, `MAIL_USERNAME`, `MAIL_PASSWORD`, `MAIL_FROM_ADDRESS`, `MAILGUN_DOMAIN`, `MAILGUN_SECRET`,
      `RESEND_KEY`, `SES_KEY`, `SES_SECRET`, `SES_REGION`, `SES_PROFILE`, `SPACES_KEY`, `SPACES_SECRET`,
      `SPACES_REGION`, `SPACES_BUCKET`, `SPACES_ENDPOINT`): empty was the empty text, now it is unset. Notably an
      empty `MAIL_USERNAME` used to make the SMTP mailer sign in with an empty name; now it does not sign in.
    - `TRUSTED_PROXIES` of only spaces is now empty, its default.
- **`Settings(...)` raises `ConfigurationError`, not pydantic's `ValidationError`** (or pydantic-settings'
  `SettingsError` for a JSON setting that is not JSON). The message names each refused variable and the rule it
  broke, never its value: `Invalid settings (values withheld): DATABASE_POOL_SIZE: Input should be greater than or
  equal to 1`. Nothing is chained to it, so a traceback or an error tracker shows no value from the environment or `.env`
  either (a value your own code passes to `Settings(...)` is still in your code's frames). Bast's own
  messages no longer quote the value (an unknown `ERROR_CODES` key or `AUTH_PROTECTIONS_OFF` name, a
  `TRUSTED_PROXIES` entry, the numbers behind a `GRAPHQL_MAX_CONNECTIONS` refusal). pydantic's own type and range
  messages are still shown (`Input should be a valid integer`), but any other message (a validator in your own
  `Settings` subclass, a library's error, a pydantic message that repeats part of the input, such as a UUID's bad
  character or a union's tag) reads `is not a valid value`, since it may quote the value. Catch `ConfigurationError` (`bast.errors`) where you caught `ValidationError`, and match on
  the variable's name in capitals.
- **A `.env` that is not UTF-8** is refused the same way (`.env is not valid UTF-8`), rather than with a decoding
  error that holds the whole file.
- **`REDIS_URL` is checked when the settings are read**, as redis-py reads it (when redis is installed). A URL it
  cannot read (another scheme, a port that is not a number or out of range, an option value of the wrong type) is
  refused at start-up by name, instead of failing when a feature connects with a message that could quote part of
  the password. An option redis-py reads but the client rejects later (an unknown name, a negative pool size) is
  still refused only when a feature connects. Whether or not redis is installed, a URL with an `@` after the
  host is refused too: an unencoded `#`, `/` or `?` in the password ends the host early, so percent-encode them,
  and write an `@` in a path or an option value (`unix:///run/redis@1.sock`, `?client_name=app@web1`) as `%40`.
- See [How settings are loaded](../reference/settings.md#how-settings-are-loaded).

### A GraphQL result that may be `None` is nullable in the schema

**Likelihood of impact: medium** for an app with generated GraphQL client types and a result of one of the types below.
No impact otherwise.

A field of a result class was nullable in GraphQL only when its type was one type `| None`. Any other type that allows
`None` was `JSON!`, so a `None` the action was free to return was answered `internal_error`. These are now nullable:

| In a result | Before | Now |
|---|---|---|
| `data: Any`, `data: object` | `JSON!` | `JSON` |
| `value: int \| str \| None` | `JSON!` | `JSON` |
| `kind: Literal["a", None]` | `JSON!` | `JSON` |
| `nothing: None` | `JSON!` | `JSON` |
| `raw: JsonValue`, or another alias of a type above | `JSON!` | `JSON` |
| a type variable left open (`value: T` in a generic class used without its type) | `JSON!` | `JSON` |
| a `RootModel` of a type that allows `None`, or an enum with a member whose value is `None` | `JSON!` | `JSON` |
| `rows: list[Any]`, or a list of any type above | `[JSON!]!` | `[JSON]!` |

Values are sent as before, and queries need no change. Arguments and input fields keep their types.

Bast's own check of a result now follows the same rule, on every door. It used to refuse a `None` in a field typed
`JsonValue`, a generic alias (`type Maybe[V] = V | None`), or a union whose only `None` is inside a `Literal`
(`int | Literal["a", None]`), so REST answered 500 for it. It is now `null`. If you added `| None` to such a field to
avoid the error, you can remove it. A `None` the type does not allow is still refused.

- **If you generate client types,** run the generator again. These fields and list items may now be `null`: handle that
  where your client's type checker asks.
- **If a value is never `None`,** say so in the type (`int | str`, not `Any`), and the field stays non-null.

### A GraphQL mutation whose result cannot be sent saves nothing

**Likelihood of impact: low.** It matters to an app whose mutation returns a value GraphQL cannot send, or whose event
handlers change the object an action returned.

GraphQL used to build a mutation's answer after the commit. A result it could not send (an `int` past 32 bits in an
`Int` field, a `None` where the type has no null) was answered `internal_error` with the write already saved, so a
client that retried wrote twice. The answer is now built and checked just before the commit, as on REST, and such a
mutation is rolled back. There is no setting for the old behaviour. What clients and your code can notice:

- **The whole mutation field is `null`** when a value in it cannot be sent. Before, only the nearest field that may be
  null was, and the rest of the object was answered.
- **Only the first value that cannot be sent is reported**, not one error for each. Its message, code, path and
  location are as before.
- **The answer shows each record as it is just before the commit.** Values the database or a model hook fills in when
  the record is written are still in it. A change an **event handler** makes to the object the action returned no
  longer is, because handlers run after the commit. Make that change in the action's `handle`.
- **A `null` variable in an `@skip` or `@include` of a mutation's selection refuses it** with `bad_request` ("Variable '$yes': must not be
  null") before its action runs. GraphQL lets a client send `null` for `$yes: Boolean = true`; before, the mutation was
  saved, and it succeeded if the part the directive guards was empty. Send `true` or `false`, or leave the variable out
  to use its default.
- **Computed fields and properties of a result run inside the action**, before the commit, instead of after it. One
  that raises undoes the write (for a Pydantic result it already did).

A relation field still loads after the commit: if it fails, it alone is `null` and the mutation stays saved. Queries,
and every other door, are unchanged. See
[When GraphQL cannot send a mutation's result](../how-to/rest-and-graphql.md#when-graphql-cannot-send-a-mutations-result).

### `validation_error` details have one shape: field to entries, each a code and a message

**Likelihood of impact: high** for a client that reads `details` of a `422 validation_error`, and for an app that
raises `InvalidInput` with `details` of its own, writes a password rule, or raises `DeliveryRefused`.

`details` is now always an object from field path to a list of entries, each `{"code": ..., "message": ...}`, or
`null`, on REST, GraphQL (`extensions.details`), MCP tools, the WebSocket and `bast.testing`'s `Result`. Branch
on, or translate by, `code`; show `message`. See
[Validation error details](https://bast.readthedocs.io/en/latest/reference/errors/#validation-error-details) and
its list of [detail codes](https://bast.readthedocs.io/en/latest/reference/errors/#detail-codes).

- **A failed input check is no longer pydantic's list.** `[{"type": "string_too_short", "loc": ["title"], "msg":
    "String should have at least 1 character"}]` is now `{"title": [{"code": "string_too_short", "message": "String
    should have at least 1 character"}]}`: `type` is now `code`, `msg` is `message`, and `loc` is the key. A nested
    field's path joins its parts with `.` (`items.0.name`), and a problem with the input as a whole is under
    `__root__`. Pydantic's `Value error, ` prefix is removed from messages; such an entry's code is `value_error`.
    The same holds for an oversized `Decimal` (code `decimal_too_long`), and for `InvalidInput` raised by a job's
    `dispatch`. Update a client that reads `type`, `loc` or `msg`.
- **At most 100 problems are named.** A request with more failed checks names the first 100, and adds
    `"__root__": [{"code": "too_many_errors", "message": "…and N more problems"}]` for the rest. Before, every
    problem was listed.
- **Bast's own field errors are entries with a code.** `{"email": "Already registered"}` is now `{"email":
    [{"code": "already_registered", "message": "Already registered"}]}`, and so for every refusal Bast names a field
    in (tokens, invitations, members, organization headers, uploads, queries, search). The password policy's
    messages are entries too (`password_too_short`, `password_too_common`, ...). Update a client that reads the
    value as a string, and match on the code rather than the message.
- **`limit` and `first` name the problem, not the number.** A query's, aggregate's or search's `{"limit": -1}` or
    `{"first": 0}` is now `{"limit": [{"code": "must_be_non_negative", "message": "Must be a non-negative
    integer"}]}` or `{"first": [{"code": "must_be_positive", "message": "Must be a positive integer"}]}`.
- **`InvalidInput(details=...)` takes only that shape.** Give each field a message, an entry
    (`{"code": "title_taken", "message": "Already used"}`, a `bast.errors.FieldError`) or a list of them.
    `details={"title": "Already used"}` still works, with the code `invalid`; give a code of your own so clients
    can tell your refusals apart. Any other shape (a list, a nested object, a number, an empty list, an entry with
    another key, an empty code or an empty message) is a `TypeError` where the error is built, so the request answers
    `500 internal_error` until the raise is changed. Code that reads `exc.details` sees entries, not strings: read
    `entry["message"]`.
- **A validator's own code.** A `ValueError` in a validator is `value_error`. For a code of your own, raise
    pydantic's `PydanticCustomError("out_of_stock", "Not enough stock")`.
- **Bast's own input types have codes of their own.** `Email` refuses with `not_an_email`, `Name` with
    `not_printable`, `Role` with `not_a_role_name`, `BigInt` with `bigint_type` or `bigint_range`, and `Int32` with
    `int32_range`, not Pydantic's `value_error`. The messages are unchanged.
- **Password rules.** The built-in rules now return an entry (`MinimumLength(12)("short", None)` is
    `{"code": "password_too_short", "message": "Must be at least 12 characters"}`), not a str. A rule of your own
    may keep returning a message (code `invalid`) or return an entry.
- **`DeliveryRefused(reason)` needs a snake_case reason** (`[a-z][a-z0-9_]*`, at most 64 characters, such as
    `daily_cap`), because the reason is now the code of its `email` entry. Any other reason (`"Daily cap"`) raises
    `ValueError` in your hook.
- **Unchanged:** the code, status and message of every error, `details: null` for a request refused as a whole,
    and `rate_limited`'s `{"retry_after": n}`.

### Logout ends that sign-in's access token at once: run a migration

**Likelihood of impact: high** for every app with the `auth` feature. `refresh_tokens` has a new nullable column,
`session_id`, and a new index, `ix_refresh_tokens_user_id_session_id` on `(user_id, session_id)`.

- Run `panther migration:create` and `panther migration:run`. Until it has run, signing in, registering and
  refreshing fail.
- **`logout` now ends that sign-in's access tokens at once**, on every door, and closes its open realtime
  connections. The user's other sign-ins keep working. A client that kept using an access token after logging out
  now gets `401 unauthenticated`. Log out with the client's latest refresh token: one already rotated (by another
  tab, say) is revoked already, so logging it out ends nothing.
- **Access tokens carry a new claim, `sid`.** A token without it (every access token issued before the upgrade, and
  any you issue with `issue_access_token` without the new `session=` keyword) is accepted as before, but no logout
  ends it: it lives until it expires (`ACCESS_TOKEN_TTL`) or the user is signed out everywhere. A refresh token from
  before the migration starts a session at its next rotation. See
  [Logging out ends that sign-in](../features/auth.md#logging-out-ends-that-sign-in).
- **Likelihood of impact: low.** A caller step that builds a pending `Caller` from a Bast access token itself should
  pass the token's session (`pending_session`) along with `pending_generation`; one that omits it has the session
  left unchecked. `bast.hooks.user_confirmed` takes the session as a third argument.

### With public ids, the access token names the user by their public id

**Likelihood of impact: only for an app with `public_ids`.** Without public ids nothing changes.

- **An access token's `sub` is the user's public id**, and the token carries `sk: "public"`. Every access token
  issued before the upgrade names the user by primary key, and is refused as `401 unauthenticated`. Clients refresh
  (a refresh token still works) or sign in again. See
  [Access tokens and public ids](../features/auth.md#access-tokens-and-public-ids).
- **`decode_access_token` and `decode_access_claims` return `int | UUID | str`**: the public id with public ids,
  else the primary key, as before. Code that used the result as a primary key should resolve the caller
  (`resolve_request`) instead.
- **`issue_access_token(user.id)` is a `ConfigurationError`** with public ids: pass `access_subject(user)`.
- **A refused in-app notification names users and the organization by public id**: the `422` for sending one
  in an organization to a non-member.

### A new password must not hold a control character

**Likelihood of impact: low.** Setting a password (register, reset, change, accepting an invitation as a new account,
and your own actions through `check_new_password`) now refuses one holding a control character (NUL, a tab, a
newline, DEL, a C1 control) or a lone surrogate: `422 validation_error`, `details.password` (`details.new_password`
for change password) `[{"code": "password_invalid_character", "message": "Must not contain control characters"}]`,
whatever `password_policy` you set. A client that lets a user type a tab or paste a newline into a new password
should show this error, or stop such a character being entered. Existing passwords are not affected: an
account whose password holds one still signs in, and can change it. See [Password policy](../features/auth.md#password-policy).

### Passwords follow a policy, and new addresses follow Django's rule

**Likelihood of impact: medium** for a client that reads a refused password's details, and for an app whose users
register with unusual addresses.

- **A refused password has a new shape.** It is still `422 validation_error`, now with the message "The password
  does not meet the password policy" and `details.password` (`details.new_password` for change password) a list of
  entries, such as `[{"code": "password_too_short", "message": "Must be at least 12 characters"}]`. Before, register, reset and change password answered
  pydantic's list (`[{"type": "string_too_short", "loc": ["password"], ...}]`), and accepting an invitation
  answered `{"password": "Must be at least 12 characters"}`. Update a client that reads either. An empty password,
  or one over 1024 characters, is still refused by the input check (`string_too_short`, `string_too_long`).
- **The input schemas drop `minLength: 12`** on the password of register, reset and change password (the MCP tool
  schemas, and what a client generates from them): the policy is checked by the action, so the schema says only 1 to 1024 characters. The
  cookie change-password form no longer sets `minlength`.
- **The rule itself is unchanged** unless you pass `Bast(password_policy=[...])`: the default is
  `[MinimumLength(12)]`. See [Password policy](../features/auth.md#password-policy).
- **A new address must pass Django's `validate_email` too.** Registering, inviting and changing the address
  (`ChangeEmail`'s `new_email`) now refuse these addresses, which were accepted before:
    - a domain with no dot (`a@intranet`; `localhost` is still accepted);
    - a top-level domain with a digit or of one letter (`a@x.c0`, `a@x.c`), unless it is `xn--` punycode;
    - `_` or another character that is not allowed in a hostname, in the domain (`a@exa_mple.com`);
    - a domain label that starts or ends with `-` (`a@-x.com`, `a@x-.com`);
    - a trailing dot (`a@example.com.`);
    - a non-ASCII local part (`josé@example.com`), and the look-alikes `ſam@x.com` and `ıd@x.com`, which Django
      itself accepts (a deliberate departure from it).
- **Existing accounts are not affected**: signing in and requesting a password reset or a verification link check
  an address with the mail rule alone, so an account saved at `a@intranet` still signs in and gets reset mail.

### Refresh tokens and browser sessions record their sign-in: run a migration

**Likelihood of impact: high** for every app with the `auth` feature. `refresh_tokens` has two new nullable
columns, `session_expires_at` and `credential`. With `views` and `SESSION_STORE=database`, `browser_sessions` has a
new column, `remembered`, NOT NULL with a server default of false.

- Run `panther migration:create` and `panther migration:run`. Until it has run, signing in and refreshing fail.
- Tokens issued before the migration have neither: they slide as before, uncapped, until they expire. Browser
  sessions from before it (in either session store) are not remembered.
- Nothing else changes until you set the new settings: `SESSION_MAX_AGE`, `REMEMBER_SESSION_MAX_AGE` and
  `LOGIN_LOCKOUT_ATTEMPTS` are off by default. `login` takes an optional `remember`, and the cookie sign-in form has a
  "Keep me signed in" box; a page that renders its own `bast/sign_in.html` keeps working without it.
- **Likelihood of impact: low.** A test or a wrapper that replaces Bast's private `_issue_tokens` must take its new
  keyword arguments.

### The `audit` feature adds the change log: run a migration

**Likelihood of impact: high** for every app with the `audit` feature. The feature has a new table, `bast_changes`,
and two triggers on it, `bast_changes_no_update` and `bast_changes_no_delete`, which refuse every `UPDATE` and
`DELETE` of an entry (on SQLite a third, `bast_changes_no_replace`, refuses an `INSERT OR REPLACE` of one).

- Run `panther migration:create` and `panther migration:run`. Autogenerate creates the table and both triggers. Until
  it has run, the app starts, but any write to a `ChangeLogged` model fails.
- On MySQL with binary logging on, creating the triggers needs `log_bin_trust_function_creators=1`, or a migration
  user with `SUPER`.
- Nothing is recorded until a model inherits `ChangeLogged` or your code calls `record_event()`. A model that does
  not opt in writes exactly as before.
- Run the app as a role with `SELECT` and `INSERT` on `bast_changes` only, which does not own it: `TRUNCATE` and
  `DROP TRIGGER` skip the triggers. See [Record changes in the change log](../how-to/change-log.md).

### Users, organizations and memberships can be soft-deleted: run a migration

**Likelihood of impact: high** for every app with the `auth` feature. The `users`, `organizations` and
`memberships` tables each have a new column, `is_deleted`, `NOT NULL` with a database default of false. Every read
of these tables now selects or filters on it.

- Run `panther migration:create` and `panther migration:run` **before** you deploy the new code. Autogenerate adds
  the column to each table with its default, so every existing row stays live, on a table with rows too. Until it
  has run, requests fail. This is needed once, whatever `DELETE_MODE` says.
- Existing apps keep today's hard deletes. `DELETE_MODE` is `hard` by default, so a plain `delete()` of a user,
  an organization or a membership, and `remove_member`, still remove the row.
- To make them soft, set `DELETE_MODE=soft`. `soft_delete()`, `restore()` and `force_delete()` work under either
  mode. A soft-deleted user is refused everywhere an inactive one is, with the same answer, and loses every
  session and token at once, so a reset token it already holds is refused, where an inactive user's still works.
  A soft-deleted user's email address, and a soft-deleted organization's slug, stay taken until `force_delete()`.
  `force_delete()` of a user is refused while a refresh token, password reset, email
  verification link, role, membership, MCP token, browser session or in-app notification, or any row of your own
  that references it without an `on_delete`, still references it. `force_delete()` of an organization is refused
  while a membership, invitation, API key, MCP token, in-app notification or audit entry, or any row of your own
  that references it without an `on_delete`, still references it, and every row of your tenant models does. A
  soft delete leaves all of these rows in place: delete them first.
- **The `email.verified` policy also refuses an inactive user now**, as it refuses a soft-deleted one. Before, it
  read only `email_verified`. Inactive callers were already refused before any policy ran, so only code that
  calls `bast.auth.is_verified` itself sees the change.
- **An organization's API keys come back with it.** A soft delete of an organization revokes nothing: its API keys
  are kept and refused while it is deleted, and a restore turns them back on at once, as they were, with its
  members' sessions and tokens. To restore an organization without its old keys working, delete them first, in
  code that runs as the system: no door can act in a deleted organization. See
  [The built-in models](../how-to/soft-delete-and-stamps.md#the-built-in-models).

See [The built-in models](../how-to/soft-delete-and-stamps.md#the-built-in-models).

### Lower-case emails in users: run a migration

**Likelihood of impact: low.** Only for an app with the `auth` feature that saves `User` rows itself, writes them
with SQL, or imported them. Bast's own doors, `panther` and the test seed have always lower-cased an address. The
`users` table has a new check, `ck_users_email_lower` (`email = lower(email)`), on every database, so the database
refuses an account email that is not lower-case.

- Run `panther migration:create` and `panther migration:run`. The migration first counts the rows whose email is
  not lower-case, soft-deleted ones included, then adds the check.
- **A direct save of a mixed-case address now fails.** `User(email="Ada@Example.com", ...).save()` raises
  `InvalidInput`, whose `.database.constraint` is `ck_users_email_lower` (where the driver names it); a row added to
  the session without `save()`, or an `INSERT` or `UPDATE` in SQL, raises the database's `IntegrityError`. Bast does
  not lower-case on save: lower-case the address before you save it, as the doors do.
- **If any row's email is not lower-case**, `panther migration:run` stops before it changes anything:

    ```text
    Error: users: 2 row(s) have an email that is not lower-case
    An account's email must be lower-case. See 'Lower-case emails in users' in UPGRADE.md.
    ```

    The message never shows an address. List the rows, and the addresses two rows would share once lower-cased.
  These queries print addresses: run them yourself, not in a pipeline whose log others read.

    ```sql
    SELECT id, email FROM users WHERE email <> lower(email);
    SELECT lower(email), COUNT(*) FROM users GROUP BY lower(email) HAVING COUNT(*) > 1;
    ```

- **Resolve each shared address by hand**: two rows cannot hold the same lower-cased email. Keep the address on the
  row that proved it (`email_verified` true, or the account actually in use). A row whose address differs only in
  case got past Bast's doors (an import, your own code, SQL), so do not move its credentials, memberships or data to
  the other account until you know who owns it. Change the other row's address, or soft-delete it, through Bast
  (`save()`, `soft_delete()`), not with SQL: that revokes its sessions and refresh tokens, which SQL leaves live. Then
  lower-case the rest and run the migration again. Nothing rewrites an address for you.
- **SQLite's `lower()` folds ASCII letters only**, so there the check holds for ASCII letters only, and a non-ASCII
  capital passes it. PostgreSQL folds by the database's `LC_CTYPE`: with `C` it folds ASCII letters only too. See [Email addresses](../features/auth.md#email-addresses).

### Invitations record their delivery: run a migration

**Likelihood of impact: high** for every app with the `organizations` feature. The `invitations` table has six
new columns (`delivery_status`, `delivery_failure`, `deliveries`, `last_delivered_at`, `sent_at`, `cancelled_at`),
and `expires_at` becomes nullable.

- Run `panther migration:create` and `panther migration:run` **before** you deploy the new code. Existing rows get
    `delivery_status` `sent` and `deliveries` 0 from the database defaults, so every open invitation stays usable,
    and can be resent.
- **A second invitation to one address is refused**, and so is inviting an existing member (`422` on `email`).
    Resend the open invitation (`resend_invitation`) or cancel it (`cancel_invitation`) instead. A client that
    re-invited to send a new mail should resend.
- **`InviteMember`'s `expires_at` may be `null`**: for an invitation an override's `hold` hook keeps back, and with
    `INVITATION_EXPIRY_STARTS=sent` until the provider accepts the mail. A client that reads it must allow for that.
- **Removing or suspending a member cancels invitations instead of deleting them.** The rows stay, with
    `cancelled_at` set. Code of your own that read the `invitations` table and took every unaccepted row as open
    must also check `cancelled_at`. Removal, suspension and reinstatement now lock the organization row first.
- The `Invitation` columns are `read_only` and `deliveries` is hidden, so the generated doors of a model of yours
    that exposes `Invitation` do not let a client write them.
- `INVITATION_TTL` is deprecated: set `INVITATION_LIFETIME` (seconds, from an hour to 30 days) to change how long
    an invitation lasts.
- A job of your own needs no change. A `Job` may now declare `optional_inputs` and a `settled` classmethod.
- **Invitation mails are capped.** With `rate_limits`, one organization may send one address at most 5 invitation
    mails a day (`INVITATION_MAILS_PER_ADDRESS_PER_DAY`); more is refused with `invitation_mail_limit`. Raise it, or
    set it to 0 to turn it off. Without `rate_limits` it is skipped, with a warning at start-up.
- **Upgrade your workers before, or with, the processes that send invitations.** A mail job carries a `receipt`
    input only when one was given, and every invitation mail has one. A worker still on the old code refuses that
    input and parks the job as failed: the mail is not sent, and the invitation lists as `failed` (`stale`) once
    `INVITATION_RECEIPT_TIMEOUT` passes. Resend it after the upgrade. Mail without a receipt still reads on an old
    worker.

See [Delivery, resend and cancel](../features/organizations.md#delivery-resend-and-cancel).

### Soft delete and `DELETE_MODE`

**Likelihood of impact: none** for an app that does not inherit `SoftDelete`. **Low** for an app that adopts it.
A model without the mixin hard-deletes as before, whatever `DELETE_MODE` says.

- Adding `SoftDelete` to a model changes nothing its doors' delete does until you set `DELETE_MODE=soft`. Under
  `hard`, the default, `delete()` and the doors still remove the row. Under `soft`, a delete marks the row deleted
  instead of removing it, and every read then hides it. `soft_delete()` and `restore()` work under either.
- Adding `SoftDelete` to a model whose table already has rows needs a migration: a `NOT NULL` column with a false
  server default, so existing rows become live rows. Run `panther migration:create` and `panther migration:run`.
- Bast has no `TestFlag` mixin. If your models need an `is_test` flag, declare it on your own abstract base:
  `is_test: bool = False`. Adding it to a table that already has rows needs a database default in the revision,
  `server_default=sa.false()`, because a field of your own gets none.
- A plain `unique=True` value stays taken after a soft delete. To reuse it, declare a partial unique `Index`
  (PostgreSQL, SQLite and SQL Server). On MySQL and MariaDB a unique value held by a deleted row can never be
  reused.

See [Soft delete and stamps](../how-to/soft-delete-and-stamps.md).

### Stamps: `CreatedBy` and `UserStamps`

**Likelihood of impact: none** unless a model inherits one. A stamped model gets nullable `created_by_id` (and
`updated_by_id`) columns, so adding a stamp to a table with rows needs a migration, and the rows already there get
NULL. The doors never take a stamp: a client that sends `created_by_id` or `updated_by_id` gets the unknown-field
answer.

See [Stamps](../how-to/soft-delete-and-stamps.md#stamps).

### Turning Bast's built-in auth actions off (`auth_actions`)

**Likelihood of impact: none.** Nothing changes for an app that does not use it: every built-in auth action is
served, as before. Read on only to serve your own `login`, `register` or another action under a built-in's name.

- Before, an action of yours named like a built-in (`class Login(Action)`) stopped the app when it was imported
  (`Action 'login' is already registered`). Now it is accepted, and the app starts only once Bast's is off.
- To replace Bast's, turn it off in `config/app.py` (or with `Bast(auth_actions=...)`) and define yours:
  `auth_actions = {"login": False, "register": False}`. `True` serves them all, `False` none. The names are
  `register`, `login`, `refresh`, `logout`, `request_password_reset`, `reset_password`, `change_password`,
  `sign_out_everywhere`, `create_api_key`, `list_api_keys`, `revoke_api_key`, `rotate_api_key`, `assign_role`,
  `confirm_email`, `request_email_verification` and `change_email`.
- Users, sessions, API keys and token verification stay. Your action gets the built-in rate limits of the name it
  took; if they count by an input it does not take, declare `rate_limits` on it.

See [Turning built-in actions off](../features/auth.md#turning-built-in-actions-off).

### Turning Bast's built-in organization actions off (`organization_actions`)

**Likelihood of impact: none.** Nothing changes for an app that does not use it: every built-in organization action
is served, as before. Read on only to serve your own invitation or member actions under a built-in's name, as an app
with its own invite flow does.

- To replace Bast's, turn it off in `config/app.py` (or with `Bast(organization_actions=...)`) and define yours:
  `organization_actions = {"invite_member": False, "accept_invitation": False}`. `True` serves them all, `False`
  none. The names are `invite_member`, `accept_invitation`, `lookup_invitation`, `list_members`, `remove_member`, `suspend_member`,
    `reinstate_member`, `list_invitations`, `resend_invitation`, `cancel_invitation` and `edit_invitation`. `resend_invitation`
    and `edit_invitation` follow `invite_member` unless you name them, so turning `invite_member` off turns them off too. `lookup_invitation` follows `accept_invitation` the same way. The switch is separate from `auth_actions`, which does not turn them off. To drop Bast's invitation
  flow, turn both `invite_member` and `accept_invitation` off.
- Turning `invite_member` off alone only logs a start-up warning: Bast's `accept_invitation` stays public, and
  invitations already issued stay redeemable until they expire (`INVITATION_LIFETIME`, seven days by default).
- Bast's `remove_member` and `suspend_member` cancel only invitations in Bast's own `invitations` table; an app with
  its own invitation store cancels its own on the `member.removed` and `member.suspended` events.
- Turning `accept_invitation` off while Bast's `invite_member` stays on is refused at start-up unless your app has
  its own `accept_invitation`: the invitation mail carries a token nothing could accept.
- The `invitations` table, the `Invitation` model and their migration stay either way, so no migration changes.

See [Turning built-in actions off](../features/organizations.md#turning-built-in-actions-off).

### Extending Bast's invitation and sign-in flows (`override=True`)

**Likelihood of impact: low.** Nothing changes for an app that overrides nothing, except one audit-log detail:

- Fields typed `Password`, `NewPassword` or `Token` (`bast.auth.actions`) are now redacted from the audit log by
  their type, whatever the field is called. An action of yours with `pin: Password` used to be audited in plain
  text, because only names such as `password` or `token` were redacted; it now records `"[redacted]"`.
- To extend `InviteMember`, `AcceptInvitation` or `Login` instead of switching it off and writing your own, subclass
  it with `override=True` and override its hooks. A subclass without `override=True` stays a separate action under
  its own name, as before.

See [Extending the invitation flow](../features/organizations.md#extending-the-invitation-flow) and
[Extending sign-in](../features/auth.md#extending-sign-in).

### Accepting an invitation locks the organization first

**Likelihood of impact: low.** Only an app that overrides `AcceptInvitation` with `override=True` has anything to check.
There is no migration.

- `check`, `new_account` and `accepted` now run with the invitation's organization locked, as `InviteMember`'s hooks do.
  Other invites, accepts, suspensions and removals in that organization wait for them, so move a slow call (a
  provider's API, say) out of them.
- An `accepted` hook may now lock that organization safely. It must not lock another one. See
  [What a hook may lock](../features/organizations.md#extending-the-invitation-flow).
- An address registered while its invitation is being accepted answers `proof_required` on `password`; the invitation
  stays open, and that account can accept it.

### An app's own check on cancelling an invitation

**Likelihood of impact: low.** Nothing changes for an app that does not use it. There is no migration.

`CancelInvitation` can now be overridden with `override=True`, as `InviteMember` and `AcceptInvitation` can. Its one hook,
`check(self, ctx, invitation, extra)`, runs after Bast's own checks, with the organization and the invitation locked; a
refusal from it refuses the cancel, and nothing is saved.

- If you turned `cancel_invitation` off to serve one of your own with an extra rule, you can go back to Bast's and move the
  rule into `check`.
- A subclass without `override=True`, one offered as an MCP tool included, does not run the override's `check`: apply the
  rule in it too.

See [Extending the invitation flow](../features/organizations.md#extending-the-invitation-flow).

### Two default error codes changed, and a setting to rename codes

**Likelihood of impact: medium** for a client that branches on `code`. Two of Bast's default codes changed.
Statuses and the audit log did not.

- **An expired access token or personal MCP token is `session_expired`** (401), not `unauthenticated`. The
  message is "Your session has expired; sign in again" ("Your MCP token has expired" for an MCP token). A token
  that is wrong in any other way, and a token of a session that was signed out but has not expired, stay
  `unauthenticated`. A credential step of your own can raise the new `bast.errors.CredentialExpired` for an
  expired session of its own. Refresh tokens are unchanged. A realtime connection still closes `4401`.
- **An organization refusal is `organization_not_found`** (404), not `not_found`: an organization argument, and
  the header with `ORGANIZATION_REFUSAL=not_found`. The message stays "Organization not found". Another
  organization's *record* is still `not_found`.

To keep the old answers, map the new codes back with the new `ERROR_CODES` setting. The messages stay the new ones:

```sh
ERROR_CODES='{"session_expired":"unauthenticated","organization_not_found":"not_found"}'
```

`ERROR_CODES` is a JSON object of Bast's own code to the code clients see. It applies on every door (REST and MCP
bodies, GraphQL `extensions.code`, realtime and `graphql-ws` error frames, and refusals outside the pipeline such
as an unknown route or a body over the cap) and changes nothing else. A key that is not one of Bast's codes stops
the app at start-up. Also new: a policy refuses with its own code by raising a subclass of `PolicyDenied`, sent as
it is on every door. See [Errors](../reference/errors.md#renaming-basts-codes-error_codes) and
[Refusing with your own code](../policies.md#refusing-with-your-own-code).

### Logged tracebacks leave out exception messages (`LOG_EXCEPTION_MESSAGES`)

**Likelihood of impact: low.** It changes what a log line says, not what the app does. With
`bast.logging.JsonFormatter`, a `traceback` now has each exception's class and frames (file, line, function)
but no message and no source lines. A log query or alert that matched an exception's message no longer
matches: match `exc_type` or the class in the traceback instead.

- To keep messages (in local development, say), set `LOG_EXCEPTION_MESSAGES=true`, or give one formatter
  `exception_messages=True` in your `dictConfig`.
- For plain-text logs, put `bast.logging.TextFormatter` on your handlers (`"()": "bast.logging.TextFormatter"`
  with the same `format`): Python's own formatter still writes messages.

See [Exception messages](../deployment/observability.md#exception-messages).

### Memberships have a status: run a migration

**Likelihood of impact: high** for an app with the `organizations` feature. The `memberships` table has a new
column, `status`, `NOT NULL` with a database default of `'active'`. Only an active membership lets a member
act: every read of a membership now selects or filters on it.

- Run `panther migration:create` and `panther migration:run` **before** you deploy the new code. The
  migration adds the column with its default, so every existing membership becomes active, on a table with
  rows too. Until it has run, every request in an organization fails.
- Nothing else changes for an existing member. `POST /api/auth/members/list` now returns each member's
  `status` as well.
- New: `POST /api/auth/members/suspend` and `POST /api/auth/members/reinstate`, and
  `Bast(membership_check=...)` for a check of your own. A suspended member, or one your check refuses, gets a
  non-member's answer on every door. If your app kept a status of its own in a side table and checked it in
  its policies, you can move it to `Membership.status` (or to your check) and drop those checks.

See [Suspending members](../features/organizations.md#suspending-members).

### Public ids: an option, off by default

**Likelihood of impact: none unless you turn it on.** [Public ids](../models.md#public-ids) let clients name
records by a UUID (or a slug) instead of the integer primary key. Without `public_ids` in `config/app.py` and
without `Meta.public_id`, nothing a client sends or receives changes. Two smaller changes apply to every app:

- **A callable `default=` is now called for each row.** `field(default=uuid4)` gives each row its own value.
  Before, the callable itself was the value, which no field type can store, so no working app relied on it.
- **`UUID` is a field type** (`uuid.UUID`): `uuid` on PostgreSQL, a 36-character string elsewhere.

### Public ids for an existing table

**Likelihood of impact: only when you turn public ids on for a model that has rows.** Turning `public_ids`
on (or adding a `Meta.public_id` field) adds a column that must be unique and `NOT NULL`, and existing rows
have no value for it. Generate the migration as for any model change, then edit it before you run it so that
it adds the column as nullable, fills it, and only then makes it required and unique:

```python
import uuid

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mssql, mysql, postgresql

from bast.models.fields import PortableUUID

# The column type exactly as the generated migration wrote it: `uuid` on PostgreSQL, 36 exact characters elsewhere.
UID = (
    sa.String(36)
    .with_variant(postgresql.UUID(as_uuid=True), "postgresql")
    .with_variant(mysql.VARCHAR(36, charset="utf8mb4", collation="utf8mb4_bin"), "mysql", "mariadb")
    .with_variant(mssql.NVARCHAR(36, collation="Latin1_General_100_BIN2"), "mssql")
)


def upgrade() -> None:
    op.add_column("orders", sa.Column("uid", UID, nullable=True))
    # PortableUUID writes a UUID as each database stores it.
    orders = sa.table("orders", sa.column("id", sa.BigInteger), sa.column("uid", PortableUUID()))
    connection = op.get_bind()
    for (pk,) in connection.execute(sa.select(orders.c.id)).all():
        connection.execute(orders.update().where(orders.c.id == pk).values(uid=uuid.uuid4()))
    op.alter_column("orders", "uid", existing_type=UID, nullable=False)
    op.create_unique_constraint("uq_orders_uid", "orders", ["uid"])
```

Copy the type and the constraint's name from your generated migration rather than from here (with
`organizations` the unique constraint is on `uid` alone). Do the same for
`users` and `organizations` when the setting is app-wide. Clients then change too: every id they stored is
now a public id, so ship the server and the clients' change together, or give clients a way to look the new
ids up first.

The built-in actions change with it: `revoke_api_key`, `rotate_api_key`, `revoke_mcp_token`, `assign_role`,
`remove_member`, `suspend_member`, `reinstate_member` and `mark_notification_read` take the public
id (GraphQL `ID`), their answers carry public ids, `notifications`' `next_before` is a sealed cursor,
and a search filter on a belongs-to takes the target's public id, with its facets counted by it. A client that sent or stored an integer for any of them
sends the public id instead.

### Bast no longer installs orjson

**Likelihood of impact: low.** Bast's JSON is pydantic_core's now (orjson had four advisories with no fixed
release), and orjson is no longer one of its dependencies. What clients see does not change. If your own code
imports `orjson` and your project relied on Bast to install it, add it to your own dependencies, or move to
pydantic_core's `from_json` and `to_json` (installed with Pydantic).

### Public ids unique across the whole table

**Likelihood of impact: high** for an app with [public ids](../models.md#public-ids) on a model that belongs to
an organization; **none** without `organizations`, or without public ids. A public id used to be unique per
organization on such a model. It is now unique across the whole table, so a client can quote one without saying
which organization it belongs to. Other unique fields of the model stay unique per organization.

- Run `panther migration:create` and then `panther migration:run`, with the app's writers stopped, as for any
  change of key. The migration first checks every affected table, then adds the unique key
  `uq_<table>_<field>` on the public id and drops `uq_<table>_organization_id_<field>`. On SQL Server, which
  cannot read unique constraints back, Bast writes the same change itself. A row written between the check and
  the new key could repeat an id; then the database refuses the key with its own error, which may quote the id.
- **If two rows already share a public id** (in two organizations), `panther migration:run` stops before it
  changes anything. It names every table that has repeats, one line each, then says where to look:

    ```text
    Error: orders: 2 public id(s) in column uid are held by more than one row
    invoices: 1 public id(s) in column uid are held by more than one row
    A public id must be unique across the whole table. See 'Public ids unique across the whole table' in UPGRADE.md.
    ```

    The message never shows an id. List the repeats, then give one row of each pair a new id (a new `uuid4()`, or
    a new slug) and run the migration again:

```sql
SELECT uid, COUNT(*) FROM orders GROUP BY uid HAVING COUNT(*) > 1;
```

- **A slug public id is now unique across organizations.** A slug made in code from what a client sends (a
  name, a title: `slugify(name)`) can now clash with another organization's record, so the conflict on save
  (or an "add `-2` and try again" loop) tells a member of one organization that another organization has that
  slug. Give a slug public id a random value (`uuid4().hex`) or a random suffix, never one made only from
  what the client sends.
- **A public id must be `read_only`.** An app whose public id is not now stops at start-up and names the field.
  Add `read_only=True` (`field(unique=True, read_only=True)`). The generated `uid` already is. Clients cannot
  send the id, which could never be changed without changing the record's `id`.

See [Public ids](../models.md#public-ids).

### Typed results are GraphQL object types, and every door sends the declared shape

**Likelihood of impact: high for a GraphQL client that reads a built-in action or an action of yours that returns a Pydantic model, a dataclass or a `TypedDict`; low for REST and MCP clients.** A result class in an action's return annotation is now a named object type, not the `JSON` scalar. See [typed results](../how-to/rest-and-graphql.md#typed-results-payloads-value-objects-and-read-models).

- **GraphQL queries need a sub-selection.** `{ jobStatus(jobId: "...") }` is now refused (`bad_request`, "must have a selection of subfields"). Select fields instead: `{ jobStatus(jobId: "...") { state done total } }`. Bast's built-in actions change the same way: `notifications`, `notificationsUnreadCount`, `markNotificationRead`, `markAllNotificationsRead` and `jobStatus`, and [the auth, organization, MCP token and AI ones](#the-built-in-actions-answer-typed-results-graphql-clients-select-their-fields). Your own actions that return a model, dataclass or `TypedDict` change the same way. Field names are camelCase (`nextBefore`, `createdAt`, `latestId`). An action that returns a `dict`, a report or a result GraphQL cannot follow (a custom serializer, a union of classes) stays `JSON` and takes no selection.
- **The body of a typed result carries the declared fields only.** REST, MCP and the WebSocket send what the annotation declares, in the spelling REST always used. A key a `TypedDict` does not declare, and a field a subclass adds, are no longer sent. A Bast model inside a result is always dumped through its output model, so a hidden field never leaves. MCP also declares an `outputSchema` for a tool that returns one object class and sends `structuredContent` with the result.
- **A value that does not match its declared type is refused.** Where a model or dataclass is declared, the action must return an instance of it (a `dict` is refused, and so is a `str` where an `int` is declared, a value that is not one of a `Literal`'s, `None` in a field that is not optional, and a `TypedDict` without a required key). It fails as `internal_error` on every door, before the action commits: its writes roll back and it is audited "failed". The log names the action and the types, never the values. Before, REST sent whatever the value held. Return the model, or change the annotation.
- **A naive `datetime` inside a typed result is sent as UTC, with `Z`, on every door.** It is spelled as in a plain `dict` result: `2026-01-01T00:00:00Z`. Before, a result that returned a Pydantic model or a dataclass sent it as Pydantic writes it, without an offset (`2026-01-01T00:00:00`). An aware datetime in UTC is written with `Z`, as before. GraphQL's `DateTime` fields and `JSON` leaves are spelled the same way.
- **A result class with a serializer that runs only in JSON mode is refused when the app starts.** A typed result is dumped once in Python mode, then written as JSON by Bast's rules, so a `field_serializer`, `model_serializer`, `PlainSerializer` or `WrapSerializer` with `when_used="json"` or `"json-unless-none"`, and a `ser_json_*` setting other than the default (`ser_json_timedelta`, `ser_json_temporal`, `ser_json_bytes`, `ser_json_inf_nan`), would not apply. The `ConfigurationError` names the action and the class. Use `when_used="always"` (the default) or `"unless-none"`, and the default settings.
- **`bast.graphql_name` refuses a name that is not a GraphQL name** (`bad-name`, `1st`) with a `ConfigurationError`, where before the class quietly stayed `JSON`. A return type Pydantic cannot serialize (a `TypedDict` holding a plain class) is a `ConfigurationError` naming the action when the app starts.
- **A field Pydantic leaves out is not a GraphQL field.** `Field(exclude=True)` on a dataclass field or a `TypedDict` key (as a default or in `Annotated`) leaves it out of the type, as REST leaves it out of the body. A class with a field that uses `exclude_if` stays `JSON` as a whole.
- **A name clash is now a startup error.** A result class named like a model, like another result class or like a generated type (`OrderPage`, `OrderInput`) is a `ConfigurationError`. Rename it with `bast.graphql_name`.

Testing helpers follow: `client.call(..., via="graphql")` selects a typed result down through its object fields and maps them back to REST's keys, so `data` is the same on every door for a result that does not refer to itself. A recursive result (a class that holds itself, such as a tree) stops at the first repeat with `{"__typename": ...}`: pass `select=` to compare it to REST.

### A page of a result class is typed and checked

**Likelihood of impact: high if an action returns `Page[Row]` or `OffsetPage[Row]`, where `Row` is a Pydantic model, a dataclass or a `TypedDict`; none otherwise.** Such a page now follows the rules of `list[Row]`. Pages of models do not change. Before, GraphQL showed the page as `JSON` and no door checked its rows. See [a page of rows](../how-to/rest-and-graphql.md#a-page-of-rows).

- **GraphQL queries need a sub-selection, in camelCase.** `{ members }` becomes `{ members { items { memberId } totalCount } }`, typed `MemberRowOffsetPage`. A cursor page is `MemberRowPage`, with `nextCursor` in place of `totalCount`.
- **A row that does not match its class is `internal_error`, and the action rolls back.** This holds on REST, GraphQL, MCP, the WebSocket, page templates and calls from code. Return instances of the row class: a `dict` for a Pydantic row, or a record where a row is declared, is refused.
- **The page's own fields are checked too.** `items` given as a tuple, or a total given as `"9"`, is refused. Give a `list` and an `int`.
- **A naive `datetime` is written as UTC with `Z`, and a `Decimal` never has an exponent.** Clients that parse the old spelling must accept the new one.
- **Undeclared fields are no longer sent, and nothing warns you.** A key a `TypedDict` row does not declare, and a field a subclass of the row class adds, used to reach clients. Declare every field a client reads.
- **Numbers in a `TypedDict` row are written by their declared type.** A `BigInt` is a string of digits, not a number, and `2` in a `float` field is `2.0`. Declare `int` to keep sending a number.
- **An `int` beyond 32 bits fails on GraphQL.** In a row or as `totalCount`, a number over 2,147,483,647 is now `internal_error` there, and what the action wrote is already saved. Declare such a row field `BigInt`. A total that large has no fix on GraphQL: read it over REST. Other doors are not affected.
- **The app may refuse to start.** The row class and its page now take GraphQL type names, so one that is already taken is a `ConfigurationError`: rename with `bast.graphql_name("...", page="...", offset_page="...")`. So is a row class with a serializer or a `ser_json_*` setting that applies only in JSON mode (use `when_used="always"` and the default settings), and one with an annotation Pydantic cannot resolve (import or define the type).
- **Answers cached before the upgrade are not read:** each cached action runs once more after you deploy.

### A hidden key is hidden in more forms of result

**Likelihood of impact: high if an action returns a `TypedDict` with a field marked `exclude=True` or `exclude_if` in one of the forms below; low for an app that caches action results; none otherwise.** Bast sent such a hidden key to clients, on every door. These results are now written by their declared type, which hides it:

| Declared result, where `Row` is a `TypedDict` with a hidden key | Example |
|---|---|
| A generic `TypedDict`, alone, in a `list`, `tuple`, `dict` or `Mapping`, or in a union | `Row[int]`, `list[Row[int]]`, `Row[int] \| None` |
| A `type` alias of one, or an alias made by `typing_extensions` | `type Card = Row[int]` |
| A `NewType` | `NewType("Card", Row)` |
| A field of a `NamedTuple` | `class Pair(NamedTuple): row: Row` |
| A page of a generic one, of `Row \| None` or of lists, and a page inside another type | `Page[Row[int]]`, `Page[Row \| None]`, `list[Page[Row]]` |

- **This holds only when everything else in the result is a plain value** (text, a number, a date, a UUID) or one of these forms. With an `Any`, a `Literal`, an enum, a dataclass, a model or a record in it, the key may still be sent. Check your result classes against [the list](../limitations.md#hidden-fields).
- **If a hidden key was sent, treat its value as seen.** Rotate a token or a password that such a result held.

In the results that change, and only there:

- **Keys the class does not declare are no longer sent.** Declare every key a client reads.
- **A value that does not match its declared type is `internal_error`, and a mutation saves nothing.** Before, a `str` in `Row[int]` was sent and the write was kept. A missing key and a `None` the type does not allow are still sent as they are.
- **A union is stricter,** except one with only `None`. In `Row[int] | Other[str]`, a missing key is `internal_error`. An `int` is not a `float` there either: the value `3` in `Row[float | str]` or `Row[float] | Other[str]` is refused. Return `3.0`.
- **The container must match too.** A tuple returned as `list[Row[int]]` and a list returned as `tuple[Row[int], ...]` are `internal_error`. Declare the type you return.
- **The app does not start if Pydantic cannot build the type.** The error names the action and says "cannot be rendered as JSON". One cause is a generic `TypedDict` with a look-ahead in `Field(pattern=r"^(?=.*\d).+$")`, which Pydantic's default pattern engine does not support.

The GraphQL schema and the MCP tools do not change.

**Every cached action runs once more after you deploy,** on REST, MCP and the WebSocket. An answer cached by an older Bast may hold a hidden key, so none is read.

### GraphQL hides the fields of a child dataclass that the other doors hide

**Likelihood of impact: high if an action returns a class decorated with `@dataclasses.dataclass` that has a class decorated with `@pydantic.dataclasses.dataclass` among its parents, and a field of that parent is declared again in the child or in another of its parents. The same if a field of any dataclass, standard or Pydantic's, is declared again in a class with no decorator (a child or a mix-in) or in one of two parents that share a parent; or if a dataclass has string annotations that use a name from its own body. Low if a standard child only inherits from a Pydantic parent with `use_attribute_docstrings`. None otherwise.** It is the same when the result holds such a class inside another one. Bast read the field's type, mark, alias or description from the wrong class:

```python
@pydantic.dataclasses.dataclass
class Card:
    value: int
    token: str

@dataclasses.dataclass
class PublicCard(Card):
    token: Annotated[str, Field(exclude=True)]
```

GraphQL had `token` in the schema and sent it. REST, MCP and the WebSocket did not send it. GraphQL now follows the same class as they do: the one whose field the dataclass keeps. **A class with no decorator does not count:** it does not hide a field of its parent, show it again or change its type. Decorate it if it must. (With string annotations, it does if a name in them means another type in its module.)

- **A field that the other doors hide leaves the GraphQL type.** A query that selects it is refused (`bad_request`). Remove it from your clients' queries.
- **The type becomes `JSON` when the child marks a field `exclude_if` or gives it an alias,** or hides every field. That is the rule for [any such class](../how-to/rest-and-graphql.md#what-stays-json). A query with a sub-selection on it is then refused: remove the sub-selection.
- **A field the parent hides and the child shows again joins the GraphQL type, and GraphQL sends it.** An example is `token: str` in a child of a class that marks `token: Annotated[str, Field(exclude=True)]`. REST, MCP and the WebSocket already sent it. **So is a field marked only in a class with no decorator, or only in the one of two parents that the dataclass does not keep.** If the parent is a standard dataclass, GraphQL hid it; the other doors sent it. **Look for these classes before you upgrade:** if the field must stay hidden, mark it in the child itself, and give the child a decorator. A child that has no default of its own over a parent's `token: str = Field(exclude=True)` keeps the parent's `Field`, so its field stays hidden. A Pydantic parent's `Field` with a plain default (not a `default_factory`) does not carry over, so the field is shown. If the parent used `exclude_if`, the type was `JSON` and is now an object type: a query must select its fields.
- **On every door, a hidden field is no longer checked against its type, and a field shown again is.** A `None` in a hidden `str` field was `internal_error`. The result is now answered, without the field. A `None` in a `str` field that the child shows again was sent. It is now `internal_error`.
- **A description that Pydantic took from the parent's docstrings** (`use_attribute_docstrings`) is no longer in the GraphQL schema of a standard child. Pydantic does not pass it on.
- **If GraphQL sent a hidden value, treat it as seen.** Rotate a token or a password that such a result held.

### A serializer in a return type applies on every door

**Likelihood of impact: high if an action's return type holds a `PlainSerializer`, a `WrapSerializer` or a class with a serializer in one of the forms below; low for an app that caches action results; none otherwise.** Bast ignored the serializer and sent the real value, on every door and in page templates. These results are now written by their declared type, which runs it:

| Form | Example, where `Masked` is `Annotated[str, PlainSerializer(mask)]` |
|---|---|
| Around a plain value, alone, in a container or with `None` | `Masked`, `list[Masked]`, `dict[str, Masked]`, `Masked \| None` |
| Around a Bast model, or a list or page of one | `Annotated[Note, PlainSerializer(public)]` |
| In a page, or around one | `Page[Annotated[Card, PlainSerializer(public)]]` |
| Behind a `type` alias or a `NewType` | `NewType("PublicCard", Annotated[Card, PlainSerializer(public)])` |
| In a generic dataclass or `TypedDict` that is filled in | `Box[Masked]`, or `Row[int]` where `Row` has a `@field_serializer` |

- **If a masked value was sent, treat it as seen.** Rotate a token or a password that such a result held.
- **On GraphQL the whole result becomes `JSON`** when the serializer is outside a class, also around a Bast model. A query with a sub-selection on it is refused (`bad_request`): remove the sub-selection. A generic class that is filled in keeps the type it had.
- **A value that does not match its declared type is `internal_error`, and a mutation saves nothing.** Before, it was sent. The value that a `PlainSerializer` is given is not checked. Keys that a `TypedDict` does not declare are no longer sent.
- **A child of the declared class is refused,** also with `internal_error`: for example a child of `Box` where `Box[Masked]` is declared, even if it hides nothing. So is an object of any other class, and one where a record or a `Literal` is declared. Declare the class you return. The one exception is a child of a class with `polymorphic_serialization=True`. See [a serializer in the return type](../how-to/rest-and-graphql.md#a-serializer-in-the-return-type).
- **A generator or another iterator in such a result is `internal_error` on every door.** Return a list.
- **A `model_dump()` that you override is no longer called** for these results, so a field it leaves out is sent. Use `Field(exclude=True)` or a `@model_serializer`.
- **An MCP tool whose result is a class inside a serializer declares no `outputSchema`,** and its result has no `structuredContent`: the serializer may write anything.
- **The app may no longer start: every type beside the serializer must be on a short list.** On it are plain values, a `Literal`, an `Enum`, `list`, `dict`, `Mapping`, `tuple`, `set` and `frozenset` with their types given, pages, Bast models, unions whose value says which member it is, and classes whose every sent field is of such a type. Not on it, among others: `Any`, `JsonValue`, a bare `list` or `dict`, `Sequence`, `Iterable`, a `NamedTuple`, `BigInt`, `AwareDatetime`, a `SecretStr`, a URL, `SerializeAsAny`, a class with `extra="allow"`, a class or a mark with a `__get_pydantic_core_schema__` of its own, two serializers for one value, a serializer on one member of a union (`int | Masked`, but not `Masked | None`), a class or a `TypedDict` with a `@model_serializer`, its own or inherited, as one member of a union, and a serializer with `when_used="json"`. This also holds inside a generic class that is filled in: `Box[Masked]` is refused if a field of `Box` is `Any`, and `Box[Card]`, where `Card` is a class with the masked field, is not. In a union, `tuple[Masked, Card | str]` no longer starts if `Card` has a `@model_serializer`. `Card | None` still starts, and so do a `Card` that masks by its field (`token: Masked`) in a union, and `-> Card | str` with no other serializer in the return type. The error names the type, where it is and what to write instead: see [the list](../how-to/rest-and-graphql.md#a-serializer-in-the-return-type).

**Every cached action runs once more after you deploy,** on REST, MCP and the WebSocket. An answer cached by an older Bast may hold a masked value, so none is read.

### GraphQL sends what a serializer writes, not the value it masks

**Likelihood of impact: high if an action returns, alone or inside another result, a class with a serializer, or `SerializeAsAny`, in one of the forms below; high if it returns a class with `polymorphic_serialization=True`; medium if it returns a number in a class with a serializer, with `extra="allow"`, or that is `JSON` on GraphQL. None otherwise.** GraphQL ignored these serializers and sent the real value. REST, MCP and the WebSocket sent what the serializer writes, and now GraphQL does too.

| Form | Example |
|---|---|
| A `@field_serializer` or a `@model_serializer` in a class decorated with `@dataclasses.dataclass`, in a mix-in or in a `TypedDict` | `@field_serializer("token")` in `class Card` |
| The same in a child with no decorator of any dataclass, or in the second of two parents | `class Masked(Mask, Card)` |
| A `PlainSerializer` or a `WrapSerializer` behind a `type` alias | `type Masked = Annotated[str, PlainSerializer(mask)]`, then `token: Masked` |
| The same in the type of a Pydantic model's computed field | `def token(self) -> Annotated[str, PlainSerializer(mask)]` |
| The same around the class in the return type | `-> Annotated[Card, PlainSerializer(public)]`, also in a `list` or with `None` |
| `SerializeAsAny` in the return type, in a computed field or behind a `type` alias | `-> list[SerializeAsAny[Card]]` |
| A serializer around a `BigInt` in the return type | `-> Annotated[BigInt, PlainSerializer(mask)]` |
| A serializer in a child of a class with `polymorphic_serialization=True` | `-> Card`, which returns a `MaskedCard` |

- **If GraphQL sent a masked value, treat it as seen.** Rotate a token or a password that such a result held.
- **With `SerializeAsAny` or `polymorphic_serialization=True`, GraphQL now sends a subclass's own fields too,** as REST does, also when no class has a serializer. Check that clients may see them. The result or the field is `JSON`, so remove its sub-selection.
- **The class becomes `JSON` in the GraphQL schema,** and its named type leaves it. That is the rule for [any class with a serializer](../how-to/rest-and-graphql.md#what-stays-json). A query with a sub-selection on it is refused (`bad_request`): remove the sub-selection. With a serializer in the return type itself, the whole result is `JSON`. With `SerializeAsAny` on a field, only that field is.
- **A datetime or a `Decimal` that such a serializer returns has one spelling.** On REST, MCP and the WebSocket, the serializer of a standard dataclass or a `TypedDict` could send `2026-01-01T00:00:00` and `1E+3`. They are now `2026-01-01T00:00:00Z` and `1000`, as for a Pydantic class.
- **A `BigInt` beside a serializer is a string of digits on every door.** It was a number (`1152921504606846977`) in a Pydantic model or dataclass with a serializer, in a model with `extra="allow"`, and on GraphQL in a class that is `JSON` for another reason, such as `exclude_if`. It is now `"1152921504606846977"`, as in every other result. A `float` field there that holds `1` is now `1.0`. A dataclass or a `TypedDict` that renames its keys with an alias still sends a number: see [the known gaps](../how-to/rest-and-graphql.md#known-gaps).
- **What a `@model_serializer(mode="wrap")` puts under a declared field follows that field's type,** unless a `field_serializer` writes the field. Bast cannot tell such a value from its own. Your number `5` under a `BigInt` field is now `"5"`, `7` under a `float` is `7.0`, and a number past 64 bits under a `BigInt` is an `internal_error`. Text such as `"***"`, `None` and undeclared keys are sent as returned, and so is all that any other serializer of the class returns.
- **A field that only a child has, in a class with `polymorphic_serialization=True`,** follows no declared type. REST sent a `BigInt` there as digits; every door now sends a number.

A serializer that a class or a mark sets in its own `__get_pydantic_core_schema__` is still ignored on GraphQL: see [the limitations](../limitations.md#hidden-fields).

### Cached results that cannot be stored exactly run every time on GraphQL and from code

**Likelihood of impact: high if an action with `cached` returns a Pydantic model, a dataclass or a `TypedDict` that does not read back from its JSON as it was; low for a cached `dict` or `Any` result that holds a `Decimal`; none otherwise.** Such an action could give one answer on the first call and another on every call after it, until the `ttl` ended. Now every call gets the first call's answer. REST and MCP do not change.

- **Some cached actions now run on every call** from GraphQL and from code. The usual causes are a hidden field, an alias, a validator that changes the value, and a row that is a subclass. The full list is in [results that cannot be stored exactly](../features/cache.md#results-that-cannot-be-stored-exactly).
- **A row with a hidden field is never cached there**, even when the field has a default. The docs used to advise a default to make such a row cacheable: that advice was wrong.
- **To find these actions,** look for `its result cannot be cached for GraphQL or calls from code` in the `bast.cache` log. It is logged once per action and process and names the field. To cache one again, return a class that holds only what clients may see.
- **A `Decimal` in a cached `dict` or `Any` result has one spelling on GraphQL.** A second call used to answer `"0E-8"` where the first answered `"0.00000000"`; both now answer `"0.00000000"`. Code that reads such a hit gets that spelling too.
- **Entries cached before the upgrade are not read** on GraphQL and from code: each such action runs once more after you deploy.

### The client address: an audit column and a new `ActionCall` field

**Likelihood of impact: high for an app with `audit` on, low otherwise.** Actions and middleware can now read
the client's address after `TRUSTED_PROXIES` (`ctx.client_address`, `ActionCall.client_address`); a policy does
not see it, so allow or deny by address in action middleware. `TRUSTED_PROXY_HEADER` chooses between `X-Forwarded-For` (the default, as before) and `Forwarded`. See
[Reverse proxy and HTTPS](../deployment/reverse-proxy.md). Two things change for existing apps:

- **A new nullable column, `bast_audit_entries.client_address`**, with `audit` on. It holds the client's
  address for each entry; it is empty for existing rows, for jobs and for any call with no network caller. With
  `audit` on, **until the `client_address` column is migrated, every audited request returns a 500** (requests
  refused for invalid input still get 422), because the new code writes the column on every audit entry, and a
  refused call is audited too. That includes sign-in and token refresh, so nobody can sign in, and every job
  attempt. An audited call's own data change is committed before the audit write fails, so the 500 does not mean
  the change was rolled back. Generate and apply a migration as for any model change, with the new Bast installed
  and your `features` as they will run:

    ```sh
    panther migration:create -m "audit client address"
    panther migration:run
    ```

    Read the generated file before you commit it (it should add only this column), and apply it on each
    deploy before the new version starts serving, as the [deploying guide](../deploying.md#migrations)
    describes. The address is personal data: decide how long to keep it.
- **`ActionCall` has a new required field, `client_address`.** Bast builds every `ActionCall` it hands to your
  action middleware, so **if you only read one there is nothing to do.** Code that constructs one by hand (a test
  of a middleware, say) must pass `client_address=`. `ActionCall.client` is unchanged: it is still the peer, the
  proxy when there is one. `AuditRecord` gains `client_address`, defaulted to `None`, so a custom audit sink keeps
  working and can store it.

### `on_delete` on a belongs-to: nothing to do unless you opt in, or run SQL Server with your own `ON DELETE` keys

**Likelihood of impact: none unless you add it, or your app runs on SQL Server and has foreign keys of its own with an `ON DELETE` clause.** A belongs-to can now say what deleting its target does to the
rows that point at it: `field(on_delete="set_null")`, `"cascade"` or `"restrict"`. See
[When the target is deleted](../models.md#when-the-target-is-deleted-on_delete). Without the option nothing changes: the foreign key has no
`ON DELETE` clause, and deleting a record that is still referenced is refused, as before (on SQLite too, [from this release](#on-sqlite-deleting-a-record-other-rows-still-point-at-is-refused)).

Adding `on_delete` to a relation that already has a table is a schema change. Run `panther migration:create`: the
migration drops the foreign key and creates it again with the clause (on SQLite, through a table rebuild). Then
run `panther migration:run`. Two changes write no migration, because the database's key stays the same: a change
between the default and `"restrict"` on MySQL and MariaDB, and any change on SQL Server, where the key stays
`NO ACTION` and Bast runs the action.

On SQL Server, no foreign key in a Bast app keeps an `ON DELETE` clause any more, your app's own included: a key
that your migrations create with `ondelete="CASCADE"` or `"SET NULL"` (through `op.create_foreign_key` or a table)
is now created as `NO ACTION`. A database migrated before this release keeps its clause. A new one, such as a fresh
install or a CI database, does not, so a delete that cascades in production is refused there. Nothing is deleted
or changed that would not have been, so it fails closed. If you rely on such a key, declare the relation with
`on_delete` instead, so that Bast runs the action on SQL Server.

### User errors: Bast's `UserError` type, and a local `problems.py` can go

**Likelihood of impact: low.** This is new and changes nothing you have. Bast now has `bast.ErrorCodes`,
`bast.Problem`, `bast.UserError` and `bast.user_errors`, for problems an action returns in its result. See
[Two kinds of error](../reference/errors.md#two-kinds-of-error-raise-or-return).

- **A GraphQL type of your own named `UserError` clashes with Bast's** once both are in the schema: the app
  stops at start-up with `GraphQL type name clash: UserError`. Bast's type is only in the schema when a
  result uses it. Use Bast's, or rename yours with `bast.graphql_name`.
- **Your own problem and payload helpers can be replaced.** An app that wrote its own codes enum, `Problem`
  and `UserError` (a `problems.py` or `payloads.py`) can subclass `bast.ErrorCodes`, return
  `user_errors([...])`, and delete the rest. `bast.ErrorCodes` holds only the codes Bast itself uses:
  `INVALID_INPUT`, `INVALID_EMAIL`, `INVALID_PHONE_NUMBER` and `RATE_LIMITED`. Declare every other code your
  app returns in your subclass, with the same text (`EMAIL_TAKEN = "EMAIL_TAKEN"`). Search your code for
  each removed code's text as well as for `ErrorCodes.<NAME>`: a code passed as a plain string, and declared by
  no class, fails as `internal_error` only when that problem is returned. The GraphQL
  type keeps the same four fields (`code: String!`, `field`, `message: String!`, `retryAfterSeconds: Int`), so
  clients do not change.
- **A returned problem does not roll back.** As with any result you return, the action's transaction
  commits, and the call is audited as succeeded. If your old code raised to undo a write, or to leave a
  failed sign-in or a refused permission in the audit log, check before writing, or keep raising.

### Money and input checks (`bast.money`, `bast.validation`)

**Likelihood of impact: none.** It adds modules and changes nothing that exists. There is no migration. Read on
only to use them.

- `bast.money` holds amounts as whole minor units (`to_minor`, `from_minor`), reads an amount a client sent as
  a string (`clean_amount`), and has the ISO 4217 table (`ISO_4217`, `currency`) and `Currencies`, the
  currencies an app supports.
- `bast.validation` has `clean_text` and `clean_phone_number`, which return `(value, problems)` for an action to
  answer as `user_errors`. Both take the field the problem is about, as the API spells it:
  `clean_phone_number(phone, field="phoneNumber")`. There is no default.

See [Store and check money](../how-to/money.md).

### Decimal and 64-bit integers keep their types on every door (`bast.types`)

**Likelihood of impact: high for a GraphQL client that sends or selects a `Decimal`; low for REST and MCP
clients.** GraphQL has a `Decimal` scalar and a new `BigInt` scalar, and `Int` keeps its 32-bit limit with
new refusals. No column changes, so there is no migration. See
[Numbers on each door](../architecture/doors.md#numbers-on-each-door).

- **A `Decimal` is the GraphQL `Decimal` scalar, not `String`.** Model fields, action arguments, input object
  fields, list filters and action results (a bare `-> Decimal` or `-> list[Decimal]` too) all change, and the schema gains `scalar Decimal` (and
  `scalar BigInt` once a field or argument is a `BigInt`): regenerate a client's types from it. A document that declares a variable for a `Decimal`
  as `String` (`mutation($total: String!)`) is now refused (`bad_request`, "Variable '$total' of type
  'String!' used in position expecting type 'Decimal!'."): declare it `Decimal!`. The scalar takes a decimal
  string (`"12.50"`) or an integer (`12`). A float, as a literal (`total: 12.5`) or as a variable's JSON number,
  is refused with "Argument 'total': a Decimal is a decimal string or an integer" (or "Variable '$total': ...").
  The action receives an exact `Decimal`. To keep a field `String` for a client that has no custom scalars,
  declare it `Annotated[Decimal, AsString]`.
- **A `Decimal` is never written with an exponent, on any door.** `Decimal("1E+3")` is sent as `"1000"` and
  `Decimal("0E-10")` as `"0.0000000000"`, on REST, GraphQL, MCP (its text and `structuredContent`), the
  WebSocket and in a report's `decimal` column. Before, every door sent `"1E+3"`. Only a value that has an
  exponent changes: one a model's `Decimal` field stores never had one. Cache keys, cached values and audit
  entries keep their old spelling, so nothing cached is lost.
- **An action declared `-> Any` or `-> dict` may keep the old spelling inside a model.** A Pydantic model or a
  dataclass holding a `Decimal` that it returns inside its result is written as Pydantic writes it, so
  `Decimal("1E+3")` there is still `"1E+3"` (a bare `Decimal` beside it is `"1000"`). Declare the return type
  (`-> Invoice`, `-> dict[str, Invoice]`) to get `"1000"`.
- **MCP's input schema for a `Decimal` is `{"type": "string", "format": "decimal"}`.** It was Pydantic's
  `anyOf [number, string]`, which told a client a float would do. Output schemas add `"format": "decimal"`. A
  `BigInt` is `{"type": "string", "format": "int64", "pattern": "^-?[0-9]+$"}`.
- **REST, MCP and the realtime WebSocket read a decimal sent as a JSON number exactly.** For an action whose input holds a `Decimal`
  anywhere (a parameter, a nested model, a list), a number such as `12345678901234567.89` is read from its
  text, never through a float, and arrives as `Decimal("12345678901234567.89")`. Before, it arrived rounded to
  the nearest float. This covers JSON bodies, a multipart body's `_json` part and form fields, MCP tool
  arguments, and the `input` of a WebSocket `call`. A `float` field, and an `Any` or `dict` value, in the same input still receives a float, and an
  action that takes no `Decimal` reads its body as before.
- **Such a body has a limit, and past it is refused.** For an action that takes a `Decimal`, a body (on
  multipart, each form field or `_json` part, and a refusal names that field in `details`) may hold at most
  131,072 containers (`{` and `[`) plus JSON numbers with a fraction or an exponent, counted outside
  its strings (a decimal sent as a string, `"12.50"`, does not count; every number counts when the body holds an
  integer too long for 64 bits, 20 digits or a minus and 19, which also sends the body to the exact read).
  A body with neither is read as before and not counted. That is roughly 65,000 ledger lines of `{"amount": 12.50}`.
  The whole body or frame is counted, a door's own wrapping included, so the limit falls a little differently on
  each: for `{"values": [1.5, ...]}`, REST reads 131,070 numbers, the WebSocket 131,069 and MCP 131,068. Past it, REST
  answers 422 `validation_error`, MCP error `-32602`, and the WebSocket an `error` answering that call
  (`validation_error`; the connection stays open), all with "The request body holds too many values to read
  its decimals exactly", and nothing from the body is repeated. Before, such a body was read through a float. It
  is not a setting: send fewer lines per call, or send the decimals as strings. Numbers read for a union holding a
  `Decimal` (`Decimal | int`, `float | Decimal`) or for a `Decimal` with a validator before it are limited to
  8,192, refused past that with the same answer.
- **A rate limit keyed on a `Decimal` input counts by value.** `RateLimit(by="input:amount")` on a field that
  takes a `Decimal` now counts `12.5`, `12.50` and `1.25E+1` as one, sent as numbers or as strings, and `0`, `-0`
  and `0E+5` as one. Before, each spelling had its own counter, so a client could dodge the limit by rewriting
  the number. Such a limit's counters start afresh once after the upgrade; nothing else changes.
- **A `Decimal` is at most 1,000 characters written out, on every door.** Its length is that of the text a door
  sends (`1E+3` is `"1000"`, four), sign and point included, and it is computed from the value's digits and
  exponent without writing it. Before, a 10-byte `"1E+5000000"` echoed by an action was answered with 5,000,001
  characters, and `1E+999999999` with a gigabyte or a `MemoryError`. An input past the limit is refused: as a
  string or a JSON number, in a nested model or a list, an `AsString` value, a multipart field, a query
  parameter, or a WebSocket `call`'s `input`, with 422 `validation_error` (MCP: a tool error), and on GraphQL's
  `Decimal` scalar with `bad_request`, "Argument 'total': a Decimal is at most 1000 characters written out,
  without an exponent". The refusal repeats no value. Exactly 1,000 characters is accepted. A result past the
  limit, a value the action computes, fails with `internal_error`, as any result that does not match its type,
  and nothing of it is logged. A model's `Decimal` field (18 digits) never comes near it. It is not a setting,
  and, like the 131,072 limit above, it keeps one request from costing much more than another. `NaN`, `sNaN` and
  `Infinity` are refused at every door, as before.
- **A GraphQL `Decimal` result that is a float fails.** An action declared `-> Decimal` that returns a `float`
  now fails its field with `internal_error`, as REST refuses it. Before, the field was `String` and wrote the
  float. Return a `Decimal`.
- **Cached results keep the spelling they were written with until they expire.** An action cached in its JSON
  form (`cached = Cached(...)`, a result REST sends as JSON) that stored `"1E+3"` before the deploy answers it from
  the cache until the entry's TTL ends; entries written after it answer `"1000"`. Flush the cache to switch at once.
- **`Int` refusals have new messages.** Any value an `Int` refuses (out of range, a fractional float such as
  `1.5` or the literal `1.0`, a string such as `"1"`, a boolean; a variable of `1.0` is read as 1, as before)
  is still `bad_request`, now with "Argument 'count': an Int is a whole number from -2147483648 to 2147483647"
  (or "Variable '$count': ..."). Before, it was graphql-core's own
  message ("Int cannot represent non 32-bit signed integer value: ...", "Int cannot represent non-integer
  value: ..."), which quoted the value. A result past the range still fails its field with `internal_error`,
  now with "The value of Query.total does not fit Int" instead of "Internal server error", and a warning in the
  server log naming the field: one per field for a response or a subscription event, with how many values
  failed. Update a client that matched the old text.
- **A start-up warning names each model `int` field GraphQL shows as `Int`.** With the GraphQL door on, each
  model field declared plain `int` logs one warning on the `bast.graphql` logger, once per process, such as
  `Order.total is a 64-bit int shown as GraphQL Int (32 bits): declare it bast.types.BigInt, or Int32 to
  accept the limit`. The app still starts. Declare the field `BigInt` if it can pass 2,147,483,647: it is then
  the GraphQL `BigInt` scalar, and a string of digits on REST and MCP too, so their clients change as well. Or
  declare it `Annotated[int, Int32]`, which silences the warning and refuses a value outside 32 bits (next
  bullet). `id`, `organization_id`, a relation's `<name>_id`, hidden fields, and `BigInt` and `Int32` fields
  are not named.
- **An `Int32` field or parameter refuses an out-of-range value sent to an action.** A model field or an action
  parameter declared `Annotated[int, Int32]` takes -2,147,483,648 to 2,147,483,647 only: past either end, REST,
  MCP, the WebSocket, a call from code and a queued job refuse it with `validation_error` ("An Int32 is a whole
  number from -2147483648 to 2147483647", repeating no value). GraphQL refuses it at its `Int` type with
  `bad_request`, as before and as any GraphQL type error. Before, the other doors stored any 64-bit value. The
  check covers a value sent through a door or a job, or passed to an action: a row the app builds and saves
  itself in code (`Model(...).save()`), or writes with SQL, is not checked, and a value past the range there
  still fails that field on GraphQL. A row stored past the range before the deploy still reads on REST, and
  still fails that field on GraphQL: find such rows with a query, and declare the field `BigInt` if they are
  real. Its MCP input schema gains `minimum` and `maximum`. A
  plain `int` is unchanged.

**One type, three doors.** Every door's schema documents a `Decimal` as a decimal string: GraphQL's `Decimal`
scalar and MCP's `{"type": "string", "format": "decimal"}` (REST publishes no schema). Send `"12.50"`. They
differ only for a JSON number with a fraction: GraphQL refuses it; REST, MCP and the realtime WebSocket's `call`
accept it and read it exactly from its text.

See [Numbers](../models.md#numbers-bigint-int32-and-asstring) for `BigInt`, `Int32` and `AsString`.

### Your own fields on User, Organization and Membership (`model_extensions`)

**Likelihood of impact: none.** Nothing changes for an app that does not pass `Bast(model_extensions=...)`.
Read on only to add columns to Bast's `users`, `organizations` or `memberships` tables.

- An app that attaches extensions migrates once: run `panther migration:create` and `panther migration:run`
  before you deploy the code that reads the new fields.
- A `NOT NULL` field whose default is a constant `bool`, `int`, `str` with `max_length`, `Literal` or `str`/`int` enum
  member gets that value as its database default, so the migration fills the rows already there. Any other default (a `str`
  with no `max_length`, a factory, a `Decimal`, a `float`, a date, JSON) is not written to the database: on a
  table with rows, edit the migration to add the column nullable, fill it, then make it `NOT NULL`.

See [Adding fields to Bast's own models](../models.md#adding-fields-to-basts-own-models).

### A tenant row's link to another organization's membership or invitation is refused

**Likelihood of impact: low**, for an app with a tenant model that has a belongs-to `Membership`, `Invitation` or
a global model of its own with an `organization_id` (or a belongs-to `Organization`). Saving such a row now checks
that the row it points at is of the caller's organization, as a link to a tenant model always was: a link to
another organization's row is `InvalidInput` naming the field, and nothing is written. Rows already stored are not
checked until the link changes. A link to a row whose `organization_id` is NULL is refused as well. To find stored
links that point across organizations, compare each link's target `organization_id` with the row's own. For a
table `membership_locations` with a `membership_id` (an illustration: use your own table and column):

```sql
SELECT l.id FROM membership_locations l JOIN memberships m ON m.id = l.membership_id
WHERE m.organization_id <> l.organization_id;
```

A link to `Membership` declared without `on_delete` makes `remove_member` fail on the databases that enforce foreign
keys, because Bast deletes the membership. Declare it `| None` with `on_delete="set_null"`; Bast now empties it on
every database. Invitations are cancelled, not deleted, so a link to one stays; declare it the same way for when an
invitation row is deleted.

See [Linking to an organization's records](../models.md#linking-to-an-organizations-records).

### Your own fields on Invitation (`model_extensions`)

**Likelihood of impact: none.** Nothing changes for an app that does not attach an extension to `Invitation`. One
that does migrates once (`panther migration:create`, then `panther migration:run`), as for the other models. The
docs section is now [Adding fields to Bast's own models](../models.md#adding-fields-to-basts-own-models).

### Defaults of User, Organization, Membership and Invitation factories are checked at first use

**Likelihood of impact: low**, for a test that expects the error when a factory of `User`, `Organization`,
`Membership` or `Invitation` is declared. A default of such a factory that names no field of the model is now a `TypeError` at the
factory's first `build` or `create`, not when the class is declared, because it may name a field an extension
adds, which exists only once the app is built. The error is the same; only when it is raised moved. A factory of
any other model is still checked when it is declared. See [Factories](../testing/factories.md).

### A warning for a NOT NULL column added with nothing to fill existing rows

**Likelihood of impact: none.** `panther migration:create` now warns, for every project, when a revision adds a NOT
NULL column with no database default to a table that already exists, because nothing would fill the rows already
there. Nothing needs changing in `migrations/env.py`.

### SQL Server: a dropped column with a database default

**Likelihood of impact: low**, and only on SQL Server. A migration written from now on that drops a column with
a database default says `op.drop_column(..., mssql_drop_default=True)`, so SQL Server drops the default's
constraint first instead of refusing the drop (error 5074). The other databases ignore the flag. Revisions
already written are not changed.

- If you edited an earlier revision by hand to drop the constraint, leave it as it is.
- The flag comes from the `drop_tables_whole` hook in `migrations/env.py`. A project made before that hook
  existed adds it as in [Migrations](../features/database.md#migrations) ("MySQL rollbacks of an old project").

### A GraphQL document may have at most 5,000 lines (`GRAPHQL_MAX_DOCUMENT_LINES`)

**Likelihood of impact: low.** A GraphQL document of more than 5,000 lines is now refused with `bad_request`, "A GraphQL
document may have at most 5000 lines", before it is parsed: on `POST /graphql` and for a WebSocket `subscribe`. Blank
lines and the lines inside a block string (`"""`) count. A document of line breaks alone took over twice as long to
parse as text of the same size, on the event loop.

Ordinary queries are far below it: the full introspection query is about 110 lines.

- **If a client of yours pastes a long text into the document,** send it as a variable instead:
    `mutation ($body: String!) { createNote(body: $body) { id } }`. Variables are not counted.
- **If a client really sends a document that long,** raise `GRAPHQL_MAX_DOCUMENT_LINES`. There is no separate off
    switch: a value above the cap on bytes (`GRAPHQL_MAX_DOCUMENT_BYTES`, 65536) never refuses anything.
- See the [GraphQL door's limits](../architecture/doors.md#limits).

### PostgreSQL 12 to 14: rolling back a dropped unique constraint

**Likelihood of impact: low**, and only on PostgreSQL 12, 13 or 14. `panther migration:rollback` failed there with
`syntax error at or near "NULLS"` when it put back a dropped unique constraint, or a dropped table that has one. A
migration written from now on works on every supported PostgreSQL. **Revisions already written are not changed.**

- In each revision that has it, delete the argument `postgresql_nulls_not_distinct=False`. It says what PostgreSQL
  does anyway, so the constraint is the same on every version. To list them:

    ```bash
    grep -rl "postgresql_nulls_not_distinct=False" migrations/versions
    ```

- **Keep `postgresql_nulls_not_distinct=True`.** It is a rule of your own that treats two NULLs as equal, and it
  needs PostgreSQL 15 or later. On an older one PostgreSQL still refuses it, because without it the constraint would
  accept rows you meant to refuse.
- The fix comes from the `drop_tables_whole` hook in `migrations/env.py`. A project made before that hook existed
  adds it as in [Migrations](../features/database.md#migrations) ("MySQL rollbacks of an old project"), or deletes the argument from
  each new revision by hand.

## 2.0.0a1

These changes are between the development snapshots of `main` and 2.0.0a1. A project started on 2.0.0a1
has nothing to do here; a project built on an earlier snapshot of `main` works through them.

### JSON nested more than 64 levels deep is refused on every door (`REQUEST_MAX_JSON_DEPTH`)

**Likelihood of impact: low.**

JSON nested more than `REQUEST_MAX_JSON_DEPTH` arrays and objects deep (64, counted from the body's or
message's root) is now refused before it is decoded: a REST JSON body or multipart field is `422
validation_error`, a GraphQL HTTP body `400 bad_request`, a `/realtime` message is answered `error`
`bad_request` (closed `4400` before `auth`), a `/graphql` WebSocket message closes `4400`, and an `/mcp` body
gets JSON-RPC `-32700`. The message is "The JSON is nested more deeply than allowed (64 levels)". Before, a
GraphQL body nested some thousand levels deep was a `500`, and a REST input nested past 254 levels failed
later, also as a `500`. **If a client of yours sends deeper JSON** (a tree stored in a JSON field, say), raise
the setting, up to 200. A GraphQL variable's value sits two levels below the body's root, so it has 62 of the
64; a `/graphql` WebSocket variable sits three levels down.

**A JSON body to `POST /graphql` must be UTF-8**, without a byte order mark: a body in UTF-16 or UTF-32, or
starting with a UTF-8 BOM, is now `400` "Unable to parse request body as JSON", as it already was over REST.

### GraphQL documents have a shape bound, on HTTP and the WebSocket

**Likelihood of impact: low.**

A GraphQL document is now refused with `bad_request`, before it is validated, when it has more than
`GRAPHQL_MAX_TOKENS` tokens (1000), more than `GRAPHQL_MAX_SELECTIONS` selections once its fragments are
expanded (600; each fragment counts where it is defined and again wherever it is spread, and each operation
and fragment definition counts four more), or more than
`GRAPHQL_MAX_OVERLAPS` pairs of overlapping selections (1000: fields with one response name, fragment spreads,
or a field and a spread, at one place). An HTTP request's document larger than `GRAPHQL_MAX_DOCUMENT_BYTES`
(64 KiB, the `query` string; variables are not counted) is refused the same way before it is parsed.
GraphiQL's introspection query and ordinary queries are far below them. **If a client of yours sends very large
generated documents** (one document batching hundreds of aliased fields, say), raise the setting its error
describes. Each limit is explained with the [GraphQL door's limits](../architecture/doors.md#limits).

**With `DEBUG` off, a GraphQL error for an unknown name no longer ends in "Did you mean ...?".** A test that
matches the whole message needs the suggestion dropped, or `DEBUG` on.

### A document of several operations must name the one to run

**Likelihood of impact: low.**

A GraphQL document defining more than one operation, sent without `operationName`, is now answered 400
`bad_request` on `POST /graphql` (`error`, `bad_request`, for a WebSocket `subscribe`) instead of running its
first operation. **If a client of yours keeps several operations in one document,** send `operationName` with
each request. A document of one operation is unchanged.

### Database and SMTP errors are no longer chained to the error raised in their place

**Likelihood of impact: low.**

- **`InvalidInput` and `Busy` for a database refusal have no `__cause__` or `__context__`.** This covers
  a constraint violation from `save()`, `delete()`, a query or an action, and a lock wait that timed
  out. SQLAlchemy's error held every bound value of the statement. **If your code read
  `error.__cause__`** to tell a constraint violation apart, read `error.database` instead. It is a
  `DatabaseRefusal` (`error`, `code`, `constraint`), for example
  `error.database is not None and error.database.error == "IntegrityError"`.
- **A failed SMTP send raises its `MailError` with no `__cause__` or `__context__`**, because smtplib's
  error held the recipients. Its message still names smtplib's class and the reply code.
- **A session provider of your own:** the pipeline now raises what `translate_error` returns with no
  chain. To keep a summary for operators, set it on the result's `database`.
- Error reporters that capture frame locals (Sentry by default) can still send those values. See
  [Error reporters and frame locals](../deployment/observability.md#error-reporters-and-frame-locals).

### Mail: background delivery without `jobs`, a max age for queued mail, canonical content types

**Likelihood of impact: low.**

- **Without `jobs`, mail sent from an action is delivered in a background task** once the action
  commits, so the response no longer waits on the provider (a password reset for a known address no
  longer answers slower). The memory and console transports still deliver before the action returns,
  so tests on `MAIL_MAILER=memory` and `MailFake` are unchanged. **If a test sends through a transport
  of your own**, `await bast.mail.flush()` before you look at what it received. On shutdown the app
  waits up to 10 seconds for deliveries still running; those it does not wait for are lost.
- **A queued mail older than `MAIL_JOB_MAX_AGE` (a day by default) is not sent.** A worker parks it
  as `failed`, error `MailExpired`. `panther jobs:retry` alone expires it again (the time it was queued
  is signed and kept): send the mail again, or raise the setting above its age and retry it.
- **Resend gets an `Idempotency-Key`** (`bast-mail-<job id>`) for queued mail, the same on every retry.
- **An attachment's content type is kept in one form.** `" text/plain;charset=utf-8;"` is accepted
  (it was refused) and becomes `text/plain; charset=utf-8`. Code that reads `message.attachments[i].content_type`
  back sees that form. SMTP and SES now keep its parameters (a charset) on the attachment's part.
  A content type that names the same parameter twice (`charset=a; Charset=b`), or is longer than 1024
  characters, or holds an encoded word (`=?`) in a parameter value, is now refused as `InvalidInput`. A
  `name` or `filename*` parameter is dropped: the attachment's filename is the only name it carries.

### Read-only actions: every write through the session is refused

**Likelihood of impact: low.** A read-only action (`mutates = False`) could write by hiding the write
where Bast did not look: inside a `WITH` (`WITH x AS (INSERT ... RETURNING id) SELECT ...`), or through
the session's connection (`(await ctx.session.connection()).execute(...)`). Every statement sent on the
context's connection is now checked, and textual SQL counts as a read only when it is recognisably one
(see [Writes are noticed](../architecture/transactions-and-events.md#writes-are-noticed-not-declared)).
On PostgreSQL a read-only action's transaction is also `READ ONLY`. What changes:

- **Refused in a read-only action, with the same `ConfigurationError` as any write:** a row lock
  (`SELECT ... FOR UPDATE`, `FOR SHARE`); `SELECT ... INTO`; more than one statement in one call; a
  statement that does not start with a read keyword (`SET`, `CALL`, `DO`, `EXEC`); on SQLite a `PRAGMA`
  that sets a value or does work (`PRAGMA optimize`); transaction control other than a savepoint
  (`COMMIT`, a bare `ROLLBACK`, `BEGIN` except SQLite's, `START TRANSACTION`); on PostgreSQL a function
  that writes (`SELECT nextval('s')`) or changes the session past the transaction (`set_config(...,
  false)`, `pg_advisory_lock`, `dblink`). If one of your read-only actions does any of these, declare it mutating
  (drop `mutates = False`).
- **A raw write in a plain context is now audited.** A write sent through the session's connection, or
  hidden in a `WITH`, in `bast.context()` now records the context's audit entry, as a model save does.
  So does a row lock (`SELECT ... FOR UPDATE`), and a raw write that fails (recorded as `failed`). A
  read-only action that catches its own refused write and answers normally is audited too.
- **`SessionProvider.request()` takes `read_only`.** A custom session provider (`bast.hooks`) must
  accept `request(*, read_only: bool = False)`. The REST and MCP doors pass it. Bast's own provider is
  unaffected.

### Chunked commits in jobs add an audit column and a session provider method

**Likelihood of impact: high for an app with `audit` on, low otherwise.** Jobs can now commit their work
a chunk at a time with `ctx.chunks`, and a retry resumes after the last chunk that committed. See
[Chunked commits](../features/jobs.md#chunked-commits). Two things change for existing apps:

- **A new nullable column, `bast_audit_entries.chunks`**, with `audit` on. It holds the number of
  chunks a job attempt committed; it is empty for existing rows, for jobs that never use `ctx.chunks`
  and for every other action. With `audit` on, **until the `chunks` column is migrated, every audited
  request returns a 500** (requests refused for invalid input still get 422), because the new code
  writes the column, as `NULL`, on every audit entry, and a refused call is audited too. That includes
  sign-in and token refresh, so nobody can sign in, and every job attempt. An audited call's own data
  change is committed before the audit write fails, so the 500 does not mean the change was rolled
  back. Generate and apply a migration as for any model change, with the new Bast installed and your
  `features` as they will run:

    ```sh
    panther migration:create -m "audit chunks"
    panther migration:run
    ```

    Read the generated file before you commit it (it should add only this column), and apply it on each
    deploy before the new version starts serving, as the [deploying guide](../deploying.md#migrations)
    describes.

- **`SessionProvider` has a new method, `commit(ctx)`**, which commits a context's transaction mid-way.
  Bast's own `database` feature provides it. A session provider of your own (`bast.hooks` is internal,
  see [extension points](../architecture/extension-points.md#internal-may-change)) must add it, or a
  job's chunked loop fails when it commits its first chunk. **If you do not install your own session
  provider, there is nothing to do.**

### Secret job inputs are sealed in the queue

**Likelihood of impact: medium if a job takes a hidden field or a `SecretStr`, none otherwise.** A job's
secret inputs (a hidden field of its models, or a `SecretStr`, `SecretBytes` or `Secret[...]`, wherever
it is passed) used to sit in clear in the queue, in Redis. They are now encrypted into a signed
`sealed` field of the job, and `inputs` holds `"[redacted]"` in their place. A job with no secret is
stored exactly as before. See [secret inputs](../features/jobs.md#secret-inputs).

- **A `SecretStr` job input now reaches `handle` as its real value.** Before, it arrived as
  `"**********"`. That was a bug: if a job worked around it, remove the workaround.
- **Queuing such a job needs `APP_KEY`.** Without a usable one it raises `ConfigurationError` and
  nothing is queued. Without one, a schedule entry with secret inputs is refused at start-up.
- **A plain `str` is still stored in clear.** Type a secret parameter as `SecretStr`.
- **A secret input below a serializer of your own is refused.** A `SecretStr`, `SecretBytes` or
  `Secret[...]` job input, or a model with a hidden field, under a `field_serializer`,
  `PlainSerializer`, `WrapSerializer` or `model_serializer` could be stored in clear, so `dispatch`
  refuses the job with `InvalidInput` naming the field. Remove the serializer from the job's input
  type and reveal the secret in `handle`.
- **Some untyped inputs are refused too.** In an `Any` or `dict[str, Any]` input, `dispatch` refuses
  (`InvalidInput`: "a secret input in this shape cannot be queued") a secret or a hidden-field model
  below a serializer of your own, a generator, and an enum member whose value is or holds a model or
  a secret. Pass a list, dict or tuple, or type the field.
- **An optional secret left out needs nothing.** A secret whose value is `None` is not encrypted, and
  needs no `APP_KEY`.
- **`JobsFake.queued()` shows `"[redacted]"` for a secret input.** A test that read a hidden field's
  value from `queued()` now sees the placeholder. `JobsFake.assert_queued` still matches on the real
  value: it opens the sealed inputs with the test app's `APP_KEY`.
- **Upgrade workers before, or together with, the processes that queue jobs.** An old worker does not
  know the `sealed` field. It parks a job with sealed inputs as `EnvelopeRejected` and never runs it
  with `"[redacted]"`. `panther jobs:retry` refuses a job parked as `EnvelopeRejected`. After the
  upgrade, review it with `panther jobs:reseal JOB_ID`: the Redis driver keeps the envelope as it was
  queued, so the command can read it, and it queues the job again once you confirm.
- **Jobs already queued keep their inputs in clear.** A job queued before the upgrade is not sealed
  afterwards: its inputs stay as they were until it runs. Let the queue drain, or delete and queue
  those jobs again.
- **Audit entries** now show `"[redacted]"` for a `SecretStr` input too.

### GraphQL requests hold one database connection at a time

**Likelihood of impact: low.** A GraphQL query's root fields used to run their database work in
parallel, one connection each, so one query with 20 root fields could take every connection of the
default 15-connection pool and leave other requests waiting. A new setting, `GRAPHQL_MAX_CONNECTIONS`
(default `1`), bounds the connections one GraphQL request holds at once; root fields and relation loads
past it wait their turn inside the request, and none is refused. Two things change:

- **At the default, a query's root fields read one after another.** A query with many root fields takes
  longer than before when the server is otherwise idle; under load, other requests keep their
  connections. To get the old parallelism back for such queries, set `GRAPHQL_MAX_CONNECTIONS` higher,
  but below `DATABASE_POOL_SIZE` + `DATABASE_MAX_OVERFLOW`, so one request cannot hold every connection.
- **`GRAPHQL_MAX_CONNECTIONS` above `DATABASE_POOL_SIZE` + `DATABASE_MAX_OVERFLOW` is refused when
  settings load.** Only a value you set yourself can be; the default always fits.

### Audit redaction runs before every audit sink

**Likelihood of impact: low.** Bast now redacts the inputs of an audit entry before the entry
reaches any audit sink. A custom sink installed through `bast.hooks` now receives entries with
secret-named keys and hidden fields already redacted. Before, only the database sink redacted by
key name. In turn, `DatabaseAuditSink` no longer redacts by key name itself: it only cleans the
inputs to JSON.

Only an app that builds its own `AuditRecord` and hands it to a sink is affected, including
through a fan-out sink that forwards to the database sink. Its inputs are now stored as given.
**If you do not do that, there is nothing to do.**

- Redact the inputs yourself, by key name and by hidden field, before you hand the record to a sink.

See [Custom audit sinks](../features/audit.md#custom-audit-sinks).

### Every request body is capped at 1 MiB (`REQUEST_MAX_BYTES`)

**Likelihood of impact: medium.** Before, only REST routes whose action takes an `Upload` and multipart
GraphQL requests had a body cap; every other body was read whole, however large, before the caller was
known. Now every request body on every door is capped by a new setting, `REQUEST_MAX_BYTES` (default
`1048576`, 1 MiB). A body over it is refused on its `Content-Length` before a byte is read, or the
moment a streamed body passes it:

- **REST and GraphQL:** `413` with `{"error": {"code": "too_large", "message": "The request body is larger
  than allowed (1048576 bytes)", "details": null}}`.
- **`/mcp`:** `413` with `{"jsonrpc": "2.0", "id": null, "error": {"code": -32600, "message": "Request
  body too large", "data": {"code": "too_large", "max_bytes": 1048576}}}`. It was `413` with the plain
  text `Request body too large`, and only past 4 MiB.

What to do:

- **If a client sends JSON bodies over 1 MiB** (bulk imports, large GraphQL variables, long tool
  arguments), raise `REQUEST_MAX_BYTES`, or send the data as a file (an `Upload`).
- **`REQUEST_UPLOAD_MAX_BYTES` must now be at least `REQUEST_MAX_BYTES`**, or the app refuses to start
  with a `ConfigurationError`: an upload route is never stricter than any other.
  If you lowered `REQUEST_UPLOAD_MAX_BYTES` below 1 MiB, lower `REQUEST_MAX_BYTES` with it.
- **Your own app middleware and routes are capped too.** A middleware that reads the body, or a route a
  module adds, gets `REQUEST_MAX_BYTES`; a body over it is answered `413 too_large`.
- **A JSON body sent to a REST route whose action takes an `Upload` is capped at `REQUEST_MAX_BYTES`**,
  no longer at `REQUEST_UPLOAD_MAX_BYTES`: it names its files by upload reference, so it is small. Only
  a multipart body (the file bytes themselves) may be as large as `REQUEST_UPLOAD_MAX_BYTES`.
- **A multipart body sent to a REST route whose action takes no `Upload`** is still `415`, but is no
  longer read before it is refused; neither is a body that is neither JSON nor multipart sent to one
  that does.

An oversized body is refused before the caller is resolved, so it is not audited.

### A DATABASE_URL that names no driver is refused, whatever is installed

**Likelihood of impact: low.** Bast has always refused a `DATABASE_URL` that names no driver, such as
`postgresql://`, but it relied on SQLAlchemy choosing a synchronous default. With psycopg 3 installed,
SQLAlchemy chose psycopg for a bare `postgresql://`, and Bast let it through. Bast now refuses a URL that
names no driver itself, before SQLAlchemy chooses one. **If your URL names a driver
(`postgresql+asyncpg://` and so on), there is nothing to do.** Otherwise, add the driver the error
message names.

### File uploads for actions: a `storage` extra, a 415 and two settings

**Likelihood of impact: low.** Actions can now take files: a parameter typed `Upload`, sent by upload
link reference or inside a multipart request. See
[Uploads in actions](../features/storage.md#uploads-in-actions). Three things change for existing
apps:

- **A new `storage` extra.** Multipart uploads need `python-multipart` 0.0.31 or later, which comes
  with `pip install "Bast[storage]"`. Earlier versions have published denial-of-service advisories
  (unbounded part headers, large preambles), and the parser runs before the caller is checked, so if
  your own lock file pins an older one, upgrade it. `Bast[s3]` now includes it, and so does `Bast[all]`. An app with the
  `storage` feature on that serves an action taking an `Upload` refuses to start without it, with a
  `ConfigurationError` naming `Bast[storage]`. **If none of your actions takes an `Upload`, there is
  nothing to do.**
- **A multipart body sent to a REST route whose action takes no `Upload` is now `415`**
  (`unsupported_media_type`: `This action does not accept a body of this content type`). It was `422`
  (`validation_error`: `The request body is not valid JSON`). A client that checks for `422` there
  should check for `415`. Other bodies that are not JSON are still `422` on those routes. The caller
  is still checked first, so a caller who is refused (credentials that are not valid: `401`) gets the
  same answer as before.
- **Two new settings**, both checked at start-up when `storage` is on:
    - `REQUEST_UPLOAD_MAX_BYTES` (default `10485760`, 10 MB): the largest request body on a REST route
      whose action takes an `Upload`, JSON or multipart, and the largest multipart GraphQL request.
      Must be above zero.
    - `UPLOAD_REFERENCE_LIFETIME` (default `86400`, 24 hours): seconds an upload reference stays valid,
      from `60` to `604800`.

    `UPLOAD_MAX_BYTES` keeps its meaning: the ceiling of `upload_link(max_bytes=...)`.

`UploadLink` has a new field, `reference` (`None` unless the link was made by a caller in its
organization, with a usable `APP_KEY`). Code that builds an `UploadLink` itself, or compares one
field by field, sees it.

### Cross-site requests without credentials are refused

**Likelihood of impact: medium.** A cross-site guard is now on by default. It refuses a state-changing
request (any method but `GET`, `HEAD` and `OPTIONS`) to `/api`, any path under `/api/`, `/graphql` or
(with `storage`) any path under `/storage/` that a browser marks as sent from another origin, including
a sibling subdomain of the same site, and that carries neither a bearer token (`Authorization: Bearer`)
nor an API key (`X-API-Key`). HTTP authentication a browser adds by itself (`Authorization: Basic`,
`Digest`, `Negotiate` or `NTLM`) does not exempt a request, and in an app with no caller steps (no `auth`
feature, no caller step of your own) nothing does.
Before, such a request reached the action: a plain HTML form on another origin that posts to a public
action, or a `fetch` with `mode: "no-cors"`. It now gets a `403` with the message
`Cross-site request refused`, and no action runs.

Servers, CLIs, AI clients and callers that send a bearer token or an API key are unaffected, and so are
pages on the app's own origin with `APP_URL` set to that origin (an older browser that sends no
`Sec-Fetch-Site` relies on `APP_URL`). `/mcp`, `/health` and paths outside those above are not guarded.
A page on an origin listed in `CORS_ALLOWED_ORIGINS` (as an exact origin or a pattern, not `*`) or on
`APP_URL`'s origin is trusted.

- **A sibling subdomain posts to your app:** an HTML form at `https://www.example.com` that posts to a
  public action at `https://api.example.com` needs no CORS, so it worked before. The browser marks it
  `same-site`, and it is now refused. List its origin: `CSRF_TRUSTED_ORIGINS=https://www.example.com`.
- **A partner site's pages call your public actions without credentials:** list its origin in
  `CSRF_TRUSTED_ORIGINS`, such as `CSRF_TRUSTED_ORIGINS=https://partner.example.com`.
- **You use `CORS_ALLOWED_ORIGINS=*` with a browser front end:** a lone `*` trusts no origin. A front end
  on another origin that calls a public action without a token (sign-in, registration, password reset)
  now gets a `403`, and so does its browser upload to a signed storage link (a `PUT`). Fix it by listing
  the front end's origin in `CORS_ALLOWED_ORIGINS` or in `CSRF_TRUSTED_ORIGINS`, such as
  `CSRF_TRUSTED_ORIGINS=https://app.example.com`.
- **To keep the old behaviour:** set `CSRF_PROTECTION=false`.

See [Refuse cross-site requests (CSRF)](../how-to/csrf.md).

### A schedule entry whose cron can never fire stops startup

**Likelihood of impact: very low.** An entry in `config/schedule.py` whose cron names only days of the
month that its months never have, such as `0 0 30 2 *` (February 30) or `0 0 31 4,6,9,11 *`, now stops
the app with a `ConfigurationError` naming the entry. Before, the app started and the entry silently never
queued anything (`panther scheduler` listed its next fire as `-`). A leap day (`0 0 29 2 *`) is still
accepted, and so is a cron that restricts both the day of the month and the day of the week, since either
one matching is enough. **If your app still starts after upgrading, there is nothing to do.**

- If it now refuses to start, fix the entry's cron (for the last day of a month, use the 28th, or one
  entry per month length), or remove the entry.

### An action input with an unresolvable forward reference stops startup

**Likelihood of impact: low.** `Bast(...)` now refuses to start, with a `ConfigurationError`, when an
action the app runs has an input model (or a model, `TypedDict` or dataclass nested in it) with a string
forward reference that cannot be resolved, such as `customer: "Ghost"` when no `Ghost` exists, or a local
class defined after the model inside a function. The error names the action, the class that holds the
reference and the missing name. Before, the app started and every call to that action failed with a `500`.
A forward reference that resolves later in the same module still works, and an action the app does not
run (its feature is off) is not checked. **If your app still starts after upgrading, there is nothing to do.**

- If the app now refuses to start, define or import the named class at module level in the module that
  holds the reference. A class defined inside a function after the model cannot be found from the model's annotation.

### SQLite no longer hands out a deleted row's id again

**Likelihood of impact: low.** On SQLite, Bast tables are now created with `AUTOINCREMENT`, so in a table
created this way the id of a deleted row is not given to a later row. Before, SQLite reused the highest
id once its row was deleted. A revoked or rotated API key's id could then go to a newly created key, and a
job queued by the old key would run as the new one. PostgreSQL, MySQL 8 and later, MariaDB 10.2.4 and later, and SQL Server never
reused ids. **If you use one of those, there is nothing to do.**

A SQLite database that already exists keeps its old tables, and they keep reusing ids. `migration:create`
does not see the difference, so it writes no migration for it.

- **Development database:** delete the database file and run `panther migration:run` again. The tables
  are created new, with `AUTOINCREMENT`. Empty the job queue too: the new file hands out ids from 1 again,
  and a job queued against the old file (it names its user or API key by id) would run as whoever has
  that id now. Bast has no command for this: with `QUEUE_DRIVER=redis`, delete the keys that start with
  `bast:jobs:` on the server your `REDIS_URL` names, or flush your development Redis:

    ```sh
    redis-cli -u "$REDIS_URL" --scan --pattern 'bast:jobs:*' | xargs -r redis-cli -u "$REDIS_URL" del
    ```

    `-r` skips the `del` when nothing matches (GNU and macOS `xargs` both accept it). `QUEUE_DRIVER=memory`
    loses its queue when the process stops. Restoring an older backup has the same effect on any database,
    since the backup's id counters are older too: empty the queue then as well.
- **A database you must keep:** rebuild its tables with a migration. `migration:create` writes nothing
  here, so add the file yourself in `migrations/versions/`. Give it a new `revision`, and set
  `down_revision` to the revision of your latest migration (it is in that file's name). Put this in
  `upgrade()` and run `panther migration:run`:

    ```python
    import sqlalchemy as sa
    from alembic import op


    def upgrade() -> None:
        if op.get_bind().dialect.name != "sqlite":
            return
        for table in sa.inspect(op.get_bind()).get_table_names():
            if table == "alembic_version":
                continue
            with op.batch_alter_table(table, recreate="always", table_kwargs={"sqlite_autoincrement": True}):
                pass
    ```

    This copies each table and keeps its rows, columns, indexes, foreign keys and unique constraints. The
    primary key's constraint name (`pk_<table>`) is not kept; nothing in Bast uses it on SQLite. A table
    without a single integer primary key (a composite or text key) is rebuilt as it was, without
    `AUTOINCREMENT`, which SQLite allows only on an integer primary key. An id freed *before* the rebuild can
    still be handed out once; an id freed after it is not. Back up the file first.

    A later migration that rebuilds one of these tables on SQLite (Alembic does this to drop or alter a
    column, or to change a constraint) keeps both `AUTOINCREMENT` and the table's id counter. That is done by
    `bast.models.migrate`, which the generated `env.py` imports: keep that import if you edit `env.py`. If a
    rebuild cannot carry them over, it prints a warning on stderr naming the table: when it cannot tell which
    table it copies (two tables whose names share their first 37 characters), or when the table spells
    `AUTOINCREMENT` in a form Bast does not recognise (a comment between `PRIMARY KEY` and `AUTOINCREMENT`, or
    `PRIMARY KEY (id AUTOINCREMENT)`). To repair that table, rebuild it on its own with the recipe's line,
    `op.batch_alter_table("<table>", recreate="always", table_kwargs={"sqlite_autoincrement": True})`. That
    restores `AUTOINCREMENT` but not the counter: an id freed before then can be handed out once.

See [Database notes](../features/database.md#database-notes).

### Invitations record who sent them

**Likelihood of impact: medium.** Invitations now record the user who sent them, in a new nullable column,
`invitations.invited_by_id`. Removing a member now also cancels the unaccepted invitations they sent in
that organization, to any address, as well as those to their own address.

- Run `panther migration:create` and `panther migration:run` **before** you deploy the new code. Every
  read of the `invitations` table selects the new column, so inviting, accepting and removing members fail
  until it exists.
- Invitations sent before the upgrade have no recorded sender, so removing the person who sent them does
  not cancel them (only those to that person's own address). They expire within seven days. During that
  time, when you remove an owner or admin you do not trust, check the `invitations` table for unaccepted
  rows in the organization and delete the ones you did not expect.
- An invitation sent with an API key records no sender either, and API keys stay when a member is
  removed. Revoke the keys a removed manager could have used.

See [Members](../features/organizations.md#members).

### Personal MCP tokens are capped per user

**Likelihood of impact: low.** With the `mcp` and `auth` features, a user can now hold at most
`MCP_TOKEN_MAX_PER_USER` live (unexpired) personal MCP tokens, 25 by default, per organization (per user
without `organizations`). A user who already holds that many cannot create another until they revoke one
or one expires, and the attempt is refused with a `422` `validation_error`. Tokens that exist keep working.

- To allow more, set `MCP_TOKEN_MAX_PER_USER` (1 to 1000; 0 and "unlimited" are refused at start-up).
- Expired tokens do not count, so only users with 25 or more live tokens are affected.
- Creating a token now deletes the caller's own expired tokens in that organization, so their names can be reused and
  they no longer appear in the list.

See [Personal MCP tokens](../features/mcp-tokens.md#the-cap-on-live-tokens).

### Email verification adds a column and a table

**Likelihood of impact: low.** Email verification is new and off by default. It adds a nullable column,
`users.email_verified`, and a table, `email_verifications` (`user_id`, `email`, `purpose`, `generation`,
`token_hash`, `expires_at`, `used_at`). Nothing about sign-in, registration or any policy changes until you
set `EMAIL_VERIFICATION` to `optional` or `required`.

- Run `panther migration:create` and `panther migration:run` **before** you deploy the new code.
- A NULL `users.email_verified` counts as verified. Existing users, accounts registered while
  `EMAIL_VERIFICATION` is `off`, and users made by seeds or scripts keep NULL and stay subject to nothing.
  Only registering under `optional` or `required` stores `false`.
- Setting `EMAIL_VERIFICATION` to anything but `off` needs the `mail` feature, or the app refuses to start.
- `EMAIL_VERIFICATION_URL`, when set, must be an absolute `https` URL (plain `http` only to localhost).
- The built-in policy is named `email.verified`. An app policy named `verified` is yours and unaffected.
- Accepting an invitation stores an account it creates as verified; it no longer marks an existing
  account verified.
- Switching to `required` leaves access tokens already issued working for at most `ACCESS_TOKEN_TTL`
  seconds. Refresh tokens are checked at once. API keys created by an unverified owner keep working.

See [Email verification](../features/auth.md#email-verification).

### Accepting an invitation for an existing account needs proof

**Likelihood of impact: medium.** `AcceptInvitation` (`POST /api/auth/invitations/accept`, the GraphQL
mutation and the MCP tool) used to ignore `password` when the invited address already had an account, so
the token alone joined that account to the organization. The token proves only who reads the mailbox,
and someone else may have registered the address first. Now the caller must prove control of the account.

- **Clients that accept for an existing user with the token only now get `422`**
  (`This invitation is for an existing account: sign in as that account, or send its password`, with
  `details: {"password": "Sign in as the invited account, or send its password"}`). Nothing is written and
  the invitation stays usable. Send the user's access token as a bearer (a personal MCP token on the MCP
  door), or send `password` with the account's current password. A wrong password gives `422`
  `Incorrect password`. API keys and agents are not proof. An AI client using the user's own personal MCP token
  counts as the user. Being signed in as a different account is not proof. A client that proves control
  by password should not send a stale or expired bearer token: it gets `401` `Invalid or expired access
  token` before the password is checked. An account that is already a member needs proof too.
- **New accounts work as before** (`password` and `name`), with two client-visible changes. The 12-character
  minimum is now checked in the action: a short password gives `The password must be at least 12 characters`
  with `details: {"password": "Must be at least 12 characters"}`, a dict instead of the list of errors
  pydantic gave. The API schema now shows `password` with `minLength` 1 instead of 12, because the
  action also takes the password of an existing account, which may be shorter. Update any client that
  reads the old error shape or the schema's `minLength`.
- **A squatted address:** a password reset alone does not give the account back. The real owner resets the
  password (the reset mail goes to the address, and it signs out every session), then revokes the account's
  [personal MCP tokens](../features/mcp-tokens.md#list-and-revoke) in each organization it belongs to,
  reviews the [API keys](../how-to/api-keys-and-roles.md#revoke-or-rotate-an-api-key) of each
  organization the account administers (keys belong to the organization and record no creator), leaves or
  deletes organizations they did not create, and only then accepts the invitation. See
  [Invitations](../features/organizations.md#invitations).
- **An invitation works once.** If two accepts of the same invitation run at the same time, one succeeds and
  the other gets `Invalid or expired invitation`.
- An existing account's email verification is unchanged by accepting.
- **Limited out of the box:** with the `rate_limits` feature on, `accept_invitation` is limited (20 a minute
  per address; 10 an hour per invitation token), because the password proof makes it a guessing door. After ten wrong passwords for one invitation the next
  attempt is refused for about 6 minutes, and sustained guessing is held to 10 an hour. See
  [the built-in auth limits](../features/rate-limiting.md#the-built-in-auth-limits).

See [Invitations](../features/organizations.md#invitations).

### `field(hidden=True)` is no longer accepted as input

**Likelihood of impact: low.** A hidden field is now read-only unless you declare it
`read_only=False`. The generated create and update, and `Model.input_model()`, no longer take it: a
client that sends one gets a `422` (`validation_error`) on REST, and GraphQL answers with an error
because the argument does not exist; an MCP tool's input schema no longer lists it and a call that
sends it fails validation. Your own code can still set it.

- A model exposed for `create` that has a hidden field with no default, and that is not `| None`,
  now refuses to start with a `ConfigurationError`: a read-only field needs a default, since
  clients cannot send it. Give the field a default or `| None`.
- If clients are meant to send the value but never read it back (a PIN, a webhook secret), write
  `field(hidden=True, read_only=False)`. That is the explicit opt-in for a write-only field. It makes
  the field writable on both create and update, so use it only when every caller allowed to update
  may also replace the secret.
- `Model.input_model()`, as used in a custom action, no longer includes hidden fields. A custom action
  that builds a record from it must set the hidden value in code, or the insert fails if the column
  has no default.
- `field(hidden=True, read_only=True)` keeps working and needs no change; the `read_only=True` is now
  redundant.

### `DATABASE_URL` needs `@`, `#` and `?` percent-encoded on server databases

**Likelihood of impact: low.** On PostgreSQL, MySQL, MariaDB and SQL Server, start-up now refuses a
`DATABASE_URL` in which Bast cannot tell where the password ends. Earlier, such a URL could connect to
the wrong host, or show part of the password in a connection error. SQLite URLs are not affected.

- A raw `@` in a query value must now be written as `%40`: write
  `postgresql+asyncpg://u:p@h/db?application_name=a%40b`, not `...application_name=a@b`.
- A user name or password that contains `#`, `?` or `@`, or a user name that contains `/`, is refused
  unless percent-encoded: `u:a#b@h/db` becomes `u:a%23b@h/db`, and an Azure-style `user@server` becomes
  `user%40server`. Running `urllib.parse.quote_plus` on the whole user name and the whole password
  always works.
- For SQL Server's `odbc_connect`, use three slashes (`mssql+aioodbc:///?odbc_connect=...`).

The error names what to change and never shows the URL. See
[Database notes](../features/database.md#database-notes).

### Access tokens are signed with a derived key, so each is refused once

**Likelihood of impact: high, with a small effect.** Access tokens are now signed with a key derived from `APP_KEY`
(labelled `bast.auth`), not with `APP_KEY` itself. This is what lets a rotation keep tokens valid. The
price is paid once, when you upgrade: every access token issued before the upgrade is refused.

- Clients get a 401 and ask for a new access token with their refresh token. Refresh tokens are
  unaffected, so nobody has to log in again.
- Nothing to change in your code or settings. If you serve long-lived clients that do not refresh on a
  401, tell them first.
- The same release adds `APP_KEY_NEXT` and `APP_KEY_PREVIOUS`, `panther key:rotate`, `key:status`,
  `key:reseal` and `jobs:reseal`, so later rotations do not repeat this. See
  [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).

### `search` is a reserved field name

**Likelihood of impact: low.** `Model.search` is now the search method, on every model, whether the `search`
feature is on or not. A model with a field called `search` fails at class definition with
`ConfigurationError` (`'search' is reserved by Bast`). Rename the field, and its column with a migration:

```sh
panther migration:create -m "rename the search field"
panther migration:run
```

Read the generated file before you apply it: an autogenerated rename is a drop and an add, which loses the
column's data, so change it to an `op.alter_column(..., new_column_name=...)` by hand.

## Upgrading to 2.0 from 1.x

**Likelihood of impact: high.** Bast 2 is a rewrite, not an update. No 1.x application runs on it
unchanged, and there is no automatic way to port one. If you cannot port yet, stay on 1.x: the last 1.x
release is preserved at the [`v1-final`](https://github.com/moluwole/Bast/tree/v1-final) tag.

### Installing one series or the other

Both series are the `Bast` package on PyPI. Every Bast 2 version before 2.0.0 is a pre-release, which
pip and uv install only when asked:

| You want | Require |
|---|---|
| To stay on 1.x, now and after 2.0.0 | `Bast<2`, or `Bast==1.0.1`. A plain `Bast` installs 1.0.1 today and Bast 2 once 2.0.0 is out |
| Bast 2 | `Bast[sqlite,auth]==2.0.0a1` (with your own extras), in a new virtual environment |

1.x and 2.x cannot share an environment: both are the package `bast`, and both install a `panther`
command.

What 2.0 needs:

- **Python 3.12 or newer.**
- **A new project layout.** Start one with `panther new` and move your code into it, rather than
  editing a 1.x project in place. The [quickstart](../quickstart.md) walks through it, and
  [The Panther CLI](../cli/index.md) covers the commands.

### What replaces what

| 1.x | 2.0 |
|---|---|
| A Tornado server | An ASGI app, served by Granian with `panther run` |
| Controllers and routes | Actions, served for you as REST endpoints and GraphQL fields; see [Concepts](../concepts.md#define-once) |
| Checks written inside controllers | Policies and scopes, applied the same way through every door |
| Route middleware (`panther create:middleware`) | [Middleware](../features/middleware.md) for what runs around requests (headers, logging); CORS is built in ([settings](../how-to/cors.md)); rate limits are the `rate_limits` feature ([Rate limiting](../features/rate-limiting.md)); who may call an action is a policy. There is no `create:middleware` command |
| Orator models and migrations | `bast.Model` and the `database` feature, with `panther migration:create` and `panther migration:run`; see [Database](../features/database.md) |
| The validator module | Typed action inputs and model fields, validated before your action runs |
| Sessions | The `auth` feature: login with access and rotating refresh tokens, and API keys; see [Auth](../features/auth.md). With `views` on, people sign in to your pages with a [cookie](../features/sign-in.md) |
| Jinja2 views and static files | The `views` feature: pages that run your actions and render Jinja2 templates, with static files; see [Pages and templates](../features/views.md). Or put a frontend of your own in front of the API |

Bast 2 also adds what 1.x did not have: tenancy, audit, background jobs, mail and file storage, each
switched on in `config/app.py` (see [opt-in features](../concepts.md#features-are-opt-in)).

### A suggested order

1. Read [Concepts](../concepts.md) and [Known limitations](../limitations.md) before you move a
   production application.
2. Run `panther new` for a fresh project, and work through the [tutorial](../tutorial/index.md) so
   the shape is familiar.
3. Port your data model: one `Model` per table, and a migration with `panther migration:create`.
   Moving existing data is yours to plan; Bast 2 does not read Orator's migration history.
4. Port each controller as an action, and write the policy that guards it.
5. Move permission checks from middleware into policies; port the rest to [middleware](../features/middleware.md), or to your proxy ([Reverse proxy and HTTPS](../deployment/reverse-proxy.md)).
6. Port views and static files to the `views` feature ([Pages and templates](../features/views.md)), or
   replace them with a frontend served elsewhere.
7. Test over HTTP ([Testing](../testing/index.md)) and deploy following the
   [production checklist](../deployment/checklist.md).

## Upgrading between 2.0 development releases: personal MCP tokens

**Likelihood of impact: low for most apps, but not for an app with `audit` on.** Only an app with `auth` and
`mcp` both on, or with `audit` on, has anything to do, and only if it already has a database created by an earlier 2.0 development release (a new project gets
everything from its first migration). This is a change between development snapshots of `main` before
2.0.0a1, not between published versions. Two schema changes arrive:

- **A new table, `bast_mcp_tokens`**, for [personal MCP tokens](../features/mcp-tokens.md). It exists
  only with both `auth` and `mcp` in `features`; with either off, nothing is created.
- **A new nullable column, `bast_audit_entries.credential`**, with `audit` on. It holds the name of the
  personal token a tool call came through; it is empty for existing rows and for every other call.

Neither needs code changes. With `audit` on, **until the `credential` column is migrated, every mutating
request returns a 500** (requests refused for invalid input still get 422), because the new code writes the column on every audit entry, and a refused call is
audited too. That includes sign-in and token refresh, so nobody can sign in. An audited call's own data change is
committed before the audit write fails, so the 500 does not mean the change was rolled back. Generate and apply a
migration as for any model change, with the new Bast installed and your `features` as they will run:

```sh
panther migration:create -m "personal mcp tokens"
panther migration:run
```

Read the generated file before you commit it (it should hold only these two changes), and apply it on each
deploy before the new version starts serving, as the [deploying guide](../deploying.md#migrations) describes.

Three other things to know about personal tokens:

- **Every new token expires.** A token created without `expires_in_days` (or with `null`) now lasts
  `MCP_TOKEN_DEFAULT_TTL_DAYS` days, 90 by default (set it between 1 and 3650). Tokens created earlier with no
  expiry keep working and the list shows them with `expires_at: null`; revoke and re-create them to give them one.

- **Turning `organizations` off later unbinds tokens.** Without `organizations`, a token's stored organization is
  ignored and the token acts with its user's app-wide roles. If you ever switch the feature off, revoke the
  existing tokens first, or accept that they now act with those app-wide roles.
- **Turning `organizations` on later keeps tokens working.** `panther organizations:backfill` moves each existing
  personal token into the new organization and dates each new membership to its user's `created_at`, so the
  tokens do not count as belonging to a former member. Existing tokens keep working after the backfill.

## Related

- [Releases](releases.md)
- [Concepts](../concepts.md)
- [Not in Bast yet](not-yet.md)
- [`UPGRADE.md` on GitHub](https://github.com/moluwole/Bast/blob/main/UPGRADE.md)
