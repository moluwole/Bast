# Add organizations to an existing app

The `organizations` feature gives every row an `organization_id` and confines each request to one
organization. On a project that already has data, turning it on is a data migration: the existing rows
and users have to go into an organization. `panther organizations:backfill` writes that migration. This
page runs it from start to finish.

## Before you start

- An app with `database`, `auth` and rows in its tables, with migrations applied (`migration:run`
  reports `Migrated to head`).
- **A backup of the database.** The migration changes every tenant table and drops the `user_roles`
  table. On MySQL and MariaDB it cannot be rolled back part-way, and the command warns you.
- A name for the organization that will own the existing data (for example your company or customer).

## Steps

1. **Turn the feature on** in `config/app.py`:

    ```python
    # config/app.py
    features = ["database", "auth", "organizations", "audit"]
    ```

2. **Do not run `migration:create`.** It refuses, because the existing rows would have no
   organization. It exits with code 2:

    ```text
    Error: Turning on organizations for existing tables needs a backfill: run 'panther organizations:backfill --name <organization name>'
    ```

3. **Write the backfill migration:**

    ```sh
    panther organizations:backfill --name "Acme"
    ```

    ```text
    Created migrations/versions/20261205_4a85e012b6c3_organizations_backfill.py
    Every existing row and user moves into the organization 'Acme' (acme).
    Review it, then run `panther migration:run`.
    ```

    `--slug` sets the slug; without it Bast makes one from the name. The migration creates the
    organization, adds `organization_id` to every tenant model's table, fills it with that organization,
    makes it `NOT NULL`, and makes every existing user a member. A user with no app-wide role becomes a
    `member`. A user with several becomes one role: `owner` if they held it, else `admin`, else the first
    by name. The migration prints that as it runs. Models marked `Meta.global_model = True` are left
    alone.

4. **Read the migration.** It is a normal Alembic file. Check the organization's name and that your
   tenant tables are all in it. Back up now if you have not.

5. **Run it:**

    ```sh
    panther migration:run
    ```

    ```text
    Migrated to head
    ```

6. **Update what talks to the app.**

    - Clients send `X-Organization: <id>` with each request, or the call acts in no organization and sees
      no organization data.
    - A user who registers from now on creates their own organization, as its `owner`. They send
      `organization_name` to `POST /api/auth/register`.
    - Scripts and seeds name the organization: `bast.context(actor=bast.system("seed"), org=1)`.
      See [Write scripts and seeds](scripts-and-seeds.md).
    - Anything that granted an app-wide role now grants one in an organization:
      `panther users:grant EMAIL ROLE --organization SLUG`. `POST /api/auth/roles` is gone in this mode.
    - Policies need no change: another organization's rows are `404` before any policy runs.

## Manage members afterwards

Owners and admins list the members of an organization with `POST /api/auth/members/list` and remove one with
`POST /api/auth/members/remove` and `{"user_id": 2}`. Removal ends that person's access to the organization on
their next request, without signing them out. See [Members](../features/organizations.md#members) for who can
remove whom. To cut someone off for a while instead, suspend them with `POST /api/auth/members/suspend` and
bring them back with `POST /api/auth/members/reinstate` ([suspending members](../features/organizations.md#suspending-members)).

## Verify

```sh
sqlite3 notes.db "select id, name, slug from organizations; select id, title, organization_id from notes"
```

```text
1|Acme|acme
1|Plan|1
```

Use `psql` or `mysql` the same way on those databases. Every existing row has `organization_id` 1.
Then call the API with a token and `X-Organization: 1`, and check that the old data is there. Without the
header the same call returns an empty list.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `migration:create` exits with code 2 and names the backfill | Expected. Run `panther organizations:backfill` instead |
| `Target database is not up to date. Run panther migration:run first.` | Apply the earlier migrations before writing the backfill |
| The data is there but the API returns nothing | The request has no `X-Organization` header, or names another organization |
| 403 `You are not a member of this organization` | The user is not a member of the organization in the header |
| You want to go back | Undoing the backfill (`migration:rollback`) refuses if other organizations already hold rows. Restore your backup instead |

## Related

- [The organizations feature](../features/organizations.md)
- [Tenant isolation](../architecture/tenant-isolation.md)
- [Manage API keys and roles](api-keys-and-roles.md)
- [Testing auth, policies and tenancy](../testing/auth-and-tenancy.md#organization-isolation)
