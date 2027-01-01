# Soft delete and stamps

A soft delete marks a row deleted instead of removing it. The row stays in the table, and every read Bast
makes on your behalf skips it. This page turns soft delete on for a model, reads deleted rows back, restores
and force-deletes one, and says what a soft delete does to unique fields, references and search. It also
covers the `DELETE_MODE` setting, the stamps that record which user created or last changed a
row, and what a soft delete does to Bast's own `User`, `Organization` and `Membership`.

## Before you start

- An app with the `database` feature on.
- Import `SoftDelete` from `bast`. The stamps, `CreatedBy` and `UserStamps`, also need the `auth`
  feature. Import them from `bast` or `bast.auth`.
- Adding the mixin to a model whose table already has rows needs a migration. See
  [Add it to an existing table](#add-it-to-an-existing-table).

## Turn it on for a model

1. **Inherit `SoftDelete` before `Model`.** The model gets an `is_deleted` column, false for every new row:

    ```python
    from bast import Index, SoftDelete, field


    class Product(SoftDelete):
        name: str = field(max_length=200)
        sku: str = field(max_length=40, unique=True)
    ```

    `is_deleted` is read-only and hidden on every door: a client cannot set it, and never sees it. A deleted row
    is simply not there.

2. **Compose it on an abstract base to share it between models.** The base can add columns of your app's own
   beside it, such as an `is_test` flag that marks sample rows:

    ```python
    from bast import Model, SoftDelete


    class Base(SoftDelete, Model, abstract=True):
        is_test: bool = False


    class Order(Base):
        reference: str
    ```

    Every model built on `Base` has both columns, `NOT NULL`. `is_test` is an ordinary field: any caller allowed
    to create or update a row can set it on every door, and Bast gives it no behaviour. If anything depends on
    it, declare it `field(default=False, read_only=True)` or check it in a policy.

## Delete, restore and force delete

3. **Call `delete()`, or one of the three explicit methods.** `delete()` follows `DELETE_MODE`. By default
   (`hard`, `bast.settings.DEFAULT_DELETE_MODE`) it removes the row; set `DELETE_MODE=soft` to make it soft-delete
   (see [DELETE_MODE](#delete_mode)). The explicit methods do what they say under either mode:

    ```python
    async def examples(product: Product) -> None:
        await product.delete()        # a hard delete by default; a soft delete under DELETE_MODE=soft
        await product.soft_delete()   # is_deleted = True, saved, whatever DELETE_MODE says
        deleted = await Product.with_deleted().where(id=product.id).first()
        assert deleted is not None
        await deleted.restore()       # is_deleted = False, saved
        await deleted.force_delete()  # the row is removed from the table
    ```

    A `Query` has no `find`: that is a classmethod of the model, and it hides deleted rows. To restore, find the
    row through a query that includes it, as above.

    - `soft_delete()` and `restore()` are ordinary saves. The organization checks and a read-only context's
      refusal apply as for any save.
    - Calling `soft_delete()` on a row that is already deleted, or `restore()` on a live one, does nothing: no
      write and no event. The same goes for a second call.
    - A row that has never been saved cannot be soft-deleted or restored. Bast refuses it.
    - `force_delete()` removes the row and fires `on_delete`, as `delete()` does on a model without the mixin.
    - The record you restore has to be found first, with `with_deleted()` or `only_deleted()`, because a plain
      `find` no longer sees it.

4. **Know the events.** A soft delete sends `deleted` to realtime subscribers, so a live list drops the row. A
   restore sends `created`, so the row comes back. Neither sends `updated`. A `force_delete()` of a live row
   sends `deleted`. A `force_delete()` of a row that was already soft-deleted sends nothing more: its deletion
   was announced when it was flagged. A save of a row that stays deleted sends nothing, because no subscriber
   can see it.

## Read deleted rows

5. **Every scoped read hides deleted rows.** That covers `get`, `find`, lists, `count`, `aggregate` and
   `paginate`, a lookup by public id, and every door: REST, GraphQL, MCP, the WebSocket and internal calls. On a
   door, a deleted row answers not found, the same as a row that never existed. A has-many relation leaves out
   deleted children. [Search](../features/search.md) drops the row's entry on a soft delete and writes it again
   on a restore, and realtime delivery treats a deleted row as gone. The filter applies to system actors too,
   and no policy scope can widen it.

6. **Opt back in with `with_deleted()`, `only_deleted()` or `alive()`.** Each is on the model and on a query:

    ```python
    async def reads() -> None:
        live = await Product.query().get()                       # live rows: the default
        same = await Product.alive().get()                       # the same, said out loud
        everything = await Product.with_deleted().get()          # live and deleted
        trash = await Product.only_deleted().where(name="Mug").get()
        counted = await Product.query().with_deleted().count()   # also on a query, so they chain
        print(len(live), len(same), len(everything), len(trash), counted)
    ```

    A model without `SoftDelete` has none of these: `Note.with_deleted()` is an `AttributeError`. On a query,
    `Note.query().with_deleted()` and `only_deleted()` raise `ConfigurationError` naming the model, and `alive()`
    changes nothing.

7. **A belongs-to to a deleted parent loads `None`.** The child's own key is unchanged, and so is the public key
   it shows. The row still points at the parent, so a restore brings the relation back. This is what Bast
   already does for a parent a policy scope hides.

## DELETE_MODE

8. **Choose what `delete()` does.** `DELETE_MODE` is `soft` or `hard`, read from the environment or `.env` like
   every setting. A value other than those two stops the app at start-up. Bast reads it each time `delete()`
   runs, so a test can change it.

    ```python
    from bast import Settings
    from bast.settings import DEFAULT_DELETE_MODE

    assert Settings().delete_mode == DEFAULT_DELETE_MODE  # "hard"
    assert Settings(delete_mode="soft").delete_mode == "soft"
    ```

    - `hard` is the default (`bast.settings.DEFAULT_DELETE_MODE`), so existing apps keep today's behaviour: a plain
      `delete()`, and every door's delete, removes the row, on every model, the built-in `User`, `Organization`
      and `Membership` included. `soft_delete()` and `restore()` still work, and rows they flag stay hidden.
    - Set `DELETE_MODE=soft` to make plain deletes soft on the models that opted in.
    - The delete every door generates calls `delete()`, so it follows the setting on REST, GraphQL, MCP and the
      WebSocket. The answer and the audit entry do not change.
    - A model without `SoftDelete` always hard-deletes, whatever the mode. Setting `soft` while some models have
      no mixin is not an error.

## Unique fields

9. **A plain `unique=True` keeps counting deleted rows.** This holds on all five databases. A deleted product's
   `sku` cannot be used again, and a restore can never collide with a newer row. For `Product` above, creating a
   second product with a deleted one's `sku` fails with the usual unique refusal.

10. **Free the value with a partial unique index.** To let a new row take a deleted row's value, drop
    `unique=True` and declare a unique index over live rows only. On PostgreSQL, SQLite and SQL Server:

    ```python
    from bast import Index, SoftDelete, field


    class Part(SoftDelete):
        sku: str = field(max_length=40)

        class Meta:
            indexes = [
                Index(
                    "sku",
                    unique=True,
                    where={"postgresql": "is_deleted = false", "sqlite": "is_deleted = 0", "mssql": "is_deleted = 0"},
                ),
            ]
    ```

    A deleted part's `sku` can now be used again. If you then restore the old row while a live one holds the
    value, the restore is refused as a unique violation (`InvalidInput`).

    **MySQL and MariaDB have no partial unique index**, and Bast refuses to create the table when one is
    declared. There, a unique value held by a soft-deleted row can never be reused: either delete the row for
    real with `force_delete()`, or leave the field without a unique constraint and check it yourself.

11. **Public ids are never reused.** A public id is unique across the whole table, deleted rows included. On
    every door, a deleted row's public id answers not found.

## References and foreign keys

12. **A new reference to a deleted row is refused.** Writing a reference to a soft-deleted tenant
    target, or through a door that resolves a public id, is refused as for a row that does not exist.

13. **A soft delete does not cascade.** It is an update of the row's own flag. `on_delete` does not fire:
    `SET NULL` references stay set and `CASCADE` children stay. Soft-delete the children yourself if they should
    go too. `force_delete()` fires `on_delete`, as a delete always has.

## Add it to an existing table

14. **Generate a migration.** Adding `SoftDelete` to a model that already has a table is an ordinary
    autogenerate: a `NOT NULL` column with a false server default, so every row already there becomes a live row.
    Run `panther migration:create` and `panther migration:run` as for any model change. A second autogenerate is
    empty.

    A column of your own, such as `is_test: bool = False`, gets no database default, so `panther
    migration:create` warns that the rows already there need a value. Give it one in the revision before you
    run it: `sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.false())`.

## Stamps

A stamp records which user wrote a row. `CreatedBy` adds `created_by`, for rows that never change once written,
such as the entries of an [append-only](append-only.md) model. `UserStamps` adds `created_by` and `updated_by`. Each is a nullable belongs-to to
Bast's built-in `User`, with `on_delete="set_null"`.

15. **Compose the stamps with the other mixins on an abstract base.** Here one base is shared by every
    business model, with a global child and a tenant child:

    ```python
    from bast import SoftDelete, UserStamps, field


    class Tracked(SoftDelete, UserStamps, abstract=True):
        """Soft delete and both stamps, for every business model."""


    class Supplier(Tracked):
        name: str = field(max_length=200)

        class Meta:
            global_model = True


    class Invoice(Tracked):
        number: str = field(max_length=40)
    ```

    `Supplier` is shared by every organization and `Invoice` belongs to one. Both are stamped the same way.

16. **Know what the stamps record.** Bast sets them when the row is written, however the write reached the
    database: `save()`, a soft delete, a restore or a commit.

    - A new row's stamps take the acting user's id.
    - A save that changes a saved row moves `updated_by` to the acting user. A soft delete and a restore are
      changes. A save that changes nothing writes nothing, and `updated_by` stays.
    - Only a user is recorded. `updated_by` names the last *user* to change the row. NULL means the last change
      came from a job the system queued (the scheduler, or `system("dispatch")`), an API key or the system. The
      [audit log](../features/audit.md) records which.
    - A job runs as the actor that queued it. A job a user queued is stamped with that user, as their own save
      would be.
    - So a script that runs as the system (`bast.system(...)`) and edits stamped rows sets their `updated_by` to
      NULL. Run it as the user it acts for to keep a name there.

17. **Set a stamp yourself when you need to.** App code may set `created_by` on a new row, and `updated_by` on
    the save where it changes it. Bast keeps both. The next save that does not set `updated_by` moves it again.

    ```python
    from bast.auth import User


    async def import_supplier(name: str, clerk: User) -> Supplier:
        supplier = Supplier(name=name, created_by=clerk)  # kept: Bast fills only a stamp you left unset
        await supplier.save()
        return supplier
    ```

    `None` means two things. On a new row, a stamp set to `None` means "fill it in": Bast fills it with the
    acting user, or leaves it NULL when there is none. On a saved row, an `updated_by` you set to `None` is kept
    as NULL.

18. **The doors never take a stamp.** The create and update input of every door, and `Model.input_model()`,
    leave the stamps out. A client that sends one gets the answer any unknown field gets, on REST, GraphQL, MCP,
    the WebSocket and internal calls alike. Output shows `created_by_id` and `updated_by_id`: the user's id, or
    the user's public id when `User` has one. The user's other columns are never shown.

19. **Deleting the user.** Hard-deleting the user (`force_delete()`) sets its stamps to NULL. Soft-deleting the
    user leaves them as they are, so a restored user is still named on the rows they wrote. The rows of Bast's
    own that reference a user, and yours without an `on_delete`, follow no delete rule, so the hard delete can be
    refused: see [the built-in models](#the-built-in-models). On an [append-only](append-only.md#record-who-created-a-row)
    model a stamp is `restrict` instead, so a user it names cannot be hard-deleted.

20. **A stamp of the wrong shape is refused.** Overriding `created_by` or `updated_by` with anything but a
    nullable belongs-to to Bast's built-in `User`, with `on_delete="set_null"`, raises `ConfigurationError`
    when the class is defined. An app model that is also called `User` is refused as a stamp's target.

    ```python
    from bast import ConfigurationError, UserStamps, field
    from bast.auth import User

    try:

        class Shipment(UserStamps):
            reference: str
            created_by: User = field(on_delete="cascade")  # not nullable, and not set_null

    except ConfigurationError as error:
        print(error)  # Shipment.created_by: declared differently by CreatedBy and Shipment; ...
    ```

21. **Add them to an existing table with a migration.** The stamps are nullable columns, so rows already there
    get NULL. Run `panther migration:create` and `panther migration:run`.

## The built-in models

Bast's own `User`, `Organization` and `Membership` are `SoftDelete` models. Each has an `is_deleted` column.
`Invitation` is not one. You cannot add `SoftDelete`, `CreatedBy` or `UserStamps` to a built-in model through an
[extension](../models.md#adding-fields-to-basts-own-models): the app refuses to start.

22. **They hard-delete unless you choose soft.** `DELETE_MODE` is `hard` by default
    (`bast.settings.DEFAULT_DELETE_MODE`). A plain `delete()` of one of these rows, and the built-in
    `remove_member` action, remove the row unless your app sets `DELETE_MODE=soft`. `soft_delete()`, `restore()`
    and `force_delete()` always work:

    ```python
    from bast.auth import User


    async def close_account(user_id: int) -> None:
        user = await User.find_or_fail(user_id)
        await user.soft_delete()  # whatever DELETE_MODE says


    async def reopen_account(user_id: int) -> None:
        user = await User.only_deleted().where(id=user_id).first_or_fail()
        await user.restore()
    ```

23. **A soft-deleted user is refused everywhere.** The account:

    - cannot sign in, refresh a token, use an access token or an MCP token, or request or complete a password
      reset or an email verification;
    - gets the same answer an inactive account gets: "Invalid email or password" at sign-in, "Invalid or
      expired refresh token", "Invalid or expired access token", "Invalid MCP token", a reset or verification
      request that answers `ok` and mails nothing, and "This account is disabled" for an invitation;
    - cannot complete a password reset with a token it already holds: the token is spent, so the answer is
      "Invalid or expired reset token". Here it differs from an inactive account, which can still complete one;
    - has its credentials revoked at once: its browser sessions, refresh tokens, open password resets, email
      verification links and MCP tokens. The invitations it sent that nobody has accepted are deleted, in every
      organization, so none is a way back in. Its open realtime connections close.

    A restore gives none of these back: it revokes them again, so nothing the user held before works, however
    the user was deleted. The user signs in again with their password.

    The rest of Bast treats the user as gone, too:

    - **The email address stays taken** until `force_delete()` removes the row, on every database. Registration
      answers `EMAIL_TAKEN`, and an email change to the address goes no further than one to a live user's
      address. `force_delete()` of a user is refused while a refresh token,
      password reset, email verification link, role, membership, MCP token, browser session or in-app
      notification, or any row of your own that references it without an `on_delete`, still references it. A soft
      delete leaves all of these rows in place. Delete them first.
    - **The user drops out of member lists, owner counts and notifications.** `list_members` leaves them out,
      they do not count as the owner an organization must keep, and `notify` skips them as it skips an inactive
      user.
    - **A user flagged by raw SQL** is still refused at the next request, because every account check reads the
      flag. Raw SQL runs no hook, though, so nothing is revoked while the user is deleted. A later `restore()`
      revokes it all, so the old credentials still never come back.

24. **A soft-deleted organization is unreachable.**

    - Its members and API keys are refused on every door with the configured `ORGANIZATION_REFUSAL`, so its
      rows cannot be reached. Open realtime connections in it close at once.
    - Its API keys are kept, and refused while it is deleted. So are its members' sessions, refresh tokens and
      MCP tokens there. A restore turns them all back on at once, as they were, with its memberships.
    - To restore it without its old API keys and MCP tokens working, delete them before the restore. No door can
      do this, because every caller acting in a deleted organization is refused, so do it in code that runs as
      the system:

      ```python
      from bast import context, system
      from bast.auth import ApiKey
      from bast.mcp.tokens import McpToken
      from bast.organizations import Organization


      async def restore_without_old_keys(organization_id: int) -> None:
          async with context(actor=system("restore"), org=None):
              organization = await Organization.only_deleted().where(id=organization_id).first_or_fail()
              for key in await ApiKey.where(organization_id=organization_id).get():
                  await key.delete()
              for token in await McpToken.where(organization_id=organization_id).get():
                  await token.delete()
              await organization.restore()
      ```

      Leave out the `McpToken` loop in an app without the `mcp` feature. Issue new keys after the restore.
    - Under `ORGANIZATION_REFUSAL=forbidden`, an API key of a deleted organization gets "This API key's
      organization has been deleted". Only a holder of the key sees it. Under `not_found` the answer is the
      usual one.
    - Its invitations are no longer accepted. The answer is "Invalid or expired invitation", the same as for an
      unknown one, and nothing is written.
    - The scheduler skips its per-organization fires. The job runner refuses its queued jobs and durable events,
      and parks them as denied. They stay denied after a restore and are not queued again. Fires after the
      restore run as usual.
    - A notification sent in it, with `organization=` or as the context's organization, writes and sends
      nothing on any channel, mail included. It is skipped quietly, as a notification with no recipients is.
    - Its slug stays taken until `force_delete()`. `force_delete()` of an organization is
      refused while a membership, invitation, API key, MCP token, in-app notification or audit
      entry, or any row of your own that references it without an `on_delete`, still references it. That includes
      every row of your tenant models, whose `organization_id` has no ON DELETE. Delete them first.

25. **A soft-deleted membership loses access at the next request.** The member's MCP tokens in that
    organization are deleted, the unaccepted invitations there to the member's address and the ones the member
    sent are cancelled, as `remove_member` does, and their realtime connections there close at once. A restore
    brings no invitation back. Under `DELETE_MODE=soft`,
    `remove_member` soft-deletes the row. Re-adding the member, by an accepted invitation, by
    `panther users:grant --organization` or from your code with `bast.organizations.add_member`, restores the same
    row (same id and public id) with the new role, an active status and a new join date, overwriting the old ones
    (the `member.removed` event carries the removed role). A plain new `Membership(...).save()` for a user who
    has a row there, removed or live, is refused with one 422, the same for both: use `add_member`. A suspension
    from before the removal does not come back, and neither do the old MCP tokens. A
    `restore()` of the row itself also deletes the member's MCP tokens there, cancels the unaccepted invitations
    there to and from the member, and sets a new join date, so a membership flagged by raw SQL comes back with no
    old token or invitation working.

26. **Delete rules apply only on a hard delete** (`force_delete()`, or `delete()` under `hard`), as step 13
    says. When a parent is hard-deleted, a `cascade` child that is itself a `SoftDelete` model is hard-deleted
    with it.

## Limits

- **Bast's own integrity reads are not filtered.** The statements that emulate `on_delete` and refuse to delete
  a row that is still referenced see every row, deleted or not, because they must.
- **A plain integer id to a deleted global row is accepted.** App code that writes `category_id = 7` for a
  deleted global `Category` is not refused. Only tenant targets, and doors that resolve a public id, refuse a
  deleted target.
- **A reference written in the same flush that soft-deletes its target is accepted.**
- **A soft delete does not cascade.** See above.
- **There are no restore or force-delete door actions.** The doors expose the generated delete only. Write an
  [action](../actions.md) that calls `restore()` or `force_delete()` where you need one.
- **Concurrent restores and re-adds of one membership race.** The last role written wins.
- **A stale record writes a deleted row.** If you load a record, another writer soft-deletes its row, and you then
  change and `save()` your copy, the save goes through: the deleted row holds your change, nothing is refused, and
  realtime may send an `updated` for a row nobody can see. This is the same lost update any stale save makes. Read
  the record again before a save that must not touch a deleted row.
- **`is_deleted` needs no index.** Every tenant query already filters on the indexed `organization_id` first, and
  `is_deleted = false` is a cheap filter on the rows that finds. An index on the flag alone is never used. If a
  tenant model keeps many more deleted rows than live ones, a partial index over live rows serves its lists best.
  Bast puts `organization_id` first in a tenant model's index, so this one is `(organization_id, id)` over live
  rows (PostgreSQL, SQLite and SQL Server; MySQL and MariaDB have none):

    ```python
    from bast import Index, SoftDelete, field


    class Ticket(SoftDelete):
        title: str = field(max_length=80)

        class Meta:
            indexes = [
                Index("id", where={"postgresql": "is_deleted = false", "sqlite": "is_deleted = 0", "mssql": "is_deleted = 0"}),
            ]
    ```
- **A soft delete of a user can deadlock with a refresh of the same account** made at the same moment. The
  database detects it, and one side fails cleanly with nothing half done. Retry it.
- **Your own MCP caller steps must check the organization.** When an app's own MCP caller steps resolve an API
  key, Bast trusts them for its organization, so they must refuse a key of a soft-deleted organization
  themselves.
