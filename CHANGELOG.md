# Changelog

All notable changes to Bast are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and Bast follows
[semantic versioning](https://semver.org/spec/v2.0.0.html) from 2.0.0. Versions are written as Python
packaging writes them ([PEP 440](https://peps.python.org/pep-0440/)): `2.0.0a1` is the first alpha of
2.0.0.

What you must change in your application for a release is in the
[upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md). What each pre-release promises
is in the [API stability policy](https://bast.readthedocs.io/en/latest/project/stability/).

## [Unreleased]

### Added

- **OAuth sign-in for MCP clients: the `oauth` feature** (17tnw2bq3d5). A client that cannot send a header, such as
  ChatGPT or a Claude workspace, sends the person to the app to sign in, and gets tokens that act as that person through
  `/mcp` only. The app is its own authorization server: client ID metadata documents, PKCE, rotating refresh tokens, and
  no client secret. The consent page is your own front end's, over ordinary actions (read, approve, deny, list,
  disconnect). Needs `auth` and `mcp`, `pip install "Bast[oauth]"`, `APP_URL`, `OAUTH_CONSENT_URL` and a migration. A person
  holds up to `OAUTH_CONNECTIONS_MAX_PER_USER` (25) connections in an organization, and their connections go when they are
  removed from it. With the feature on, `/mcp` answers `401` to a request without credentials. See
  [OAuth sign-in for MCP clients](https://bast.readthedocs.io/en/latest/features/mcp-oauth/).
- **Methods and properties on `User`, `Organization`, `Membership` and `Invitation`** (17tnw2bwxmu). What you write on an extension
  (`Bast(model_extensions={User: AccountFields})`) now works on the built-in model: methods, properties, class and static methods, constants,
  `super()`, `__str__` and `__repr__`. `isinstance(user, AccountFields)` is true. An extension cannot replace anything Bast relies on: a name
  the model has, or another special method, stops the app from starting, with an error that says what to write. An extension that is
  refused leaves the models, and an app built before, as they were; if that app cannot be set up again, the error says so. A record given as an input
  is named by its id in the audit log and by its model and id in a rate limit's key, not by its own text. See
  [Add a method or a property to `User`](https://bast.readthedocs.io/en/latest/orm/extending/#add-a-method-or-a-property-to-user).
- **Copy a stored file inside a disk: `disk().copy(source, target)`** (17tnw2bwru8). On S3 and Spaces the provider copies, so
  the bytes do not pass through the app. `info()` now returns a `FileInfo` with a `version`, and `read`, `stream` and
  `copy` take `version=`: an app gets the file it checked, or `FileChanged` if a client replaced it through an upload
  link (on S3, see [what a version can miss](https://bast.readthedocs.io/en/latest/how-to/files/#what-a-version-can-miss-on-s3)). The copy keeps the content type (or takes `content_type=`) and no other header an uploader stored. A server that
  ignores the condition on a copy is refused with an error. See
  [Check a file, then keep it](https://bast.readthedocs.io/en/latest/how-to/files/#check-a-file-then-keep-it).
- **Filter through a relation** (17tnw2bvq8w). In `where()` and `bast.Q`, a relation's name takes a query of the related
  model: `Note.where(notebook=Notebook.where(name="Home"))`, `Notebook.where(notes=Note.where(pinned=True))` for the
  notebooks with at least one such note, and one inside another for a relation further away. The filter adds no
  statement, and no record comes back twice. `get()`, `count()`, `page()`, `paginate()`, `aggregate()`, `update()` and `for_update()` all
  take it. The related query finds what it would find on its own: the organization, the policy scopes and soft delete
  apply at every step, so a filter tells nobody about a row they may not see. It refuses a hidden field, `order_by()`,
  `limit()`, `offset()` and `for_update()`; a policy scope cannot filter through a relation. See
  [Filter by a relation](https://bast.readthedocs.io/en/latest/orm/queries/#filter-by-a-relation).
- **Sort by a related record, or by a total of them** (17tnw2bvq8w). `order_by()` takes `bast.Related`:
  `Related("notebook", "name")` for a field of the parent, `-Related("tasks", Count(), Task.where(done=False))` for a
  `Count`, `Sum`, `Min` or `Max` of the records it has, and `Related("variants.stock_levels", Sum("quantity"))` for one
  further away. It works with `get()`, `first()`, `page()` and `paginate()`, adds no statement, and changes no answer but the
  order. A record the caller may not read never counts, at any step, and hidden fields are refused. Every page reads all the
  related records the caller can see. See
  [Sort by something related](https://bast.readthedocs.io/en/latest/orm/queries/#sort-by-something-related).
- **Load related records for a whole list: `with_related()`** (17tnw2bvq8w). `Note.query().with_related("notebook").get()`
  fills `note.notebook` on every note with one more statement, whatever the length of the page, and a dot leads further:
  `with_related("tag_links.tag")`. It works with `get()`, `first()`, `first_or_fail()`, `page()` and `paginate()`, and calls add
  up. A related record the caller may not read is `None`, or not in the list; a `HasMany` holds at most `MAX_PAGE_SIZE` records for
  each parent. Setting `note.notebook_id` to another id forgets the notebook, loaded or assigned earlier, and so
  does saving the note in a later context for one that was loaded: reading it raises `RelationNotLoaded`. See
  [Load them for a whole list](https://bast.readthedocs.io/en/latest/orm/relations/#load-them-for-a-whole-list).
- **A `HasMany` attribute is a read-only sequence to a type checker** (17tnw2bvq8w): `for note in notebook.notes` and `len()`
  type-check, and `append()`, which saves nothing, is reported.
- **Error reporting: `SENTRY_DSN` sends the app's errors to Sentry** (17tnw2bu8h6), with the new `sentry` extra. Every
  door, middleware, job, schedule and realtime path sends one event per failure, and a line that keeps failing sends one
  a minute, with a count. An event holds the exception's class and frames and where it happened, and never a local
  variable, header, body, query string or SQL parameter; exception messages, user ids and three more items are off until
  `ERROR_REPORTS_INCLUDE` names them. GlitchTip, Bugsink, Better Stack and Datadog say they take the same events.
  `bast.error_reports.register_error_reporter` adds a tool of your own, `error_report_hook` in `config/app.py` adds tags
  or drops an event, and `bast.report_error(exc)` reports an error
  your code handled. See [Error reporting](https://bast.readthedocs.io/en/latest/deployment/error-reporting/).
- **`ERROR_REPORTERS=otel` sends the app's errors through OpenTelemetry** (17tnw2bwpbp), as one log record each, in the
  trace of the action or job that failed. It needs the `otel` extra and an SDK of your own with a log exporter; without
  one the server, the worker and the scheduler refuse to start. The record holds what the Sentry event holds, and no
  exception message unless you ask. For every reporter, an error event now names the span of the action that failed,
  over a WebSocket too, where it had no trace, and `ErrorEvent.trace_sampled` says whether that trace is kept. See
  [Send errors through OpenTelemetry](https://bast.readthedocs.io/en/latest/deployment/error-reporting/#send-errors-through-opentelemetry).
- **An app replaces the policies of Bast's member, API key and role actions** (17tnw2bwm43). `members.invite`,
  `members.manage`, `api_keys.create`, `api_keys.manage` and `roles.assign` are defaults: `@policy("members.invite")`
  takes the place of "owner or admin" on every door, and an app that replaces none sees no change. Two new policies
  keep a looser one safe, and can be replaced too: `roles.grant` (which roles a caller may hand out) and
  `members.act_on` (whom they may remove, suspend or reinstate). By default an owner or admin may as before, and anyone
  else only for a role they hold; an app's own subclasses that keep Bast's `handle` ask them too. Only an owner grants `owner`, removes an owner or touches an owner's key, whatever an
  app's policies say. See
  [Replacing Bast's own policies](https://bast.readthedocs.io/en/latest/policies/#replacing-basts-own-policies).
- **Edit an open invitation: `edit_invitation`** (17tnw2bwm45) changes the role of an invitation nobody has accepted. The link
  already mailed keeps working, no mail is sent, and the caller must be allowed to give both the old and the new role, and
  becomes the invitation's sender (`invited_by`). An app's `InviteMember.hold` is asked about the new role when the
  mail is out already, and can refuse the edit. An
  app edits its own fields too with an override (`EditInvitation`, hooks `check` and `edited`), and an action of its own calls
  `bast.organizations.change_invitation_role(ctx, invitation_id, role)`. The event `invitation.role_changed` has both roles. See
  [Editing an invitation](https://bast.readthedocs.io/en/latest/features/organizations/#editing-an-invitation).
- **An app adds its own check to cancelling an invitation** (17tnw2bwp08): `CancelInvitation` takes `override=True`, with a
  `check(ctx, invitation, extra)` hook that runs after Bast's checks with the invitation locked; a refusal saves nothing. See
  [Extending the invitation flow](https://bast.readthedocs.io/en/latest/features/organizations/#extending-the-invitation-flow).
- **An accept page reads what an invitation link is for** (17tnw2bwpbn): `lookup_invitation`, public and read-only, takes the
  token and answers the organization's name, the invited address, the role, the expiry and whether an account has the
  address. A token that no longer works gets `accept_invitation`'s own refusal. It is limited to 20 a minute per client
  address, `organization_actions` turns it off, and `LookupInvitation` takes `override=True` with a `details` hook for an
  app's own fields. See
  [What a link is for, before accepting](https://bast.readthedocs.io/en/latest/features/organizations/#what-a-link-is-for-before-accepting).
- **Cancel the invitations a member sent, from your own action** (17tnw2bwm44):
  `bast.organizations.cancel_invitations_sent_by(ctx, user_id)` cancels the open invitations that user sent in the
  organization in context, as `suspend_member` does, and returns how many. See
  [Cancelling the invitations a member sent](https://bast.readthedocs.io/en/latest/features/organizations/#cancelling-the-invitations-a-member-sent).
- **Append-only models: `bast.AppendOnly`** (17tnw2bwru7), for ledgers, consents and other rows that never change once saved.
  `save()` of a saved row, `delete()` and a bulk update raise `ConfigurationError`, and `migration:create` writes triggers that
  refuse a raw `UPDATE` or `DELETE` on every database. What would change a saved row is refused when the class is defined
  (`SoftDelete`, `on_delete="set_null"` or `"cascade"`, a generated `update` or `delete`), and a user named by such a row's
  `CreatedBy` stamp cannot be hard-deleted. `bast.append_only_lifted(op.get_bind(), table)` lets a migration correct the rows.
  An append-only model can be `ChangeLogged`. See
  [Keep rows that never change](https://bast.readthedocs.io/en/latest/how-to/append-only/).
- **`InvitationMailLimit` is exported from `bast.organizations`** (17tnw2bwm44), so an app can catch an invitation mail
  over a cap by its type.
- **A guide to models and queries** (17tnw2bwh4g): fields, table settings, saving, queries, lookups, long lists, totals
  and relations, each example with its model, its query and the response, and two reference pages that list every field
  option, `Meta` option, lookup and method. See [Models and data](https://bast.readthedocs.io/en/latest/orm/).
- **`Action.across_organizations`** (17tnw2bvq8r) names the record parameters that may be any organization's, for a
  global model whose rows belong to one. See
  [Records that belong to an organization](https://bast.readthedocs.io/en/latest/actions/#records-that-belong-to-an-organization).
- **A page of your own rows: `page.map(fn)`** (17tnw2bwetg). `Page` and `OffsetPage` turn into a page of `fn(item)` for
  each item, with the same cursor, or total and page fields. `fn` is a plain function; an async one is a `TypeError`.
  `Page[Row]` and `OffsetPage[Row]` now pass a type checker. See
  [A page of your own rows](https://bast.readthedocs.io/en/latest/models/#a-page-of-your-own-rows-map).
- **A result class names the GraphQL types of its pages** (17tnw2bwetg):
  `bast.graphql_name("Member", page="MemberFeed", offset_page="MemberList")`. Each name is optional.
- **A string that is GraphQL `ID`: `bast.Id`** (17tnw2bvrcq). An action parameter, a result, a field of an input or
  result class (also in `list[Id]`), or a model field typed `Id` or `Id | None` is `ID` on GraphQL instead of `String`.
  It is a `str` in Python, and REST, MCP and the WebSocket treat it as one; a model's column is a `str`'s, so there is
  no migration. GraphQL's `ID` takes an integer and passes it on as text, where the other doors refuse a number. No
  existing schema changes until an app uses it; changing a `str` argument to `Id` then asks clients to declare their
  GraphQL variables `ID`. See [Identifiers](https://bast.readthedocs.io/en/latest/models/#identifiers-id).
- **Row locks through the model query** (`Query.for_update(key_share=, nowait=, skip_locked=)`, 17tnw2bu3a5).
  `get()`, `first()`, `first_or_fail()` and `paginate()` of a locked query read the rows with a row lock held
  until the transaction ends, scoped as every query is (the organization filter, the actor's scopes, the
  soft-delete filter), and refresh records the context already holds. `FOR UPDATE` on PostgreSQL, MySQL and
  MariaDB (`key_share`: PostgreSQL's `FOR NO KEY UPDATE`), `WITH (UPDLOCK, ROWLOCK)` on SQL Server, and on SQLite
  the database's write lock, taken first. `nowait` answers `Busy` at once (MySQL's error 3572 is now `Busy` too);
  `skip_locked` leaves locked rows out. With `offset()` the rows skipped may be locked too. Refused in a read-only
  context, with `count()`, `aggregate()`, `page()` and `update()`, for `nowait` with `skip_locked`, and, as for `update()`, for a global model whose rows belong to an
  organization unless the query filters that column. See
  [Locking rows](https://bast.readthedocs.io/en/latest/models/#locking-rows-for_update).
- **Numbered pages with a total** (`Query.page()`, `Query.offset()`, `bast.OffsetPage`, `Meta.pagination`,
  17tnw2btzez). `page(number, size)` returns `OffsetPage(items, total_count, page, page_size, has_next_page)`: a
  `COUNT` and a `LIMIT`/`OFFSET` select, both scoped as `get()` is (organization, policy scopes, soft delete).
  `Meta.pagination = "offset"` makes a model's generated list take `page` and `page_size` in place of `first`
  and `after`. It answers that body on REST and MCP, and `<Type>OffsetPage { items totalCount page pageSize
  hasNextPage }` on GraphQL. An action can return an `OffsetPage` too. A page or size below 1 is
  `validation_error` `must_be_positive`, and a `page_size` over `MAX_PAGE_SIZE` is refused (`above_maximum`), not
  capped. `offset(n)` skips rows of `get()`, `first()` and `count()`. Cursor paging stays the default and is
  unchanged. See [Numbered pages](https://bast.readthedocs.io/en/latest/models/#numbered-pages-page-and-metapagination).
- **The audit logs keep personal data only as the app says, and have a retention** (17tnw2bvnj4).
  `Bast(audit_redaction={"phone": "mask", "name": "remove", "tax_id": "hash"})` names the keys the audit log's
  `inputs` and the change log's `changes` and `metadata` must not keep in clear, at any depth: `remove`
  (`"[redacted]"`), `mask` (`a***@example.com`, `***67`) or `hash` (an HMAC keyed from `APP_KEY`). The default is
  `bast.DEFAULT_AUDIT_REDACTION`, masking `email` and `new_email`. `AUDIT_CLIENT_ADDRESS` (`truncate`, the default;
  `keep`, `drop`) and `AUDIT_USER_AGENT` decide what both logs keep of the caller. `AUDIT_RETENTION_DAYS` and
  `CHANGE_LOG_RETENTION_DAYS` (365) are the cut-off of the new `panther audit:prune [--change-log]`, run as the role
  that owns the tables; nothing is deleted until it runs. Every audit entry Bast builds now comes from one builder,
  `bast.hooks.audit_record(...)`, which an app's own entries can use too. See
  [Personal data](https://bast.readthedocs.io/en/latest/features/audit/#personal-data).
- **A `Decimal` field's digits and places** (`field(max_digits=18, decimal_places=4)`, 17tnw2bu3a7). The column is
  `NUMERIC(max_digits, decimal_places)`; an omitted option keeps today's 18 and 2, so a field that declares neither
  is unchanged and needs no migration. `max_digits` is 1 to 38 and `decimal_places` 0 to 30 (and at most
  `max_digits`), what every supported database holds; outside that, on another type, or with a default that does
  not fit, the model is refused when defined. Every door refuses a value with more places or whole digits than fit
  (Pydantic's `decimal_max_places`, `decimal_whole_digits`, `decimal_max_digits`), a bulk `update()` refuses it as
  `invalid_value`, and each door sends the value at its field's places (`"1.2000"`). A change of either is an
  `alter_column` in the next `migration:create`. SQLite keeps a decimal as a float, exact to about 15 significant
  digits (ticket 17tnw2bvrbh). See
  [Decimal digits and places](https://bast.readthedocs.io/en/latest/models/#decimal-digits-and-places).
- **A blank setting means its default** (17tnw2bu8h7). A variable that is empty or only whitespace, in the
  environment or `.env`, gives the default, for every setting, scalar or JSON; a blank real variable still hides
  `.env`'s value. A platform that passes a declared but unset variable as `""` (Coolify,
  docker-compose) no longer stops the app (`DEBUG=`, `GRAPHQL_MAX_TOKENS=`, `ERROR_CODES=`). `bast.settings.env()`
  follows the same rule. An empty list is written `[]`. See
  [Upgrading](https://bast.readthedocs.io/en/latest/project/upgrading/).
- **An app's own address rules** (`Bast(email_policy=[...])`, 17tnw2bvm2w). A new address (Register, InviteMember,
  ChangeEmail) must pass the app's list of rules, each `rule(address) -> message | None`, sync or async. The default
  is `[DefaultAddress()]`, Bast's default rule, unchanged. `[]` keeps only the mail check, so `a@intranet` and
  `josé@example.com` are accepted; `[DefaultAddress(), my_rule]` refuses more. Bast always lower-cases first and
  applies the mail check after the sync rules (an async rule only gets a mailable address). Sync rules are answered in the same 422 as the other inputs; async rules
  run in the action once every input has passed. `check_new_email(address)` applies the policy in an app's own
  action. Login and password reset never apply it. See
  [Email addresses](https://bast.readthedocs.io/en/latest/features/auth/#email-addresses).
- **The sign-in protections check requires only what guards something served** (17tnw2bvm2x). Outside
  `APP_ENV=local` and `test`, `EMAIL_VERIFICATION` is required only while Bast's `register` is served,
  `LOGIN_LOCKOUT_ATTEMPTS` only while something of Bast's checks a password (`login`, `change_password`,
  `change_email`, `accept_invitation`, the views sign-in form), and `SESSION_MAX_AGE` only while `refresh` is
  served with `login` or `register`. An app that signs people in another way and switches those actions off no
  longer names them in `AUTH_PROTECTIONS_OFF` or turns on `mail` and `rate_limits` for them. The refusal names
  what each protection guards; an action that is or inherits a built-in (an override, a plain subclass) counts as
  that built-in served, an app's own action under a built-in's name does not. A protection that guards nothing served is not logged. See [In production: the sign-in
  protections](https://bast.readthedocs.io/en/latest/features/auth/#in-production-the-sign-in-protections).
- **OR in queries, and conditional and bulk updates** (`bast.Q`, `Query.update()`, 17tnw2bv7wd).
  `where(Q(a) | Q(b))` matches either filter, and `&` and parentheses group; the organization filter and the
  scopes still wrap it. `update(**values)` sets values on every row the query matches in one `UPDATE` and returns
  how many rows changed, so `where(id=x, completed_at=None).update(...)` is a compare-and-set. It writes only the
  rows `get()` returns. It keeps the save's rules (context, read-only, organization, references, `updated_at`,
  `updated_by`) and writes values unconverted. It refuses change-logged, append-only and realtime-subscribed
  models, values in a searchable model's search entry, and queries with `order_by` or `limit`. On a global
  model whose rows belong to an organization (`Membership`, `Invitation`), it needs the query to filter that
  organization column. See [Updating many rows at once](https://bast.readthedocs.io/en/latest/models/#updating-many-rows-at-once-update).
- **GraphQL enums from Python enums** (17tnw2bv7e7). An `Enum` of strings (a `StrEnum`, a `str` mixin or a plain
  `Enum` of strings) in an action's parameters, input classes or results is a GraphQL `enum` named after the class
  (or `bast.graphql_name`), its values the members' names: `role: ADMINISTRATOR` reaches the action as
  `Role.ADMINISTRATOR`, whose stored value is `"admin"`. An unknown value is `bad_request` before the action runs,
  naming the argument or variable and never the value. REST, MCP and the WebSocket still take and send the value.
  An `IntEnum` stays `JSON` and a `Literal` stays `String`; model fields cannot be enums yet. See
  [Enums](https://bast.readthedocs.io/en/latest/how-to/rest-and-graphql/#enums).
- **After-action hooks** (`Bast(after_actions=[AfterAction(work, ...)])`, `bast.AfterAction`, `bast.Finished`,
  17tnw2bv7e8). App work, `async def work(ctx, finished)`, that runs once a call through a door (REST, GraphQL, an
  MCP tool, the WebSocket, a page) has succeeded, been audited and given its connection back, in a writable context
  of its own as the call's actor and organization: so a read-only action can be followed by a write, such as a
  member's `last_active_at`. Mutating actions only unless `reads=True`; signed-in callers only unless
  `anonymous=True`; `every=timedelta(...)` runs it at most once per actor and organization per window, in each
  process. They run inline, all of a call's hooks within 5 seconds. Audited like a failed action's follow-up; a hook
  that raises is logged and the action's answer stands.
  Also read from `after_actions` in `config/app.py`. See [After-action
  hooks](https://bast.readthedocs.io/en/latest/actions/#after-action-hooks).
- **Extending sign-up** (17tnw2bv5tj): `Register` and `RegisterWithoutOrganizations` can be overridden with
  `override=True`, as `Login`, `InviteMember` and `AcceptInvitation` are. An override may declare `class
  Extra(ExtraInput)` (fields of the app's own, such as `accept_terms`, joining `register`'s input on every door) and
  two hooks: `new_account(ctx, user, extra)`, on the unsaved account after Bast's checks, and `created(scoped, user,
  organization, membership, extra)`, after Bast's writes, where `scoped` is a child context in the new organization
  acting as its owner (None, with no organization, for the user-only sign-up). Both run inside the action's
  transaction: any exception rolls the whole sign-up back and mails nothing. See [Extending
  sign-up](https://bast.readthedocs.io/en/latest/features/auth/#extending-sign-up).
- **`REGISTER_ORGANIZATION`** (17tnw2bv5tj): `required` (the default, unchanged) or `off`. With `organizations` on,
  `off` serves the user-only `RegisterWithoutOrganizations` as `register` (same path and GraphQL field): no
  `organization_name`, no organization created. See [Sign-up without an
  organization](https://bast.readthedocs.io/en/latest/features/auth/#sign-up-without-an-organization).
- **`bast.organizations.add_member(user_id, organization_id, role)`** (17tnw2bv7e9): the public way to add a member
  from app code, returning `(membership, added)`. A removed (soft-deleted) member comes back on the same row (same
  id and public id) with the new role, `active` and a new join date, as an accepted invitation and
  `panther users:grant --organization` already did; a live member is left unchanged. It checks no actor, role or
  liveness: the calling action does. A plain new `Membership(...).save()` for a user who has a row in the
  organization, removed or live, is now refused before anything is written, with one 422, the same for both
  (`This user already has a membership in this organization.`), instead of the unique-key refusal that ended the
  context. See [Adding a member from your
  code](https://bast.readthedocs.io/en/latest/features/organizations/#adding-a-member-from-your-code).
- **`APP_ENV` and the sign-in protections start-up check** (`AUTH_PROTECTIONS_OFF`, 17tnw2bv6un). `APP_ENV` says
  where the app runs (`local`, `test`, or anything else; unset, `production`). Outside `local` and `test`, start-up
  refuses an `auth` app whose `EMAIL_VERIFICATION` is `off`, whose `LOGIN_LOCKOUT_ATTEMPTS` is 0 or whose
  `SESSION_MAX_AGE` is unset, with one `ConfigurationError` naming each, unless `AUTH_PROTECTIONS_OFF` names that
  setting (logged at start-up). `panther new` writes `APP_ENV=local` into the local `.env`, and the testing plugin's
  `bast_settings` is `APP_ENV=test`. A breaking change for deployed `auth` apps: see the upgrade guide. See [In
  production: the sign-in
  protections](https://bast.readthedocs.io/en/latest/features/auth/#in-production-the-sign-in-protections).
- **One rate-limit counter shared by several actions** (`RateLimit(..., scope="onboarding")`, 17tnw2bv7wf). Limits
  with the same `scope` count together, whichever action they are on: two actions with
  `RateLimit("60/10minutes", by="ip", scope="onboarding")` allow 60 calls per address in all, not 60 each. It works
  on every door and store, from an action's own `rate_limits` or a `limits` entry (Bast's built-ins included), and
  each action keeps its own `doors`, `fail` and `refuse`. A refusal on a shared counter is audited once per action
  per period. Start-up refuses a scope whose limits differ in rate, burst or `by`, naming both actions; a scope in
  `default`; and a limit that `sign_in` and Bast's `login` share but that sits in a scope on only one of them (or in
  two different scopes), which would split their one budget. Limits without a scope count exactly as before. See
  [One budget for several actions](https://bast.readthedocs.io/en/latest/features/rate-limiting/#one-budget-for-several-actions).
- **A rate limit the action answers itself** (`RateLimit(..., refuse="pass")`, `ctx.rate_limited`,
  `bast.RateLimitResult`, 17tnw2btzf4). A call over such a limit still runs, with `ctx.rate_limited` holding the
  `retry_after` and the limit, so the action can return the problem in its payload (a `RATE_LIMITED` `UserError`)
  rather than the top-level `rate_limited` error; REST, GraphQL, MCP and the WebSocket answer it as the action's
  result. Nothing is charged; a `"raise"` limit over as well still refuses; a store outage under `fail="closed"` is
  still a `503`. It is logged and audited as a refusal, the audit entry's inputs `{"rate_limit": "passed"}`. Start-up
  refuses `"pass"` in `default`, on Bast's built-in actions and on `cached` actions. The default, `refuse="raise"`, is
  unchanged. See [Handling a limit in the
  action](https://bast.readthedocs.io/en/latest/features/rate-limiting/#handling-a-limit-in-the-action).
- **A configurable password policy** (`Bast(password_policy=[...])`, `bast.auth.check_new_password`, 17tnw2bv188).
  A list of rules every built-in password set checks (register, reset, change password, accepting an invitation as
  a new account), each a callable `rule(password, user) -> message | None`, sync or async. Built-ins port Django's:
  `MinimumLength`, `MaximumLength`, `UserAttributeSimilarity`, `CommonPassword` (with Django's list of 19,640
  common passwords, BSD-3, shipped in `bast/auth/`) and `NumericPassword`. The default is `[MinimumLength(12)]`,
  today's rule. See [Password policy](https://bast.readthedocs.io/en/latest/features/auth/#password-policy).
- **`bast.validation.clean_email`** (17tnw2bv188): Django 6.1's `validate_email` rule on the stripped, lower-cased
  address, returning `(email, problems)`, with one departure: the local part must be ASCII once lower-cased.

- **A credential step can treat a refused credential as anonymous** (`refusal_is_anonymous = True` on the step,
  17tnw2bv187). Its `Unauthenticated` (`CredentialExpired` and the app's own codes included) no longer ends the
  request: the caller is anonymous, public actions run, and a policy that refuses anonymous answers the kept refusal
  (its code, message and 401) in place of `forbidden`, as does an organization header. The audit log records it as
  before. `ctx.credential_refusal` and `bast.auth.credential_refusal()` read it (`Actor.credential_refusal`). It
  works on every door; a signed-in WebSocket still closes 4440/4441 at the re-check. Steps without the flag are
  unchanged. See [A refused credential as anonymous](https://bast.readthedocs.io/en/latest/features/auth/#a-refused-credential-as-anonymous).
- **Sign-in lockout** (`LOGIN_LOCKOUT_ATTEMPTS`, `LOGIN_LOCKOUT_WINDOW`, `LOGIN_LOCKOUT_DURATION`, `LOGIN_LOCKOUT_BY`,
  `bast.auth.LoginLocked`, `bast.auth.check_password`, 17tnw2bux88). With `rate_limits`, an email is locked out after
  that many password attempts in the window, counted before the password is checked and for unknown addresses alike,
  under HMAC keys in the rate-limit store. A locked caller gets `429 login_locked` with `Retry-After`. By default the
  email is counted per client address, with an email-only ceiling of four times the attempts; `email` counts it
  alone. `login`, the cookie sign-in, `accept_invitation`'s password proof, `change_password`, `change_email` and
  `check_password` all count; a success forgets the count; `reset_password` lifts the email-wide lock and the one at its own address; a store outage refuses
  password checks. Off by default.
- **Remember me and sign-in caps** (`login(remember=...)`, `SESSION_MAX_AGE`, `REMEMBER_SESSION_MAX_AGE`,
  `RefreshToken.session_expires_at` and `credential`, 17tnw2bux88). A sign-in can be capped as a whole: each rotated
  refresh token expires no later than the sign-in's end, which rotation never moves. `login(remember=true)` falls back to `SESSION_MAX_AGE` when
  `REMEMBER_SESSION_MAX_AGE` is unset, so remember never lifts a cap. The cookie sign-in's "Keep me
  signed in" box gives a persistent cookie and a session of `REMEMBER_SESSION_MAX_AGE` (`BrowserSession.remembered`),
  exempt from the idle timeout; a password change or an organization switch keeps it remembered and keeps its expiry.
  Both caps are unset by default.
- **The change log** (`bast.ChangeLogged`, `bast.ChangeEntry`, `bast.record_event`, the `audit` feature,
  17tnw2bu95x). A model that inherits `ChangeLogged` gets one append-only entry in `bast_changes` for every row it
  creates, changes or deletes: `created`, `updated`, `deleted`, `soft_deleted` or `restored`, with only the columns
  that changed, hidden fields and secret-named keys masked after the diff. Entries are written in the change's own
  transaction, so a rolled-back change, a failed action or a soft delete's rolled-back hook leaves none. Each names
  the context's actor, the door, the caller's address and its `User-Agent`; a tenant row's entry carries its
  organization and a global row's none. `record_event()` records a business event in the caller's transaction, in
  the context's organization only; `ChangeEntry.for_record()` shows an organization only its own entries and those
  of none. Bast refuses to change or delete an entry, or to save one built by hand, and triggers refuse a raw
  `UPDATE` or `DELETE` on every database. A value longer than 10,000 characters is cut, and says so. Raw
  SQL, bulk statements and `on_delete` actions are not captured. See
  [Record changes in the change log](https://bast.readthedocs.io/en/latest/how-to/change-log/).
- **`ctx.user_agent`** (17tnw2bu95x): the caller's `User-Agent` header on every door (REST, GraphQL, MCP, the
  WebSocket handshake and pages), cut to 256 characters; `None` for a job, a script and an internal call, and for a
  missing or empty header. A child context and a failed action's follow-ups see the request's.
- **Soft delete and `DELETE_MODE`** (`bast.SoftDelete`, `DELETE_MODE`, 17tnw2bu95x). A
  model that inherits `SoftDelete` gets an `is_deleted` column, and every scoped read hides its deleted rows: `get`,
  `find`, lists, `count`, `aggregate`, `paginate`, public-id lookups, has-many, search, realtime and every door.
  `with_deleted()`, `only_deleted()` and `alive()` opt back in. A belongs-to to a deleted parent loads `None`.
  `soft_delete()`, `restore()` and `force_delete()` do what they say, send `deleted` or `created` to realtime, and
  repeating the first two does nothing. `delete()`, and so the delete every door generates, follows `DELETE_MODE`:
  `hard`, the default (`bast.settings.DEFAULT_DELETE_MODE`), removes the row, so existing apps keep today's
  behaviour; `soft` makes plain deletes soft on opted-in models. A model without the mixin always hard-deletes. A
  plain `unique` value stays taken after a soft delete; a partial unique `Index` frees it on PostgreSQL, SQLite and
  SQL Server, and on MySQL and MariaDB a value held by a deleted row can never be reused.
  See
  [Soft delete and stamps](https://bast.readthedocs.io/en/latest/how-to/soft-delete-and-stamps/).
- **Stamps: `CreatedBy` and `UserStamps`** (`bast.CreatedBy`, `bast.UserStamps`, also in `bast.auth`,
  17tnw2bu95x). `CreatedBy` adds `created_by` and `UserStamps` adds `created_by` and `updated_by`: nullable
  belongs-to fields to the built-in `User` with `on_delete="set_null"`, on global and tenant models alike. A new
  row's unset stamps take the acting user, and a save that changes a row moves `updated_by`, a soft delete and a
  restore included. Only a user is recorded: NULL means the last change came from a system-queued job, an API key
  or the system, and the audit log records which; a job a user queued runs as that user and stamps them. App code may set either stamp and keeps its value; no door takes one, so a
  client that sends one gets the unknown-field answer. Output shows `created_by_id` and `updated_by_id`.
  Hard-deleting the user sets them to NULL; soft-deleting it leaves them. A stamp overridden with another shape is
  a `ConfigurationError`. See
  [Stamps](https://bast.readthedocs.io/en/latest/how-to/soft-delete-and-stamps/#stamps).
- **The built-in `User`, `Organization` and `Membership` are soft-deletable** (17tnw2bu95x). Each gains
  `is_deleted`, so every app must run one migration (see the upgrade guide). They follow `DELETE_MODE`, which is
  `hard` by default, so plain deletes and `remove_member` stay hard unless the app sets `DELETE_MODE=soft`.
  A soft-deleted user is refused everywhere an inactive one is, with the same answer (but a reset token it holds is
  spent), and loses its sessions, refresh tokens, resets, verification links, MCP tokens and the unaccepted
  invitations it sent at once, which a restore does not bring back; its email address stays taken until
  `force_delete()`. A soft-deleted organization is refused on every door, its realtime
  connections close, its invitations are refused, its scheduled and queued jobs are skipped or denied, and a
  notification sent in it writes and sends nothing; its API keys are refused while it is deleted and come back
  with it. A soft-deleted membership loses access at the next request and cancels its invitations as
  `remove_member` does, and re-adding the member restores the row with the new role. Neither a soft-deleted nor
  an inactive user counts as the owner an organization must keep, so `remove_member` refuses to remove the last owner
  whose account can sign in. See
  [The built-in models](https://bast.readthedocs.io/en/latest/how-to/soft-delete-and-stamps/#the-built-in-models).
- **Invitation delivery, resend, cancel and list** (17tnw2bux87). Each invitation records how its mail went
  (`delivery_status`: `held`, `queued`, `sent` or `failed`, with `delivery_failure`), from the mail's receipt. New
  organization actions `list_invitations` (`members.manage`), `resend_invitation` and `cancel_invitation`
  (`members.invite`), switchable with `organization_actions`. `InviteMember` overrides gain the hooks `hold`,
  `before_delivery`, `credentials`, `message` and `delivered`; `hold` keeps an invitation back until
  `release_invitations(ctx)`, which delivers each held invitation of the organization after the commit, one
  transaction (with `jobs`, one `invitations.deliver` job) each. A delivery hook may raise `DeliveryRefused(reason)`.
  Mail caps with `rate_limits`: `INVITATION_MAILS_PER_ADDRESS_PER_DAY` (default 5, per organization and address) and
  `INVITATION_MAILS_PER_ORGANIZATION_PER_DAY` (default 0, none); over one, `invitation_mail_limit`.
  New settings `INVITATION_LIFETIME`, `INVITATION_EXPIRY_STARTS`, `INVITATION_RESEND_COOLDOWN` and
  `INVITATION_RECEIPT_TIMEOUT`. New public names: `bast.organizations.Credentials`, `DeliveryRefused`,
  `DeliveryStatus`, `InvitationMail`, `ListInvitations`, `ResendInvitation`, `CancelInvitation` and
  `release_invitations`. `INVITATION_TTL` stays exported, deprecated: use the `INVITATION_LIFETIME` setting.
- **Mail receipts** (`bast.mail.send(receipt=...)`, `bast.mail.receipts`, 17tnw2bux87). A receipt names a function
  registered with `register_receipt(kind, handler)`, which runs once the mail's fate is final, in a context of its
  own as the system actor: after the commit with the memory and console transports, when the background send
  finishes without `jobs`, and when the runner acks or parks the `mail.send` job with them. Jobs gain
  `Job.optional_inputs` (inputs left out of the envelope when `None`) and `Job.settled(inputs, succeeded)`, called
  once a job's fate is final. Invitation mail always carries a receipt, which a worker on the old code refuses:
  upgrade workers before, or with, the processes that send invitations.
- **Extendable invitation and sign-in flows** (`override=True`, 17tnw2bux84). An app subclasses `InviteMember`,
  `AcceptInvitation` or `Login` with `override=True`; the subclass is served in the built-in's place, under its name,
  path, policy and switch, and Bast's own `handle` calls the hooks it overrides: `InviteMember.check` and `created`;
  `AcceptInvitation.check`, `new_account` and `accepted` (with a child context in the invitation's organization, and
  the audit entry recording that organization); `Login.credentials`, `confirm` and `admit`, with exactly one argon2
  verify and one invalid-credentials answer whatever the hooks do. The cookie sign-in runs the `Login` hooks too. An
  override may declare `class Extra(ExtraInput)`, whose fields join the action's input and reach every hook. Sealed
  parts (`handle`, the spec attributes, the instance machinery, every `__bast_*__` name, a metaclass) are refused
  across the whole class hierarchy when the class is made, so a mixin cannot replace one either. New public names:
  `bast.ExtraInput`, `bast.auth.LoginCredential`, `bast.organizations.InvitationDraft` and `invitation_rows`.

- **Your own fields on User, Organization and Membership** (`Bast(model_extensions=...)`, 17tnw2bu3a4). An app
  attaches abstract models (`class AccountFields(Model, abstract=True)`) to Bast's `User`, `Organization` and
  `Membership`, one or a tuple per model: `Bast(model_extensions={User: AccountFields})`. Their fields and
  belongs-tos become columns of the model's own table, after its own fields, and `panther migration:create` adds
  them. There is no `config/app.py` setting. Each field must be nullable or have a default, because Bast creates
  these rows itself; a belongs-to must be nullable, may not point at a model of one organization (a tenant model, or
  a global one with an `organization_id`, such as `Membership`, `ApiKey` or `Invitation`), and may not use
  `on_delete="cascade"`. An extension adds new names only, its `Meta` may set only `indexes` and `checks`, a check
  may name only extension fields (not the model's own columns), and it cannot declare `organization_id`: each of
  these is a `ConfigurationError` at start-up, as is a key that is not one of the three models, a value that is not
  an abstract model, or an app without `database` (or without `auth`, for `User`, or `organizations`, for
  `Organization` and `Membership`). `panther organizations:backfill` writes each `NOT NULL` extension field's
  constant default into the organization and memberships it inserts, and refuses a default it cannot write as a
  constant. `panther migration:create` warns when a revision adds a `NOT NULL` column with no database default to
  an existing table.
  A `NOT NULL` field whose default is a constant `bool`, `int`, `str` with `max_length`, `Literal` or `str`/`int` enum
  member also gets it as the column's database default, so the migration fills existing rows; other defaults need a
  data step in the migration when the table has rows. The fields are read like any field: as attributes
  (`cast(AccountFields, user).is_test` for pyright), in `User.query().where(is_test=True)`, and in an app action's
  output on REST, GraphQL and MCP, `hidden=True` respected. Bast's own outputs (`list_members`, the tokens of
  `register`, the API-key listings) keep their shape. `client.users.create(..., is_test=True)` and
  `client.orgs.create(name, **fields)` take extension fields, and a factory's defaults may name them (a `User`,
  `Organization` or `Membership` factory's defaults are now checked at its first build, not when it is declared). Loading them with the caller comes in a later
  release. Many-to-many is a tenant sibling model with a unique pair. See
  [Adding fields to Bast's own models](https://bast.readthedocs.io/en/latest/models/#adding-fields-to-basts-own-models).
- **Your own fields on Invitation** (17tnw2bux86). `Invitation` is a fourth `model_extensions` key, needing the
  `organizations` feature, under the same rules as the other three: `Bast(model_extensions={Invitation:
  InvitationFields})`. `invite_member` saves each invitation with the fields' defaults and answers what it did
  before; an app action that returns an `Invitation` shows them on every door, `hidden=True` respected. An
  `Invitation` factory's defaults may name them. To link an invitation to many records, declare a tenant sibling
  model (`invitation: Invitation`, `warehouse: Warehouse`, a unique pair). The heading of the docs section is now
  [Adding fields to Bast's own models](https://bast.readthedocs.io/en/latest/models/#adding-fields-to-basts-own-models).
- **Money in minor units, and input checks that return problems** (`bast.money`, `bast.validation`, 17tnw2bu95x).
  `to_minor` turns a `Decimal` or `int` amount into a whole number of the currency's smallest unit (`Decimal("12.34")`
  USD is 1234, 500 JPY is 500) and `from_minor` turns it back into a `Decimal` with the currency's decimal places.
  `to_minor` never rounds: more decimal places than the currency has, a non-finite amount, or one beyond
  `MINOR_UNITS_MAX` (a signed 64-bit column) is a `ValueError`, and a float, str or bool is a `TypeError`.
  `ISO_4217` is a read-only table of `Currency` objects (code, name, minor units) holding ISO 4217 List One
  published 2026-09-17: the active codes that have a minor unit, funds codes included, and not the withdrawn ones.
  `currency()` looks a code up, and you can pass your own `Currency` anywhere a code goes. `Currencies` holds the
  currencies an app supports, a fallback and a default per country (each a code or a `Currency`), raises
  `ConfigurationError` for a mistake in that setting, and has `clean`, which returns an `INVALID_INPUT` problem for
  a code that is not supported.
  `clean_text` strips a required single-line value, normalises it to NFC, and refuses one that is empty, too long
  (counted in NFC), or holds a character that is invisible or reorders the text: control characters, lone
  surrogates, line and paragraph separators, every format character except ZWNJ and ZWJ (direction controls and
  marks, zero-width spaces, the BOM, soft hyphens, tags, so the England, Scotland and Wales flags too),
  private-use and unassigned code points, Hangul fillers, the combining grapheme joiner, U+17B4, U+17B5 and the
  blank Braille pattern, or no letter or digit. A character newer than the running Python's Unicode database
  counts as unassigned and is refused. Look-alike letters from other scripts, variation selectors and stacked
  combining marks are not caught.
  `clean_amount` reads an amount a client sent as a string (`"12.50"`) into minor units exactly, and returns an
  `INVALID_INPUT` problem, never echoing the input, for anything but plain ASCII decimal text, too many decimal
  places, an amount beyond `MINOR_UNITS_MAX`, or a negative amount unless allowed; a client sends amounts as
  strings, because a JSON number is read through a float in an action that takes no `Decimal`. `clean_phone_number(raw, field=...)` returns the number in E.164 form,
  or an `INVALID_PHONE_NUMBER` problem on `field`; only whitespace, `-`, `.` and round brackets are removed. Each returns
  `(value, problems)` for an action to answer as `user_errors`. See
  [Store and check money](https://bast.readthedocs.io/en/latest/how-to/money/) and
  [Checking text and phone numbers](https://bast.readthedocs.io/en/latest/tutorial/validation-and-errors/#checking-text-and-phone-numbers).
- **The client's address behind trusted proxies** (17tnw2bu79a). `ctx.client_address` gives an action the caller's
  address after `TRUSTED_PROXIES`: the peer, or behind a trusted proxy the client it forwarded. `ActionCall.client_address`
  gives action middleware the same value (`ActionCall.client` stays the peer), and
  `bast.middleware.client_address(request)` gives request middleware. A policy does not see it (it gets the actor and
  the record only): allow or deny by address in action middleware, raising `PolicyDenied`. A new setting,
  `TRUSTED_PROXY_HEADER`, picks the one header the proxies write: `x-forwarded-for` (the default) or `forwarded`
  ([RFC 7239](https://www.rfc-editor.org/rfc/rfc7239)), in any case; only that header is read. A `Forwarded` line is
  read right to left and quoted strings are understood, so a proxy's quoted `host="a,b"` stays in its element;
  only `for` is read, and the proxy must quote every value or write `for` only. An address value over 64
  characters is malformed and ends the walk, and at most 32 entries are examined. A peer that is not an IP is kept
  as it is (a test client's `testclient`) unless it is empty, over 45 characters or holds a character that is not
  printable: then the address is `None`. It is `None` with no network caller: jobs (even one a request queued), `bast.context()` blocks, system
  actors and reports. REST, GraphQL over HTTP, MCP, the realtime WebSocket and pages all give the same value, a
  failing action's follow-ups get the request's, and the rate limiter counts it. With `audit` on, every entry
  records it in a new nullable column, `bast_audit_entries.client_address` (45 characters), the rate limiter's
  `RateLimited` entry included: a migration is needed (see the upgrade guide), and the address is personal data.
  `AuditRecord` gains `client_address`, defaulted to `None`. `ActionCall` and the limiter's call leave `client`
  and `client_address` out of `repr`, and `AuditRecord` leaves out `client_address`.
- **`on_delete` on a belongs-to** (17tnw2bu798). `field(on_delete="set_null" | "cascade" | "restrict")` says what
  deleting the target does to the rows that point at it: null their reference and keep them, delete them (and on
  down), or refuse. Without it nothing changes. `set_null` on a relation that is not optional is a
  `ConfigurationError` at start-up. PostgreSQL, MySQL and MariaDB run the action through the foreign key's
  `ON DELETE` clause; on SQLite (whose foreign keys Bast leaves off) and SQL Server (whose key stays
  `NO ACTION`) Bast runs it in the delete's flush, so the result is the same through every door. On SQL Server no
  foreign key keeps an `ON DELETE` clause, the app's own included: a cascade you write by hand is `NO ACTION`
  there, and every revision replays on a fresh database whatever the models declare today. `migration:create`
  writes the clause, and a change to it re-creates the key. The rows the action changes get no audit entry,
  realtime event or search-index update; the cache tags of their models are invalidated. A tenant model's
  `cascade` to a global model is a `ConfigurationError` with `organizations` on: it would delete other
  organizations' rows. See
  [When the target is deleted](https://bast.readthedocs.io/en/latest/models/#when-the-target-is-deleted-on_delete).
- **`save()` raises `NotFound` when a row it writes is gone** (17tnw2bu798), for example a child an `on_delete`
  cascade deleted after it was loaded, or a row another transaction deleted. It used to raise SQLAlchemy's
  `StaleDataError` (500).
- **Turning Bast's built-in auth actions off** (`auth_actions` in `config/app.py`, or `Bast(auth_actions=...)`,
  17tnw2btzf1). An app with its own sign-in rules serves its own `login`, `register`, `logout`,
  `request_password_reset` and the rest under the same names: `True` (the default) serves Bast's, `False` serves
  none, and a dict of names to `True` or `False` turns the names set to `False` off. A turned-off action is gone
  from REST, GraphQL, MCP, realtime and the test client; users, sessions, API keys and token verification stay.
  An app action may now take a built-in's name (it was refused when imported), and is served once Bast's is off;
  while both would be served, start-up refuses with a message naming `auth_actions`. Start-up also refuses an
  unknown name or value, `auth_actions` without `auth`, `login` off with nothing else to sign anyone in, and a
  link in Bast's mail (password reset, email verification) that would point at an action the app does not serve.
  An app action under a built-in's name keeps that name's built-in rate limits, and `sign_in` shares counters
  with Bast's `login` only. `Bast.auth_actions_off` lists the names turned off. See
  [turning built-in actions off](https://bast.readthedocs.io/en/latest/features/auth/#turning-built-in-actions-off).
- **Turning Bast's built-in organization actions off** (`organization_actions` in `config/app.py`, or
  `Bast(organization_actions=...)`, 17tnw2bujpn). An app with its own invitation flow serves its own
  `invite_member`, `accept_invitation`, `list_members`, `remove_member`, `suspend_member` and `reinstate_member`
  under the same names: `True` (the default) serves Bast's, `False` serves none, and a dict of names to `True` or
  `False` turns the names set to `False` off. It is separate from `auth_actions`: `auth_actions=False` does not
  turn organization actions off. A turned-off action is gone from REST, GraphQL, MCP, realtime and the test client;
  an app action may take its name and is served once Bast's is off, and while both would be served start-up refuses
  with a message naming `organization_actions`. Start-up also refuses an unknown name or value,
  `organization_actions` without the `organizations` feature, and `accept_invitation` off while Bast's
  `invite_member` stays on with no `accept_invitation` of the app's own, since the invitation mail carries a token
  nothing could accept, and logs a warning for `invite_member` off with Bast's `accept_invitation` still on. To drop
  Bast's invitation flow, turn both off. The `Invitation` model, the `invitations` table and its migration stay whatever the switch
  says. `Bast.organization_actions_off` lists the names turned off. See
  [turning built-in actions off](https://bast.readthedocs.io/en/latest/features/organizations/#turning-built-in-actions-off).
- **User errors returned in a result** (`bast.ErrorCodes`, `bast.Problem`, `bast.UserError`, `bast.user_errors`,
  17tnw2bu95w). An action returns the problems a person can fix in a form, field by field, inside its typed
  result: `errors=user_errors([Problem(ErrorCode.SKU_TAKEN, "That SKU is already used", field="sku")])`. Codes
  are UPPER_CASE and come from a subclass of `bast.ErrorCodes`, which holds the four codes Bast itself uses
  (`INVALID_INPUT`, `INVALID_EMAIL`, `INVALID_PHONE_NUMBER` and `RATE_LIMITED`) and adds the app's own (`class ErrorCode(bast.ErrorCodes): SKU_TAKEN =
  "SKU_TAKEN"`). A class body is checked at import: a lowercase name, a value that is not the name, an
  inherited code given another value, an annotation without a value and a public function are a
  `ConfigurationError`. A `Problem` with a code no class declares is a `ConfigurationError`, and a `UserError`
  with one is refused by every builder Bast offers (the constructor, `from_problem`, `user_errors`,
  `model_construct`, `model_copy` and `copy`), so a typo is
  `internal_error` and never sent. GraphQL has `UserError { code: String! field: String message: String!
  retryAfterSeconds: Int }`; REST, MCP and the WebSocket send the same four fields, snake_case. The action
  succeeds, its transaction commits and it is audited as succeeded. These codes are never renamed by
  `ERROR_CODES`, which renames Bast's request-level codes only. See
  [Two kinds of error](https://bast.readthedocs.io/en/latest/reference/errors/#two-kinds-of-error-raise-or-return).
- **Typed results** (17tnw2btzex). A Pydantic model, dataclass or `TypedDict` in an action's return annotation is a
  named GraphQL object type (`CreateWarehousePayload { warehouse: Warehouse errors: [UserError!]! }`), so a
  client selects into it. A field is non-null unless its type is optional or the key `NotRequired`; a Bast
  model inside it keeps its output fields and its relations run the caller's policies. `bast.graphql_name`
  renames the type. REST, MCP and the WebSocket send the declared fields only, MCP declares an `outputSchema`
  and sends `structuredContent` for a tool that returns one object class, and a value that does not match its
  declared type is refused as `internal_error` on every door. A class with a custom serializer, a union of
  classes and a dataclass or `TypedDict` that renames fields by an alias stay `JSON`. The built-in
  `notifications`, `notificationsUnreadCount`, `markNotificationRead`, `markAllNotificationsRead` and
  `jobStatus` are object types now, so a query needs a sub-selection (see the upgrade guide). A naive
  `datetime` inside a typed result is now sent as UTC with `Z` on every door, as in a plain `dict` result
  (a Pydantic model or dataclass result sent it without an offset before). A result class with a serializer
  that runs only in JSON mode (`when_used="json"` or `"json-unless-none"`) or a `ser_json_*` setting is
  refused when the app starts, with a `ConfigurationError` naming the action and the class. Both are
  breaking: see the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md#typed-results-are-graphql-object-types-and-every-door-sends-the-declared-shape). See
  [typed results](https://bast.readthedocs.io/en/latest/how-to/rest-and-graphql/#typed-results-payloads-value-objects-and-read-models).
- **Abstract models** (17tnw2bu3a8). `class Base(Model, abstract=True)` shares fields, relations and `Meta`
  defaults: each concrete subclass is its own table with every inherited column. `Meta` options are
  inherited one by one (nearest wins), `indexes` and `checks` add up, and `table` and `plural` stay per
  model. A plain mixin that declares fields is refused rather than dropped. See
  [Sharing fields](https://bast.readthedocs.io/en/latest/models/#sharing-fields-abstract-models).
- **Turning a door off** (`doors = ["graphql"]` in `config/app.py`, or `Bast(doors=[...])`, 17tnw2bu3ab). An app
  whose clients use one door serves only that one: with REST off nothing is mounted under `/api` (every
  `/api/...` path is a plain `404`), and with GraphQL off neither `POST /graphql` nor the subscriptions
  WebSocket is served (nor any GraphQL subscription message queued). A page with path parameters never catches a
  door turned off. The actions still run on the doors left on, and on MCP and the WebSocket door with
  their features; `/health` is always served. The cross-site guard and `Middleware(doors=...)` follow the
  doors served (`Bast.doors`, `Bast.served_doors`). Start-up refuses a door name it does not know, a door a
  feature controls, `health`, a `Middleware` scoped to a door turned off, and a rate limit that could only
  count on doors turned off. `TestClient.call` goes through GraphQL when an app has no REST door. Leaving
  `doors` out serves both, as before. See
  [turning a door off](https://bast.readthedocs.io/en/latest/architecture/doors/#turning-a-door-off).
- **Indexes, checks and triggers in `Meta`** (17tnw2bu3a6). `Meta.indexes = [Index(...)]` declares composite,
  unique, partial (`where=`, any predicate) and `lower()` (`Lower("name")`) indexes, with `organization_id`
  first on a tenant model; `Meta.checks = [Check(sql, name=...)]` declares CHECK constraints;
  `Meta.triggers = [Trigger(name, create=..., drop=...)]` declares triggers (an append-only ledger, say);
  `Meta.external` names objects a migration made by hand. `migration:create` writes what the database
  lacks, by name, once: a second run with no model change finds nothing, and it never drops a trigger or an
  `external` name. No `env.py` change is needed. SQL can be written per database; a form a database
  cannot have (a partial unique index on MySQL and MariaDB, `Lower` on MariaDB and SQL Server) is refused
  with the reason. See [Indexes, checks and triggers](https://bast.readthedocs.io/en/latest/features/database/#indexes-checks-and-triggers).
- **Your own credentials** (`Bast(credential_steps=[...])`, 17tnw2btzf0). An app with sign-in tokens of its
  own (opaque session tokens in its own table, an expiry per sign-in, a sign-out that ends one session)
  gives Bast `bast.auth.CredentialStep`s. Each answers a `bast.auth.Credential` (a user id, the user's
  session generation when it was issued, and the credential's id), None, or refuses with `Unauthenticated` or
  an error subclass with the app's own code (`SESSION_EXPIRED`, say). Bast still checks the account and its
  session generation (so signing out everywhere ends the app's sessions too) and, with `organizations`, the
  membership and its role, so a step cannot skip a policy or tenancy. REST, GraphQL, the MCP tool door and the realtime
  WebSocket run the same steps; jobs queued by the user run as that user. Actions read the credential's id
  as `ctx.credential_id` (`Context.credential_id`). Bast's own access tokens and API keys stay the default,
  and run beside the app's steps only when the list ends with `BUILTIN_CREDENTIALS`. See
  [your own credentials](https://bast.readthedocs.io/en/latest/features/auth/#your-own-credentials).
- **The organization from an action argument.** `organization_argument = "organization_id"` on an action
  (or an abstract base, for every tenant action of an app) takes the organization from that input field
  instead of the `X-Organization` header, on every door. The caller steps check it as they check the
  header (membership, role, an API key's own organization), a header that disagrees is refused, and an
  unknown organization and a non-member get the same `404 organization_not_found` "Organization not found".
  GraphQL types the argument `Int`, so through GraphQL it holds ids up to 2,147,483,647 only.
- **`ORGANIZATION_REFUSAL=not_found`** gives header callers that same `404` instead of `403` "You are not
  a member of this organization". The default, `forbidden`, keeps the header's `403`; only an
  organization argument always answers not-found.
- A job that takes its organization from an argument must name the organization it is queued in
  (`OrganizationNotFound` at `dispatch` otherwise).
- **Public ids** (`public_ids = "uid"` for the app, or `Meta.public_id` per model, 17tnw2btz6e). Clients
  name records by a UUID (or a unique slug) instead of the integer primary key, which stays the key for
  foreign keys, joins and indexes. `id` in every answer is the public id, and the REST path, record
  parameters (`order_id`), relation inputs and filters, GraphQL `id` arguments, MCP tool arguments, record
  channels and GraphQL subscriptions all take it; an integer names nothing. The `X-Organization` header, an
  organization argument and the WebSocket handshakes take the organization's public id. Ids are resolved in
  the caller's organization, so an unknown id and another tenant's get the same `404`. List cursors are
  sealed (AES-GCM, from `APP_KEY`) so they hold no primary key. `Model.find_by_public_id(_or_fail)` look a
  record up in code. Bast's own actions (API keys, roles, invitations, members, notifications, personal MCP
  tokens) answer and take public ids too, and search filters and facets on a belongs-to use the target's.
  A new architecture rule (`tests/architecture/test_public_ids.py`) keeps id parsing,
  record lookups and output building in one module each, finds a primary key put into a built-in action's
  answer or typed as its input or output, and walks every door, built-in action and search with public ids
  on. See
  [public ids](https://bast.readthedocs.io/en/latest/models/#public-ids).
- **`UUID` fields** (`uuid.UUID`): native `uuid` on PostgreSQL, a 36-character string elsewhere. A callable
  `default=` (`default=uuid4`) is called for each row.
- **Membership status** (17tnw2btzun). `Membership.status` is `active` or `suspended`
  (`bast.organizations.MembershipStatus`; any other value is refused too), and only an active membership
  lets a member act. A suspended member gets exactly a non-member's answer on every door (REST, GraphQL, MCP
  with access or personal tokens, the WebSockets, pages, a queued job's next attempt), through the header and
  an organization argument alike, from the same single query, so the status cannot be probed.
  `POST /api/auth/members/suspend` and `POST /api/auth/members/reinstate` (owners and admins; an owner cannot
  be suspended) raise `member.suspended` and `member.reinstated`. Suspending cancels the unaccepted
  invitations the member sent there and closes their open connections in the organization at once (`4442`).
  The last-owner rule counts only active owners. `list_members` returns each member's `status`. **Needs a
  migration**: see the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Your own membership check**, `Bast(membership_check=...)`: an `async def check(user_id,
  organization_id, role) -> bool` asked about every active membership a caller acts through, wherever
  Bast resolves one. Only `True` lets the member act; a refusal is a non-member's answer, and an exception is
  a `500`, never a pass. See
  [your own membership check](https://bast.readthedocs.io/en/latest/features/organizations/#your-own-membership-check).

- **Error codes of your own, and `ERROR_CODES`.** A policy refuses with its own code by raising a
  `PolicyDenied` subclass (`code = "EMAIL_NOT_VERIFIED"`): every door sends it as it is, the call is audited
  as denied, a job is parked denied and a subscription push is not delivered. The `ERROR_CODES` setting (a
  JSON object) maps each of Bast's own codes (`bast.errors.BAST_ERROR_CODES`) to the code clients see, once,
  where each door writes it. Statuses, messages and audit entries do not change. New
  `bast.errors.CredentialExpired` (401, `session_expired`) for an expired access token, an expired personal
  MCP token and an expired session of an app's own credential step; a realtime connection whose re-check
  is refused with it closes `4440` ("Token expired"), not `4441`. See
  [Errors](https://bast.readthedocs.io/en/latest/reference/errors/#your-own-codes).
- **Numeric API types: `BigInt`, `Int32` and `AsString`** (`bast.types`, 17tnw2bujnp). `bast.BigInt` is a
  Python `int` from -2^63 to 2^63 - 1 that every door sends as a string of base-10 digits, because a JSON number
  loses integers past 2^53. It takes a JSON integer or a string of digits, refuses anything else without
  repeating the value, is the new GraphQL `BigInt` scalar, and has the JSON Schema `{"type": "string",
  "format": "int64", "pattern": "^-?[0-9]+$"}`. `Annotated[int, Int32]` accepts GraphQL's 32-bit `Int` for a
  field, and refuses a value outside 32 bits sent through any door or job, or passed to an action
  (`validation_error`; GraphQL's `Int` answers `bad_request`). A value the app saves itself in code is not
  checked. And `Annotated[Decimal, AsString]` shows a `Decimal` as a GraphQL `String`, the one explicit
  conversion. `api_marker` reads the marker of an annotation and `parse_bigint` reads a `BigInt`. They work on
  model fields, action parameters and results; no column changes. `AsString` on any type but `Decimal`, and a
  marker beside other `Annotated` metadata on a model field, are a `ConfigurationError`. `Int32` and `AsString` are provisional names.
  See [Numbers](https://bast.readthedocs.io/en/latest/models/#numbers-bigint-int32-and-asstring).
- **A start-up warning for model `int` fields GraphQL shows as `Int`** (17tnw2bujnp). With the GraphQL door on,
  each model field declared plain `int` (a 64-bit column) logs one warning on `bast.graphql`, once per process,
  naming `Model.field` and the fix: `BigInt`, or `Int32` to accept the limit. Keys, hidden fields and `BigInt` or
  `Int32` fields are not named. Keys of a model without a public id stay `Int` (a follow-up, 17tnw2bujnw).

### Changed

- **Breaking: the built-in actions answer typed results, so GraphQL clients select their fields** (17tnw2bx555):
  `login(...) { accessToken refreshToken }`. The auth, API key, invitation, member and MCP token actions and `setAiLimit` answered the
  `JSON` scalar with snake_case keys; a query on one now needs a selection, and its keys are camelCase. An app class with the name of
  one of the new types is a clash at start: rename it with `bast.graphql_name`. REST, MCP and WebSocket answers keep their keys and
  values; an MCP tool that subclasses one also declares an output schema. See
  [what the built-in actions answer](https://bast.readthedocs.io/en/latest/how-to/rest-and-graphql/#what-the-built-in-actions-answer) and the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Breaking: `JOB_VISIBILITY_MARGIN` must be at least 20** (17tnw2bwgrd), where it was 10. The default stays 30. A job
  past its time limit may now wait 5 seconds for its commit, and 5 more for its audit entry and event handlers. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **The audit log has a fourth outcome, `unknown`** (17tnw2bwgrd): the call was cancelled while it was being committed, and
  the database did not say within 5 seconds whether it saved the change. `AuditEntry.outcome` and
  `assert_audited(outcome=...)` take it. A job is retried after it, so make jobs safe to run twice. See
  [cancelled during the commit](https://bast.readthedocs.io/en/latest/features/database/#cancelled-during-the-commit).
- **Breaking: the organization of a generated row is set from the call** (17tnw2bwxpk), for a global model whose rows belong
  to an organization too. Its organization column is no longer an input of the generated `create` and `update`, nor of
  `Model.input_model()`, and a `create` that names no organization answers `organization_required`. Tenant models do not
  change. See the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Breaking: `paginate()` refuses to sort by a `hidden` field** (17tnw2bwhac), `is_deleted` included, with
  `ConfigurationError`: a cursor holds the values a page is sorted by. `get()`, `first()` and `page()` still sort by one. See
  the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Breaking: `InvitationDraft.resend_of` is now `invitation_id`** (17tnw2bwm45). It names the invitation being resent or, new,
  edited. See the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Breaking: a call that needs an organization and names none is refused** (17tnw2bwj59). With `organizations` on, a
  signed-in call through REST, GraphQL, MCP, the WebSocket or a page gets 403 `organization_required`
  (`bast.errors.OrganizationRequired`) where it found nothing, or got a plain `forbidden`, before; a signed-out one that reaches an organization's
  records gets 401. `Action.needs_organization` (`True`, `False`) overrides what Bast works out. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Breaking: a statement the database refuses finishes its context, on every database** (17tnw2bwk0q). A refused
  `update()`, query, lock or statement of your own rolls back everything the context did, as a refused `save()` does,
  and every later use of the context raises the new `bast.TransactionRolledBack`, its normal end included, in place of
  SQLAlchemy's `PendingRollbackError`. Before, some databases stored the rest of the work, and PostgreSQL stored nothing
  while the action or job reported success. A savepoint (`ctx.session.begin_nested()`) undoes only itself, and raises as it ends if the
  refusal was caught inside it. On SQLite, a savepoint that made the first write of its context was committed at once;
  it is now undone with the context. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Breaking: `save()` refuses a value its field does not hold, the same way on every database** (17tnw2bvkjp). A record
  is checked against its model before the database sees it: `InvalidInput` names every wrong field with a detail code
  (`string_too_long`, `int_type`, `decimal_max_places`, ...) and never the value, and the context stays usable. Nothing
  is converted or rounded: a `Decimal` with too many places, a `float` for a `Decimal`, `"5"` for an `int`, `1` for a
  `bool`, a UUID as text, a `datetime` for a `date` and a NUL character in text are refused. A record you loaded is
  checked only where it changed. `Query.update()` gives the same codes in place of `invalid_value`, and a `default` its
  field does not hold is a `ConfigurationError` at start. See
  [What `save()` checks](https://bast.readthedocs.io/en/latest/models/#what-save-checks) and the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Breaking: a page of a result class is typed and checked** (17tnw2bwetg). An action returning `Page[Row]` or
  `OffsetPage[Row]`, where `Row` is a Pydantic model, a dataclass or a `TypedDict`, answers an object type on GraphQL
  (`<Row>Page`, `<Row>OffsetPage`) instead of `JSON`, and each row is checked and written as in `list[Row]` on every
  door. Undeclared fields are dropped, a mismatch is `internal_error` and rolls back, an `int` beyond 32 bits fails
  on GraphQL (declare it `BigInt`; a total that large has no fix there), and a name clash or a row class that cannot be
  written stops the app at start. Pages of models do not change. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Both audit logs store less personal data by default** (17tnw2bvnj4): emails under `email` and `new_email`
  masked, the caller's address cut to its network, a 365-day retention for `panther audit:prune`. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md) to keep the old behaviour.
- **`bast.audit.REDACTED` is `bast._redaction.REDACTED`**: the marker is defined once (17tnw2bq0z6).

- **`migration:create` no longer refuses a revision that drops a column with no portable type** (17tnw2bvm2u).
  A plain INTEGER or SMALLINT that is not a key or reference, and a binary column, get SQLAlchemy's own type
  (`sa.Integer()`, `sa.SmallInteger()`, `sa.LargeBinary()`) when that type is written back exactly as the column
  was, and roll back on every database. A column with no form that works everywhere (a native enum, SQL Server's
  UNIQUEIDENTIFIER, an identity column that is not its table's id, a database default Bast does not write) comes
  back whole (type, default, counting) as the database the revision was generated on stores it. `migration:create` prints a warning per column,
  the downgrade carries a comment, and it starts with a check that stops it, before any change, on another
  database. Two columns are refused by name: one the database reads back with no type at all, and one that
  counts by itself but is not its table's key (a PostgreSQL `serial` or `bigserial`, a MySQL or MariaDB
  AUTO_INCREMENT, or a PostgreSQL column whose default draws on a sequence it owns, such as a `smallserial`),
  which used to come back silently as a plain integer. See
  [Dropped tables and columns](https://bast.readthedocs.io/en/latest/cli/commands/#dropped-tables-and-columns).
- **Three names one app needed are out of the public API** (17tnw2bvm2v). They were added on `main` after
  2.0.0a1, so no release had them. `TestFlag` is gone: an app declares its own `is_test: bool = False`.
  `bast.ErrorCodes` holds only the codes Bast itself uses (`INVALID_INPUT`, `INVALID_EMAIL`,
  `INVALID_PHONE_NUMBER`), plus `RATE_LIMITED` for an action that answers a pass-mode rate limit itself. The 19
  others (`EMAIL_TAKEN`, `INVALID_PASSWORD`, `UPLOAD_EXPIRED`, `INVITE_EXISTS` and the rest) are gone, and an app
  declares the ones it returns in its own subclass. `clean_phone_number` needs `field=`, as `clean_text` does,
  so it no longer defaults to the camelCase `"phoneNumber"`. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **`validation_error` details have one shape, on every door, with a code on each entry** (17tnw2bv6up,
  17tnw2bvm2r): an object from field path to a list of entries, each a stable `code` and a `message`
  (`{"title": [{"code": "string_too_short", "message": "String should have at least 1 character"}]}`,
  `items.0.name` for a nested field, `__root__` for the input as a whole), or `null`, on REST, GraphQL, MCP, the
  WebSocket and `bast.testing`. A type check's code is pydantic's error type; Bast's own refusals use the detail
  codes listed in the errors reference (`already_registered`, `invalid_or_expired`, `password_too_short`, ...); a
  validator's `ValueError` is `value_error`, and a `PydanticCustomError`'s type is its code; Bast's own
  input types name theirs (`Email` `not_an_email`, `BigInt` `bigint_range`, ...). Breaking for clients:
  a failed input check was pydantic's list of `{type, loc, msg}`; Bast's own field errors were a single string
  (`{"email": "Already registered"}`, now `[{"code": "already_registered", "message": "Already registered"}]`);
  `limit` and `first` held the submitted number, now an entry; at most 100 problems are named, the rest counted
  under `__root__` (code `too_many_errors`, "…and N more problems"). `InvalidInput(details=...)` takes per field a
  message (code `invalid`), a `bast.errors.FieldError` entry, or a list of them, and raises `TypeError` for any
  other shape (a `500` where it was raised). A password rule may return an entry; the built-in rules return
  Bast's codes. `DeliveryRefused`'s reason is its entry's code and must be snake_case. `bast.errors.validation_details`
  turns a pydantic `ValidationError`'s `errors()` into the shape. See the upgrade guide.

- **A refused password answers the policy's shape** (17tnw2bv188). `422 validation_error`, message "The password
  does not meet the password policy", `details.password` (`details.new_password` for change password) a list of
  entries (each rule's code and message), instead of pydantic's `string_too_short` list (an empty password, or
  one over 1024 characters, keeps pydantic's list); `AcceptInvitation`'s detail is now a list too. The input
  schemas of register, reset and change password no longer carry `minLength: 12` (now 1; the maximum stays 1024),
  and the cookie change-password form no longer sets `minlength`.
- **A new account address must pass Django's rule too** (17tnw2bv188): registering, inviting and `ChangeEmail`'s
  `new_email` refuse addresses the mail rule accepted (a domain without a dot other than `localhost`, a top-level
  domain with a digit or of one letter, `_` in the domain, a label starting or ending with `-`, a trailing dot, a
  non-ASCII local part, including the look-alikes `ſ` and `ı` Django lets through). Signing in and requesting a reset or a verification link keep the mail rule alone.

- **`users.email` is lower-case in the database** (17tnw2bv189). The `users` table has a check,
  `ck_users_email_lower` (`email = lower(email)`), on every database. A `User` saved directly
  (`User(email="Ada@Example.com", ...).save()`) with an email that is not lower-case is now refused with
  `InvalidInput` (`.database.constraint` is `ck_users_email_lower`), and one written by SQL with the database's
  `IntegrityError`; Bast's doors, `panther` and the test seed already lower-case every address, and Bast
  does not lower-case on save. The migration that adds the check first counts the rows that would break it and
  stops, before any change, naming the count and never an address. See 'Lower-case emails in users' in the
  upgrade guide. SQLite's `lower()` folds ASCII letters only, as PostgreSQL's does with `LC_CTYPE` `C`, so there the
  check holds for ASCII letters only. Where the check refuses an address the doors lower-cased (the database's
  `lower()` folds a character Python's left alone), `Register` and `ConfirmEmail` answer `422` on `email` (`Must be
  an email address`), not that the address is taken. On MySQL and MariaDB, which raise a broken CHECK constraint as an
  `OperationalError`, the answer is `save()`'s own `422` (`This User conflicts with existing data or is missing a
  required value`); on SQL Server, whose driver does not name the constraint, it stays `An account with this email
  already exists`.
- **Invitations** (17tnw2bux87). Inviting an address that is already a member, or that already has an open
  invitation in the organization, is refused (`422` on `email`). `InviteMember`'s `expires_at` may be `null` (a held
  invitation, or `INVITATION_EXPIRY_STARTS=sent`). `RemoveMember` and `SuspendMember` cancel invitations by setting
  the new `cancelled_at` instead of deleting the rows, and, with `ReinstateMember`, lock the organization row first.
  `AcceptInvitation` refuses a cancelled, held or unsent invitation, and its spend re-checks the token, cancellation
  and expiry, so a cancel or resend that commits first wins. A row of yours that links to a cancelled invitation keeps its link.
  The `invitations` table gains six columns and `expires_at` becomes nullable: run a migration.
- **The audit log redacts more key names** (17tnw2bu95x). An audited input, or a value at any depth inside one, whose
  key contains `reset_code`, `recovery_code`, `backup_code`, `mfa_code`, `totp`, `invite_link`, `link_token`,
  `signature` (the `_` optional, any case), `passphrase`, `passcode` or `bearer`, whose name ends in the word `mac`,
  `hmac`, `mac_key` or `hmac_key` (`mac`, `request_mac`, `webhook_mac`, `requestMac`, `X-Mac`, `macKey`), or that has
  `auth` or `otp` as a whole word (`auth`, `basic_auth`, `otp_seed`), is now recorded as `"[redacted]"`. An app that
  audits a field under one of these names sees its value turn into `"[redacted]"`. A bare `code`, `sku_code`,
  `machine`, `macro`, `mac_address`, `author`, `authority` and `pin_code` are not redacted. The change log masks by
  the same rule.
- **A `Decimal` is the GraphQL `Decimal` scalar, not `String`** (17tnw2bujnp), in model fields, arguments, input
  object fields, filters and typed results. It is sent as a decimal string and takes a decimal string or an
  integer; a float, as a literal or a variable, is refused (`bad_request`, "Argument 'total': a Decimal is a
  decimal string or an integer"). A document declaring a `String` variable for a `Decimal` must declare it
  `Decimal`. See the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **A `Decimal` is never written with an exponent** (17tnw2bujnp), on any door or in a report's `decimal`
  column: `Decimal("1E+3")` is `"1000"`. Cache keys, cached values and audit entries keep `str()`. A Pydantic model
  or dataclass inside the result of an action declared `-> Any` or `-> dict` is still written as Pydantic writes
  it: declare its return type.
- **REST, MCP and the realtime WebSocket read a decimal sent as a JSON number exactly** (17tnw2bujnp), for an
  action whose input holds a `Decimal`: JSON bodies, a multipart body's `_json` part and form fields, MCP tool
  arguments, and a WebSocket `call`'s `input`. The number
  is read from its text, never through a float; `float`, `Any` and `dict` values still get a float, made from the
  text once. A union holding a `Decimal` reads the number as Pydantic reads a float there: `float | Decimal` gets
  the float, `Decimal | str` the exact `Decimal`. Such a body
  may hold at most 131,072 containers plus decimals (counted outside its strings); past that it is refused (REST
  422 `validation_error`, MCP `-32602`, a WebSocket call error, "The request body holds too many values to read its decimals exactly"),
  never read through a float. At most 8,192 of the numbers may be read for a union holding a `Decimal` or a
  `Decimal` with a validator before it; past that the body is refused the same way. A number `Decimal` cannot hold
  (`1e-99999999999999999999`) is invalid input, in a union of number types holding a `Decimal` too (`Decimal | int`, `float | Decimal`:
  not read as 0). A union with a validator or a non-number arm, and a GraphQL union argument, still read it
  through a float (17tnw2buzqp).
  GraphQL still refuses a float, and the schemas still document a decimal string.
- **A `Decimal` is at most 1,000 characters written out** (17tnw2bujnp), sign and point included, computed from
  its digits and exponent without writing it: an input past it is refused on every door (`validation_error`;
  GraphQL's scalar `bad_request`), and a result past it is an `internal_error`, neither repeating the value. Before,
  a 10-byte `1E+5000000` was echoed as 5,000,001 characters.
- **A GraphQL `Decimal` result that is a float fails its field with `internal_error`** (17tnw2bujnp): it was a
  `String` and wrote the float.
- **MCP tool schemas give a `Decimal` as `{"type": "string", "format": "decimal"}`** (17tnw2bujnp), in input
  and output schemas, where the input schema was `anyOf [number, string]`.
- **GraphQL `Int` refusals name the argument or variable, not the value** (17tnw2bujnp): every value an `Int`
  refuses (out of range, a float, a string, a boolean) gets "Argument 'count': an Int is a whole number from
  -2147483648 to 2147483647". A result past 32 bits fails its field with
  `internal_error`, "The value of Query.total does not fit Int", and a warning naming the field.
- **The `email.verified` policy refuses an inactive user** (17tnw2bu95x), as it refuses a soft-deleted one. It
  read only `email_verified` before. Inactive callers are refused before any policy runs, so only code that calls
  `bast.auth.is_verified` itself sees the change.
- **`Password`, `NewPassword` and `Token` are redacted from the audit log by their type** (17tnw2bux84), whatever the
  field is called, an `Extra` field included; before, only secret-looking names were.

- **On SQL Server, no foreign key keeps an `ON DELETE` clause** (17tnw2bu798), the app's own included: a key a
  migration creates with `ondelete=...` is created `NO ACTION`, and a database migrated before keeps its clause.
  Declare the relation with `on_delete` so Bast runs the action there. See the upgrade guide.
- **A public id is unique across the whole table** (17tnw2bu6zd). On a model that belongs to an organization it
  was unique per organization; it is now one key, `uq_<table>_<field>`, so a client can quote an id without its
  organization. Other unique fields stay per organization. A public id must be `read_only` (a slug too), or the
  app stops at start-up. `panther migration:create` writes the new key, after checking that no id repeats;
  `panther migration:run` stops, before any change, naming every table where one does. A slug public id should
  be random, not made only from client input. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md#public-ids-unique-across-the-whole-table).
- **Two default error codes changed.** An expired access or MCP token is `session_expired` (it was
  `unauthenticated`), and an organization refusal is `organization_not_found` (it was `not_found`). Map them
  back with `ERROR_CODES`. See the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).

### Fixed

- **Python 3.14 is supported, and tested in CI** (17tnw2bwxrd). In `2.0.0a1` a model had no fields there, with no error, and `import bast.auth` failed. A
  model may also name a class declared further down with no quotes, as Python 3.14 allows: `notebook: Notebook | None`. A page,
  a queued event handler, an after-action, an action middleware or an override's hook may name a type that is imported only for
  type checking. A field or a method named after a type can hide that type on 3.14: see
  [Common mistakes](https://bast.readthedocs.io/en/latest/orm/fields/#common-mistakes). Use 3.14.5 or newer in production:
  see [Supported Python versions](https://bast.readthedocs.io/en/latest/project/stability/#supported-python-versions).
- **A result whose annotation cannot be read is refused at start-up** (17tnw2bwxrd). The app started when a `NamedTuple`,
  a `TypedDict` or a dataclass in an action's return type had a field whose type does not exist when the app runs, such as one
  imported under `TYPE_CHECKING`, though Bast could not know what the result holds. The error names the action, the class and
  the missing name. A `ClassVar` of a dataclass is no part of the result and does not count. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md#a-result-whose-annotation-cannot-be-read-is-refused).
- **What a savepoint did after a refusal is no longer stored** (17tnw2bx91h). In a `ctx.session.begin_nested()` block that caught
  a database refusal, a later `save()` or `delete()` raised `TransactionRolledBack`, yet the surrounding context wrote it when
  it committed. The end of the block now discards it, and any change made there without `save()`. A `save()` or `delete()`
  that raised because the block's savepoint had been ended by hand (`await savepoint.rollback()`) is no longer stored
  either. See
  [Try something, and go on if it is refused](https://bast.readthedocs.io/en/latest/orm/contexts/#try-something-and-go-on-if-it-is-refused).
- **An id set after its link is cleared is saved** (17tnw2bx7qc). `note.notebook = None` or `del note.notebook`, then
  `note.notebook_id = 2`, saved an empty link, or was refused for the organization a record belongs to; now the last
  assignment counts, in a new record's arguments too. `del` of a required link is refused as `= None`
  is, naming the field, and the call can go on. Without the `organizations` feature, `del` is no longer ignored when the
  record's link to its own model changes in the same save.
- **SQL Server: a cancelled call stops its statement** (17tnw2bwgre). Bast now asks the server to stop it, waits at most 5
  seconds, and runs the calls of one connection one after the other. A connection whose statement does not stop is closed
  in the background and not used again. See
  [Database notes](https://bast.readthedocs.io/en/latest/features/database/#database-notes).
- **A connection of your own saves again after a failed reconnect** (17tnw2bwgre). After `connection.invalidate()` and a
  `begin()` that could not reconnect, a later `commit()` on that connection saved nothing and raised no error.
- **An audit entry keeps a limited part of a large input** (17tnw2bwkqn). `inputs` was stored at any length and any depth. An
  input of up to 10,000 characters is still whole; a larger one keeps 10,000, its texts and keys cut to their first 1,000,
  and the entry says what was cut. Nesting stops at 20 levels, so MySQL and MariaDB no longer refuse a deeply nested
  input. The change log follows the same rule: a large value keeps its start instead of only its length, and
  `record_event()` counts `metadata`, `before` and `after` each as a whole
  ([upgrade note](https://github.com/moluwole/Bast/blob/main/UPGRADE.md)). See
  [Large values](https://bast.readthedocs.io/en/latest/features/audit/#large-values).
- **A call cancelled while it was being committed is recorded as it ended** (17tnw2bwgrd). Its change could be saved, yet
  the call was audited `failed` and its events were dropped, and a job was run again. Bast now waits up to 5 seconds for
  the database's answer: saved is audited `succeeded` and the events go out, and a job that was ending is not run again. A cancellation
  just after the commit no longer drops the events either. The caller still gets the cancellation, after 5 more seconds
  at most for the audit entry and the event handlers. What takes longer finishes on its own, and an app or a worker that
  stops waits up to 10 seconds for it.
- **The audit log and the change log store every value a caller can send** (17tnw2bwj4f). PostgreSQL's JSON refuses a NUL
  character; it, MySQL and MariaDB refuse a lone surrogate, a NaN and an infinity; MySQL refuses a whole number of over 308
  digits. An audited action or a `record_event` holding one answered `internal_error`. Each is now stored as text (a NUL as
  `\u0000`, a NaN as `"nan"`), in keys too, and the caller gets the action's own answer. `audit_redaction`'s `hash` mode takes
  a lone surrogate. See [Values JSON cannot hold](https://bast.readthedocs.io/en/latest/features/audit/#values-json-cannot-hold).
- **A link to a soft-deleted record can be replaced by assigning the relation** (17tnw2bvq8w). `note.notebook = other`, or
  `= None`, was refused with "no Notebook with id", about the old notebook. The old id is no longer checked, only the new one.
- **An extension of a built-in model never loses something without a word** (17tnw2bwvdj). An app that attached an abstract
  model inheriting `ChangeLogged`, `CreatedBy` or `UserStamps` to `User`, `Organization`, `Membership` or `Invitation`, or
  `SoftDelete` to `Invitation`, started with no error, and nothing was recorded, stamped or soft-deleted. It is now refused at start-up, as
  `AppendOnly` was, with an error that names the extension, the model and what to do instead. So are a value such as `is_active = False` that
  reads as an override, a `field(...)` with no type annotation and a name that starts with `_bast_`. See
  [Rules for extension fields](https://bast.readthedocs.io/en/latest/models/#rules-for-extension-fields).
- **A cursor never shows the id of a model with a public id** (17tnw2bvq8w), also when `paginate()` sorts by a link to one,
  as `order_by("vault_id")` does. Such a cursor is now sealed; one handed out before is refused once with `invalid_cursor`.
- **The second page of a list sorted by a `bool` field** (17tnw2bvq8w) answers, where `paginate()` raised SQLAlchemy's
  `ArgumentError`.
- **A `float` field keeps its exact value on MySQL and MariaDB** (17tnw2bwwgh). Its column was a 32-bit `FLOAT`, so `0.1` was
  stored as another number: `where(score=0.1)` found nothing, and paging a list sorted by a `float` repeated or skipped
  records. It is now a `DOUBLE`, 64 bits as on the other databases, and holds values past 3.4e38. Existing tables need a
  migration, and digits already lost do not come back: see the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md#a-float-field-is-64-bits-on-mysql-and-mariadb-run-a-migration).
- **`migration:create` on SQLite reports nothing for a `REAL` or `DOUBLE` column under a `float` field** (17tnw2bwwgh). SQLite
  stores them as it stores `FLOAT`.
- **A job that fails for good always has an error in the log** (17tnw2bu8h6). A job that ended in `NotFound`,
  `InvalidInput` or `ConfigurationError` was parked with no log line; it now has one at `ERROR`, with the class of the error.
- **Accepting an invitation no longer deadlocks with another change to it** (17tnw2bwm42). `AcceptInvitation` locked the
  invitation first, while resending, cancelling, and suspending or removing the inviter lock the organization first. On
  MySQL and MariaDB one of the two could fail with a deadlock; on PostgreSQL this took an `accepted` hook that locks the
  organization. Accept now locks the organization, the invitation and the user, in the order every other flow uses. It
  checks or hashes the password before it locks anything, then checks the invitation and the account again under the
  locks. An unknown, expired or cancelled token locks nothing. See
  [Isolation and locking](https://bast.readthedocs.io/en/latest/architecture/transactions-and-events/#isolation-and-locking).
- **A row lock counts as a write on SQL Server too** (17tnw2bwm42). A table hint that holds a lock until the transaction
  ends (`UPDLOCK`, `XLOCK`, `TABLOCKX`, `HOLDLOCK`, `SERIALIZABLE`, `REPEATABLEREAD`) was read as a plain read, so a
  read-only action could lock rows through its session, and a `bast.context()` that only locked was not audited. Both are
  now as on the other databases. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md#sql-server-a-row-lock-counts-as-a-write).
- **A value the database refuses is `InvalidInput` on every database** (17tnw2bvkjp). PostgreSQL's and SQL Server's
  drivers, and some of MySQL's and MariaDB's errors, were not recognised: `save()` raised the driver's own error, and an
  action could answer `500`. A change made without `save()` that the database refuses as a `bast.context()` ends, or as
  a query writes it first, is `InvalidInput` too. A lost connection or a wrong statement never is.
- **A cancelled statement no longer leaves a SQLite database locked** (17tnw2btraz). A deadline, a disconnect or a
  shutdown that cancelled a write closed its connection with the transaction still open, and every later write failed
  with "database is locked" until Python freed the statement's cursor. The connection now closes its cursors and rolls
  back first. A second cancellation during that close no longer leaves a task that never ends, or stops the event loop
  from closing. On every database, `bast.context()` now raises the cancellation when its failure audit entry cannot be
  written, as actions already did, and so does a soft delete or restore cancelled inside its hook. See
  [Cancelled statements](https://bast.readthedocs.io/en/latest/features/database/#cancelled-statements).
- **SQLite refuses deleting a record other rows still point at, as the other databases do** (17tnw2buwg0). Bast leaves
  SQLite's foreign keys off, so such a delete went through and left those rows pointing at nothing. `delete()`,
  `force_delete()` and the generated deletes now answer "This X is still referenced by other records", and removing a
  member "The request conflicts with existing data or contains an invalid value", when a row points at the record with
  `on_delete="restrict"`, with no `on_delete`, or as a tenant row of the organization, seen by the caller or not. Bast
  checks inside the delete's flush, one query per foreign key that points at the model, and the same for each model a
  `cascade` deletes from; no other database runs one. Rows already left behind are not repaired: the upgrade guide says
  how to find them. Raw SQL deletes, inserts and updates are still not checked on SQLite.
- **An app starts when an action's page is all that shows a model on GraphQL** (17tnw2bwg0j). With an action returning
  `Page[Model]` or `OffsetPage[Model]`, and nothing else on GraphQL showing that model, building the schema failed with
  "Type ... must define one or more fields". Other schemas do not change.
- **A result that may be `None` is nullable on GraphQL** (17tnw2bwg0v). A field or list item typed `Any`, `object`, a union
  of several types with `None`, a `Literal` with `None`, or an alias of one (`JsonValue`) was `JSON!`, and a `None` in it
  was `internal_error`. It is now `JSON`. Arguments and input fields are unchanged. Clients with generated types must
  generate them again. See the upgrade guide.
- **A `None` a result's type allows is answered, however the type says so** (17tnw2bwgha). A result class's field or list
  item typed `JsonValue`, a generic alias (`type Maybe[V] = V | None`) or `int | Literal["a", None]` failed every call
  that held `None`: 500 on REST, `internal_error` on the other doors, and nothing saved. It is now `null`. A `None` the
  type does not allow is still refused.
- **A GraphQL mutation whose result cannot be sent saves nothing** (17tnw2bwg0v). GraphQL built a mutation's answer after
  the commit, so a result it could not send (an `int` past 32 bits in an `Int` field, a `None` where the type has no
  null, a `NaN`) was `internal_error` with the write saved, and a retry wrote twice. What the client selected is now
  checked before the commit: the action is rolled back, audited `failed`, and its events are not sent. The whole
  mutation field is then `null`, and only the first such value is reported. The answer shows each record as it is just
  before the commit, as on REST: a change an event handler makes to the returned object is no longer in it (make it in
  `handle`), and computed fields run inside the action. A `null` variable in an `@skip` or `@include` of a mutation's
  selection is now `bad_request` before the action runs. A relation still loads after the commit and fails alone.
  Queries and the other doors are unchanged. See the upgrade guide.
- **A cached typed result gives the same answer on every call, on GraphQL and from code** (17tnw2bwg0h). It was
  stored as JSON and read back unchecked, so a row with an alias, a hidden field, a validator or a masking serializer
  could come back with another value until the `ttl` ended. A result is now stored only when its JSON reads back
  identical to it, with no default filling a gap; any other runs every time there, with one warning per action
  that names the field. A row with a hidden field is never cached there. REST and MCP do not change. See
  [Results that cannot be stored exactly](https://bast.readthedocs.io/en/latest/features/cache/#results-that-cannot-be-stored-exactly)
  and the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **A `Decimal` in a cached `dict` or `Any` result is spelled the same on every GraphQL call** (17tnw2bwg0h): the second
  call answered `"0E-8"` where the first answered `"0.00000000"`.
- **The rollback of a dropped table or column works on every database** (17tnw2bv8eh). `migration:create` wrote
  the downgrade that puts a dropped table or column back with the types the database it ran on reads back
  (`sa.DATETIME()`, `sa.INTEGER()`, a public id as a 36-character string, an unnamed primary key), so a revision
  generated on SQLite failed to roll back on PostgreSQL (`type "datetime" does not exist`). The downgrade now uses
  the types Bast's models write: a table of one of Bast's own modules (`user_roles` once `organizations` is on) from
  Bast's own definition, any other column from the Bast type stored that way. A column no Bast type is stored as
  is refused by name, and no revision is written. See
  [Dropped tables and columns](https://bast.readthedocs.io/en/latest/cli/commands/#dropped-tables-and-columns).
- **`migration:create` turns `organizations` on for an app whose tables hold no rows** (17tnw2bv7xa). It refused
  every `organization_id` added to an existing table and pointed to `organizations:backfill`, whose migration
  creates an organization the app does not want, though the docs said the refusal was for tables that have rows.
  It now counts them: when every table gaining `organization_id`, and `users` and `user_roles`, is empty, it writes
  the ordinary revision, whose upgrade first checks those tables again and stops before any change if one has a
  row (the database it runs on may not be the one it was written against). On PostgreSQL and SQL Server that check
  locks the tables against writes until the run ends; MySQL and MariaDB, which commit each change on its own, check
  each table again right before its column, and the docs say to stop writes while the migration runs there. With a
  row in any of them it still refuses, exit code 2. This works with every project's `migrations/env.py`, including one scaffolded before the
  fix: nothing to edit. `user_roles` stays (`--allow-drop-tables` drops it). See [Add organizations to an app with
  no data](https://bast.readthedocs.io/en/latest/how-to/add-organizations/#an-app-with-no-data).
- **A tenant row can no longer link to another organization's membership or invitation** (17tnw2bux86). A
  belongs-to from a tenant model to a global model whose rows each belong to one organization (it declares an
  `organization_id` or a belongs-to `Organization`: `Membership`, `Invitation`, an app's own) was saved whatever
  organization the target row was in. Bast now checks it as it checks a link to a tenant model: on create and
  whenever the link changes, the target must be of the row's own organization, or the save is `InvalidInput`
  naming the field (`membership_id: no Membership with id 7`) and nothing is written. A record built in the same
  save is checked too, and a target whose organization is NULL is refused (it is no row of the caller's
  organization). One indexed read per link written. A global row's link to such a model is not checked. See the
  upgrade guide.
- **Removing a member runs the `on_delete` of links to their membership** (17tnw2bux86). `remove_member` deletes
  the membership with a plain statement (invitations are cancelled, not deleted, since 17tnw2bux87), so on SQLite
  and SQL Server, where Bast runs `on_delete` itself, a link declared `on_delete="set_null"` was left
  pointing at the deleted row. Bast now runs those actions first, as a model delete does. A link with no
  `on_delete` (the database refuses the delete) still makes the removal fail on the databases that enforce foreign
  keys: declare links to `Membership` and `Invitation` `| None` with `on_delete="set_null"`, as the docs now show.

- **On SQL Server, a migration that drops a column with a database default runs** (17tnw2bu3a4). SQL Server
  keeps the default as a constraint of its own and refused the drop (error 5074). `panther migration:create` now
  writes `op.drop_column(..., mssql_drop_default=True)` for such a column, in every app's migrations, so the
  constraint is dropped first; the other databases ignore the flag. It comes from the `drop_tables_whole` hook in
  `migrations/env.py`. Revisions already written are unchanged.
- **Rolling back a dropped unique constraint works on PostgreSQL 12 to 14** (17tnw2buh7k). The rollback of a dropped
  unique constraint, or of a dropped table that has one, said `UNIQUE NULLS DISTINCT`, which PostgreSQL before 15
  refuses as a syntax error. `panther migration:create` now leaves out `postgresql_nulls_not_distinct=False`, which is
  the default; a `NULLS NOT DISTINCT` constraint is kept. It comes from the `drop_tables_whole` hook in
  `migrations/env.py`. Revisions already written are unchanged: see the upgrade guide.
- **A slowdown on organization-scoped requests**: the organization step's membership query is built once. Each
  organization-scoped request built and hashed that statement anew, about 75 microseconds of Python a request;
  it is now built once per configuration and run with the request's user and organization as bound values.
  The query, its results and every refusal are unchanged.
- **A broken CHECK constraint on MySQL and MariaDB** (errors 3819 and 4025, which their driver raises as an
  `OperationalError`) is now `InvalidInput` (REST 422) on every door, as on the other databases, instead of
  `internal_error`.

### Security

- **Breaking: a serializer for extra fields is refused in a typed result when the app starts** (17tnw2bwkn5). It concerns a Pydantic
  model or a `TypedDict` that takes extra fields and has a `field_serializer` for `"*"` or for a name it does not declare. Pydantic does not
  run it on an extra field, so the field was sent as it is. The error says what to write. A class with
  `defer_build=True` is now checked too, for this and for every other serializer that would not apply. See
  [REST, MCP and the WebSocket](https://bast.readthedocs.io/en/latest/how-to/rest-and-graphql/#rest-mcp-and-the-websocket).
- **Breaking: a serializer that looks at `info.mode` is refused in a typed result when the app starts** (17tnw2bx7qb). It was
  told `python` although the answer is JSON, so a mask meant for JSON was skipped and the value was sent as it is. The error names
  the action, the class and the serializer: let it mask always. Bast sees only the serializer's own code, not a helper or a decorator.
  Pydantic's own types work as before. See
  [REST, MCP and the WebSocket](https://bast.readthedocs.io/en/latest/how-to/rest-and-graphql/#rest-mcp-and-the-websocket).
- **Breaking: with no organization, `ChangeEntry.for_record()` never returns an organization's entries** (17tnw2bwjaj).
  It returned every organization's entries about a global record, with who made each change and from which address: to a
  signed-in caller who left out the organization header, and to anyone in a `public` action. A call that names no
  organization is now refused (`organization_required`), as `for_current_org()` refuses it. A public action, an action
  with `needs_organization = False`, a script and a job get only the entries that belong to no organization.
  `ChangeEntry.where(...)` still reads them all.
- **Breaking: a global record's change log entry shows the person only to the organization they acted in** (17tnw2bwjaj).
  `ChangeEntry.for_record()` showed every organization, and any caller of a public action, the user or API key id, the
  address and the `User-Agent` behind each change, and the user's id again in `changes` for a model with `created_by`
  or `updated_by`. Everyone else now gets the change without them; a system's name stays. `for_record()` leaves those
  two stamps out of a global record's `changes` for every reader. The new column
  `ChangeEntry.acting_organization_id` records where the change was made: **run a migration**. See
  [Who sees the person](https://bast.readthedocs.io/en/latest/how-to/change-log/#who-sees-the-person) and the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **GraphQL sends what a serializer writes, not the value it masks** (17tnw2bwhuc). It ignored a `field_serializer` or a
  `model_serializer` in a standard dataclass, a mix-in or a `TypedDict`, and a `PlainSerializer`, a `WrapSerializer` or
  `SerializeAsAny` behind a `type` alias, on a computed field or in the return type. It sent the real value, which the other
  doors masked. Such a class is now `JSON` on GraphQL, as any class with a serializer: a query with a sub-selection on it is
  refused. On the other doors, a naive datetime and a `Decimal` that the serializer of a standard dataclass or a `TypedDict`
  returns are spelled as everywhere else (`2026-01-01T00:00:00Z`, `1000`). A serializer around a `BigInt` in the return type,
  and one in a child of a class with `polymorphic_serialization=True`, were ignored the same way. A `BigInt` that Bast writes
  in a class with a serializer or with `extra="allow"` is now a string of digits on every door, not a number, unless an alias
  renames the keys of a dataclass or a `TypedDict`. In a class with `polymorphic_serialization=True`, GraphQL now sends a
  child's own fields too, and a `BigInt` that only the child has is a number, where REST sent digits. What a `model_serializer(mode="wrap")` puts under a declared field follows
  that field's type. Treat a value that was sent as seen. See the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **A serializer in a return type applies on every door** (17tnw2bwghq, 17tnw2bwk1a). A `PlainSerializer`, a
  `WrapSerializer` or a serializer in a generic class was ignored in many forms of return type, and the value it masks was
  sent and cached: around a plain value or a Bast model, in a page, behind a `NewType`, and in a generic
  dataclass or `TypedDict` that is filled in. Such a result is now written by its declared type on REST, GraphQL, MCP and the
  WebSocket and in page templates. A value that does not match the type is `internal_error` with nothing saved (a
  `PlainSerializer` is given its value unchecked), and so is a child of the declared class, unless the class has
  `polymorphic_serialization=True`: declare the class you return. The app starts only if every type beside such a serializer
  is on a short list of types that Bast can be sure of: `Any`, `Sequence`, a `NamedTuple` and a `BigInt` are not on it, and
  the error says what to write instead. On GraphQL, a result with a serializer outside a class is `JSON`. Answers that REST, MCP and the WebSocket cached
  before are not read, so each cached action runs once more after the deploy. Treat a value that was sent as seen. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **A `TypedDict`'s key marked `exclude=True` or `exclude_if` is hidden in more forms of return type** (17tnw2bwghf). It
  was sent on every door, and cached, when the class was generic (`Row[int]`), or sat behind a `NewType`, in a
  `NamedTuple`, or in a page of `Row | None` or inside another type. Such a result is now written by its declared type when
  everything else in it is a plain value or one of these forms: undeclared keys are dropped, and a value of the wrong type
  is `internal_error` with nothing saved. The GraphQL schema and the MCP tools do not change. Answers cached before are not
  read, so each cached action runs once more after the deploy. Other forms still send a hidden key: see
  [the limitations](https://github.com/moluwole/Bast/blob/main/docs/limitations.md#hidden-fields) and the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **GraphQL hides the fields of a child dataclass that the other doors hide** (17tnw2bwgqy). For a standard child of a
  Pydantic dataclass, and for a field declared again in a class with no decorator or in one of two parents, GraphQL read
  the mark of the wrong class. It had an `exclude=True` or `exclude_if` field in the schema and sent its value. The
  field leaves the type, or the type becomes `JSON`: a query that selects the field is refused. **A field that the
  parent hides and the child declares again without the mark, or that is marked only in a class with no decorator, is
  now in the type, and GraphQL sends it,** as the other doors did: mark it in the decorated child if it must stay
  hidden. On every door, the value of a hidden field is no longer checked against its type, and the value of a field
  shown again is. Treat a value that was sent as seen. See the [upgrade
  guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Breaking: a global model's links stay inside one organization** (17tnw2bwgmt), as a tenant model's do. A belongs-to a tenant
  model, or a global model whose rows belong to an organization, must name a row of the organization of the row that holds it, or
  of the call's when that row belongs to none; else the save is `InvalidInput` naming the field. It is checked on create, when
  the link changes, when the row moves to another organization, and in `Query.update()`. A script in no organization that saves
  such a link on a row of none gets `PolicyDenied`. Stored links stay until they change. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md), which has a query that finds them.
- **Breaking: the generated `list` and the search of a global model whose rows belong to an organization hold the caller's
  organization only** (17tnw2bwgk3), as for a tenant model, with their totals, next pages and facets. Rows of no organization
  are left out, and a call that names no organization answers `organization_required`; a `public` action, which runs in no
  organization, finds nothing. A search backend other than `database` needs a `panther search:reindex` of these models, and
  its driver must filter by any column of `Entry.values`. `Model.search` and `search()` take
  `across_organizations=True` for every organization's rows; a shared list is an
  [action of your own](https://bast.readthedocs.io/en/latest/actions/#a-list-that-every-organization-shares). See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Breaking: a record parameter of a global model whose rows belong to an organization is held to the caller's**
  (17tnw2bvq8r), as a tenant model's is and as the documentation said: `Membership`, `Invitation`, `ApiKey`, an app's
  global model with an `organization_id` or a belongs-to `Organization`. Another organization's row, a row of no
  organization, and any row in a call with no organization are the `not_found` of an unknown id, on every door, in jobs,
  in the generated `get`, `update` and `delete`, and for realtime subscriptions to a record. Realtime also no longer
  delivers a change to another organization's row; before, it did only when code acting in the subscriber's own
  organization made the change. An action opts a parameter out with `across_organizations`; a `public` action that takes such a record without it stops the app at start. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **Input validation and GraphQL value errors no longer repeat the value the caller sent** (17tnw2bu3tv). A password, token or email sent in the
  wrong field, or of the wrong type, no longer comes back in the error, where client error reporting, proxies and
  browser consoles keep it. GraphQL: a variable, a variable's default or a literal the schema refuses is
  `bad_request` with `<where>[ at <path>]: <rule>` (`Variable '$flag': a Boolean is true or false`,
  `Variable '$invite' at items.0.qty: an Int is ...`), never graphql-core's text, which quoted the value or the
  whole input object; a syntax error stops before any string or number of the document it would quote. On every
  door, the Pydantic messages that quoted part of the input (`uuid_parsing`, `union_tag_invalid`, `too_short`,
  `too_long`, `timezone_offset`, the date, time, URL and JSON parsers' notes, Pydantic's own time zone, byte size,
  import path, base64 and card messages, an email validator's reason) are the rule alone. A key the input
  does not take, or a key of a mapping it takes, is named (in a GraphQL message or a `details` path) only when it is
  a GraphQL-style name of at most 64 characters, and so is a repeated query parameter or multipart part. Codes, statuses and the `details` shape are unchanged. See the
  [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **A GraphQL document of more than `GRAPHQL_MAX_DOCUMENT_LINES` lines (5000) is refused before it is parsed**
  (17tnw2bt9tb), with `bad_request`, on `POST /graphql` and for a WebSocket `subscribe`. 64 KiB of line breaks in a
  block string took more than twice the event-loop time of 64 KiB of text, and needed no sign-in. A long text sent as
  a variable is not counted. See the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).
- **A new password holding a control character or a lone surrogate is refused** (17tnw2bv697). Register, reset
  password, change password, accepting an invitation as a new account and `check_new_password` accepted NUL and the
  other control characters, and a lone surrogate passed to `check_new_password` ended in a `500` from the hasher.
  Now each answers `422 validation_error` with the one entry `password_invalid_character`, before and whatever the
  password policy. A password set before keeps signing in.
- **A refused setting never shows its value** (17tnw2bu8h7). `Settings(...)` raises a `ConfigurationError` that
  names each refused variable and the rule it broke, with no exception chained to it, instead of pydantic's
  `ValidationError`, whose text quoted the input (a password in a URL reached stderr and the logs). Bast's own
  messages no longer quote values either, and a `.env` that is not UTF-8 is refused without its content. `REDIS_URL` is read as redis-py reads it when the settings are created,
  so a URL it cannot read is refused by name; before, redis-py's error could quote the start of the password
  (`redis://u:pw#x@h` read as port `pw`). A URL with an `@` after the host is refused too: write an `@` in the password, a path or
  an option as `%40`. A message Bast did not write (a `Settings` subclass's validator, a library's error, a pydantic
  message that repeats part of the input) reads `is not a valid value`.
- **A rate limit keyed on a `Decimal` input groups equal values** (17tnw2bujnp): `RateLimit(by="input:<name>")`
  on a field that takes a `Decimal` counts by value, so `12.5`, `12.50` and `1.25E+1`, as numbers or strings,
  share one counter, as do `0`, `-0` and `0E+5`. Before, rewriting the number gave it a fresh counter.
- **orjson is gone** (17tnw2bu3tw). orjson 3.13.0, Bast's JSON library, has four advisories with no fixed
  release (PYSEC-2026-4403, -4404, -4405 and -4406: heap overflows in `dumps`, a key-hash collision and a
  use-after-free in `loads`), and Bast decoded request bodies with it. Every module now goes through one
  internal codec, `bast._json`, built on pydantic_core's `from_json` and `to_json` (already installed with
  Pydantic), so Bast no longer depends on orjson. What clients see is the same: the bytes of an answer, the
  refusals for text that is not JSON (`NaN`, `Infinity`, a number too large for a float, a byte order mark,
  invalid UTF-8), an integer past 64 bits read as a float, the last of a repeated key winning, and the
  `REQUEST_MAX_JSON_DEPTH` and `REQUEST_MAX_BYTES` limits, and an integer past 64 bits in a result written as
  its digits (as typed results already wrote it). Cache entries and rate-limit
  counters keep their keys (only exotic input values, such as dict keys `1` and `"1"` together, are spelled
  anew). CI now audits every dependency a user can install with pip-audit, so a new advisory fails the build.

- **Logged exceptions carry no message by default** (`LOG_EXCEPTION_MESSAGES`, 17tnw2bu3ac). An exception's
  text can quote a row, an email address or a token, so `bast.logging.JsonFormatter` and the new
  `bast.logging.TextFormatter` (the standard `logging.Formatter` otherwise) write each exception in a
  traceback as its qualified class and its frames (file, line, function) and leave out its message, its notes
  and the frames' source lines; causes, contexts and exception-group members alike. It is done in the
  formatter, so it holds for every door, the job runner, event handlers, mail and the app's own
  `log.exception` calls. `LOG_EXCEPTION_MESSAGES=true`, or a formatter's `exception_messages=True`, keeps the
  messages. The cache, rate-limit store and realtime Redis warnings now name the error's class, not its text,
  as Bast's other log calls already did. See [exception messages](https://bast.readthedocs.io/en/latest/deployment/observability/#exception-messages).
- **The realtime handshake's cookies are never given to caller steps** (17tnw2btzf0). A connection's
  credential is only ever its `auth` message's, even for a socket that a page on a CORS-allowed origin
  opens with the browser's cookies. No step of Bast's reads cookies; this keeps a cookie-reading credential
  step (new above) from signing a socket in.

## [2.0.0a1] - 2026-12-15

The first pre-release of Bast 2 on PyPI. Bast 2 is a rewrite: it shares the name, the `panther` command
and the Laravel inspiration with 1.x, and nothing else. An alpha may still change its public API; see
the [stability policy](https://bast.readthedocs.io/en/latest/project/stability/).

Install it pinned, `pip install "Bast[sqlite,auth]==2.0.0a1"`. A plain `pip install Bast` still installs
1.0.1 until 2.0.0 is released.

### Added

- **Define once, serve everywhere.** Models, actions and policies are declared once and served through
  one pipeline over REST, GraphQL (queries, mutations and subscriptions over WebSocket), a WebSocket
  door, and an MCP tool door for AI clients. Every door runs the same validation, authorization,
  tenancy, audit and events.
- **A small kernel with opt-in features:** `database`, `auth`, `organizations`, `audit`, `jobs`, `mail`,
  `storage`, `notifications`, `mcp`, `realtime`, `views`, `rate_limits`, `cache`, `reports`,
  `observability`, `ai` and `search`, each listed in `config/app.py`, with an extra (`Bast[auth]`, ...)
  for a feature that needs packages beyond the kernel.
- **Database:** async SQLAlchemy models, queries and Alembic migrations with a transaction per action,
  tested on PostgreSQL 16, MySQL 8.4, MariaDB 11.4, SQL Server 2022 and SQLite (oldest supported
  versions tested weekly); read-only actions refuse writes (and run in READ ONLY transactions on
  PostgreSQL).
- **Accounts and access:** users, sign-in with rotating refresh tokens, API keys (list, revoke, rotate),
  email verification, password reset, roles, invitations, organizations as tenants, personal MCP
  tokens, and `APP_KEY` rotation without signing everyone out.
- **Work outside the request:** background jobs on Redis with retries, sealed secret inputs and chunked
  commits; recurring jobs; mail through named mailers (SMTP, Mailgun, Resend, SES, failover);
  notifications by mail and in-app; file storage on local or S3-compatible disks with signed links.
- **Safety by default:** CORS closed by default, cross-site request checks, a request body cap, rate
  limits on every door, GraphQL depth, root-field, relation-load and connection limits, audit redaction
  of hidden fields, and secrets kept out of exception chains.
- **Pages:** server-rendered views with templates, static files and a cookie sign-in.
- **Operations:** JSON logs, OpenTelemetry traces and metrics, `GET /health` and `GET /ready`,
  `panther docker` (a Dockerfile and a Compose stack), and a cache with tenant- and policy-safe keys.
- **Testing:** `bast.testing`, a client that calls an action through every door, fakes for the queue,
  mail and disks, factories, and a pytest plugin.
- **The `panther` command:** new projects, generators, migrations, keys, roles, the server, the worker
  and the scheduler. `bast` is a deprecated alias.
- **Documentation** at [bast.readthedocs.io](https://bast.readthedocs.io/): a quickstart, a tutorial,
  feature guides, how-tos, the API reference and the known limitations.
- **Search** (the `search` feature): full-text search of the models that declare what to search in
  `Meta.search` (weighted text fields, filters, facets), on PostgreSQL, MySQL, MariaDB, SQL Server and SQLite, each
  with its own full-text index, or on the `memory` backend. `Model.search()` returns one hit per record, every word
  and phrase matching, with a snippet and match offsets, facet counts (at most 50 values each) and a cursor (at most
  1,000 hits deep, no total). `bast.search.search()` searches several models and merges them by reciprocal rank
  fusion. Every search is scoped as `list` is, organization first and then the policy scopes; the index is written
  in the record's own transaction. `panther search:migration` writes the search tables' migration, and
  `panther search:reindex` rebuilds the entries after a declaration change or raw SQL writes. Backends are
  pluggable (`bast.search.drivers`) and proved by `bast.testing.search.DriverSuite`. See
  [Search](https://bast.readthedocs.io/en/latest/features/search/).
- **`bast.jobs.Resumable`**: rows for `ctx.chunks` that keep a checkpoint of their own (`position`, `total`,
  `resume(checkpoint)`), such as a keyset over ids. The loop stores their position as each chunk commits, and a
  retry resumes from it, so rows deleted between attempts shift nothing. The search reindex reads its records
  this way.
- **The `ai` feature.** Named models from `config/ai.py`, each behind a provider's driver, called with
  `ai.generate`, `ai.extract` (a Pydantic type, with one corrective retry) and `ai.embed`. Each call checks a
  monthly spending limit first, retries temporary errors and rate limits inside a deadline, and records one
  usage row per attempt (counts, never content). `AI_MODEL` picks the default model and `AI_USAGE_LIMIT` is
  every organization's monthly limit; with `database`, `set_ai_limit` overrides it per organization, and is
  denied until the app registers the `ai_limits.set` policy. `ai.usage()` reads an organization's spending.
  Four errors, `AiLimitReached` (429), `AiUnavailable` (503), `AiRefused` (422) and `AiInvalidAnswer` (answered
  as an internal error), and `bast.settings.env()` for reading a key. `bast.testing.ai` has `fake_ai` and
  `DriverSuite`. No provider driver is built in yet (only the fake one); drivers come from the
  `bast.ai.drivers` entry-point group. Streaming, retrieval and agents are not part of this release. See
  [AI](https://bast.readthedocs.io/en/latest/features/ai/).
- **AI drivers are checked at startup.** `check_model` is a required member of the driver protocol
  (`bast.ai.driver.Driver`): it refuses a model id the provider does not serve, so a misconfigured model stops
  the app at boot instead of failing its first call. Startup refuses, with a `ConfigurationError` naming the
  provider, a driver that has no `check_model` of its own (a `Driver` subclass that inherits the protocol's empty
  body included), and a `check_model` that answers anything but `Capabilities` or `None`.
  `bast.testing.ai.DriverSuite` checks the refusal (`test_unknown_model_refused`; a driver that cannot check ids
  without a call overrides the suite's `unknown_model` fixture to return `None`), and the fake driver takes
  `known_models`.

### Changed

- Everything, compared with 1.x. Bast 1.x (Tornado and Orator) is not supported and has no upgrade
  path other than a rewrite of the application; see
  [Upgrading to 2.0 from 1.x](https://github.com/moluwole/Bast/blob/main/UPGRADE.md#upgrading-to-20-from-1x).
  The last 1.x source is at the [`v1-final`](https://github.com/moluwole/Bast/tree/v1-final) tag.
- Python 3.12 or newer is required.
- `search` is a reserved field name on every model, whether the `search` feature is on or not: `Model.search`
  is the search method, so a model with a field called `search` fails at class definition ("'search' is reserved
  by Bast").
- A GraphQL relation load the database refuses as busy (a lock wait that timed out, or a statement stopped at
  its bound) is answered `busy` for each of its rows, retryable, as the same refusal is for an action and for a
  subscription's load: the door asks the session provider (`translate_error`), as the pipeline does.

### Fixed

- A GraphQL document of more than one operation sent without `operationName` is refused, as GraphQL over HTTP
  asks: `POST /graphql` answers 400 `bad_request` ("This document has more than one operation: `operationName` must
  name the one to run"), and a WebSocket
  `subscribe` is answered `error` (`bad_request`), before an operation is picked, so nothing is validated, no
  policy is checked and no action runs. It ran the first operation of the document instead. A document of one
  operation still needs no `operationName`.

### Security

- JSON nested past `REQUEST_MAX_JSON_DEPTH` (64 levels of arrays and objects; a new setting, 1 to 200) is
  refused as malformed input before it is decoded, on every door: REST JSON bodies and multipart fields
  (`422 validation_error`), GraphQL over HTTP (`400 bad_request`), `/realtime` and `/graphql` WebSocket
  messages, and `/mcp` (`-32700`). A GraphQL body or `variables` nested about 100,000 levels deep, inside
  `REQUEST_MAX_BYTES`, was a `500 internal_error` with a traceback (Python's `json` raised `RecursionError`),
  and anyone could send it; a REST input nested 255 to 1024 levels deep was decoded, then failed as a `500`.
  A JSON body to `POST /graphql` must now be UTF-8 (`400` otherwise, as for any body Strawberry cannot parse):
  Python's `json` also took UTF-16 and UTF-32. A pagination cursor (`after`) nested deeply, or not UTF-8, is an
  invalid cursor (`422`) instead of a `500`. A text with more brackets than the cap (a list of a hundred
  objects, say) is scanned once before it is decoded, in time linear in its size.

- A GraphQL document's shape is bounded before it is validated, on `POST /graphql` and on a WebSocket
  `subscribe`: at most `GRAPHQL_MAX_TOKENS` tokens (1000; parsing stops at the first one over), at most
  `GRAPHQL_MAX_SELECTIONS` selections once its fragments are expanded (600), and at most `GRAPHQL_MAX_OVERLAPS`
  pairs of overlapping selections (1000: fields with one response name, fragment spreads, or a field and a
  spread, at one place). Over any of them the document is answered `bad_request` and not validated. An HTTP
  document is also capped before it is parsed, at `GRAPHQL_MAX_DOCUMENT_BYTES` (64 KiB), and a subscription
  sent over HTTP is refused after one parse instead of three. Validation errors are located in the document by
  bisection, not by a scan from its start per error, and GraphQL's "Did you mean" suggestions are only given with
  `DEBUG` on: each compared an unknown name with every name of its type, and they named the schema's fields.
  Validation runs on the event loop, and a crafted document of a few kilobytes (263 fragments spread into one
  selection) held it for a large part of a second. A real document past the defaults needs the setting raised.
- The GraphiQL page (`GRAPHQL_IDE`) does not keep its headers editor, where the bearer token or API key
  goes, in the browser's `localStorage`: header persistence is off, and the headers GraphiQL saves with each
  query in its history, favourites and tabs are dropped. Headers saved there by a development snapshot of
  `main` are removed the next time the page loads on that origin. A Strawberry release whose GraphiQL page
  Bast cannot change this way is refused when the app is built with `GRAPHQL_IDE` on (`ConfigurationError`).
- A GraphQL document with a syntax error is parsed once, not twice, on `POST /graphql` and on a WebSocket
  `subscribe`: Strawberry answered the error by parsing the document again and scanning it from its start to
  place the error, so a 64 KiB document with its error at the end held the event loop about twice as long. The
  error is unchanged: same message, same locations.

[Unreleased]: https://github.com/moluwole/Bast/compare/v2.0.0a1...HEAD
[2.0.0a1]: https://github.com/moluwole/Bast/releases/tag/v2.0.0a1
