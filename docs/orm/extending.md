# Sharing and extending models

After this page you can give several models the same fields, and add your own fields to Bast's `User`, `Organization`,
`Membership` and `Invitation`.

## Give several models the same fields

Put the fields in an **abstract model**. It has no table. Each model that inherits it gets the fields in its own
table:

```python title="Model"
from bast import Model, field


class Named(Model, abstract=True):
    name: str = field(max_length=100)
    archived: bool = False


class Notebook(Named):
    color: str = field(default="blue", max_length=20)


class Tag(Named):
    pass
```

Rows in `Notebook`:

| id | name | archived | color |
|---|---|---|---|
| 1 | Home | False | blue |
| 2 | Old work | True | red |

Rows in `Tag`:

| id | name | archived |
|---|---|---|
| 1 | urgent | False |

Use the models as if you had written the fields in each. Inherited fields come first:

```python title="Query"
notebooks = await Notebook.where(archived=False).get()
```

```python title="Response"
[
    Notebook(id=1, name="Home", archived=False, color="blue"),
]
```

`Notebook` and `Tag` share no rows. The tag called "urgent" is not a notebook:

```python title="Query"
count = await Notebook.where(name="urgent").count()
```

```python title="Response"
0
```

An abstract model has nothing to query:

```python title="Query"
count = await Named.query().count()
```

```text title="Response"
ConfigurationError: Named is an abstract model: it has no table; declare a concrete subclass
```

- A model can inherit several abstract models: `class Product(Named, Priced)`.
- An abstract model can inherit another one. Write `abstract=True` on each.
- A relation in an abstract model gives each child its own column. It cannot point **at** an abstract model.
- `SoftDelete`, `UserStamps`, `AppendOnly` and `ChangeLogged` are abstract models that Bast gives you. See [Soft delete and
  stamps](../how-to/soft-delete-and-stamps.md), [Keep rows that never change](../how-to/append-only.md) and
  [Change log](../how-to/change-log.md).

## Share the settings too

Each option in `Meta` is inherited on its own. A child changes only those it names:

```python title="Model"
from bast import Check, Index, Model, field


class Priced(Model, abstract=True):
    price: int = 0

    class Meta:
        indexes = [Index("price")]
        checks = [Check("price >= 0", name="price_positive")]


class Product(Priced):
    name: str = field(max_length=100)

    class Meta:
        indexes = [Index("name")]


class Service(Priced):
    title: str = field(max_length=100)
```

Rows in `Product`:

| id | price | name |
|---|---|---|
| 1 | 5 | Mug |

`Product` has both indexes, and the check of `Priced`:

```python title="Query"
await Product(name="Lamp", price=-1).save()
```

```text title="Response"
InvalidInput: This Product conflicts with existing data or is missing a required value
```

- **`indexes` and `checks` add up.** A child cannot drop one that it inherits.
- **Any other option is replaced** by the nearest class that sets it.
- **`table` and `plural` belong to one model.** An abstract model cannot set them, because its children would share a
  table.

!!! warning "`global_model` is inherited too"
    When the `organizations` feature is on, an abstract model with `global_model = True` makes every child global: its
    rows are then **seen by every organization**. If a child must stay apart, set `global_model = False` in its own
    `Meta`.

## Add fields to `User`

`User` is Bast's own model, so you cannot edit or inherit it. Declare your fields in an abstract model, for example in
`models/accounts.py`:

<!-- features: auth -->
<!-- extend: User=AccountFields -->
```python title="Model"
from bast import Model, field
from bast.auth.models import User


class AccountFields(Model, abstract=True):
    is_test: bool = False
    phone: str | None = field(default=None, max_length=32)
```

Then do two things:

1. In `app.py`, import both classes (`from bast.auth.models import User` and `from models.accounts import
   AccountFields`), and hand them to your app: `Bast(..., model_extensions={User: AccountFields})`.
2. Make and run a migration, as for any new field.

The fields are now fields of `User`.

Rows in `User`:

| id | name | is_test | phone |
|---|---|---|---|
| 1 | Ada | False | None |
| 2 | Bob | True | None |

```python title="Query"
users = await User.where(is_test=True).get()
```

```python title="Response"
[
    User(id=2, name="Bob", is_test=True, phone=None),
]
```

```python title="Query"
user = await User.find_or_fail(1)
user.phone = "555-0100"
await user.save()
```

```python title="Response"
User(id=1, name="Ada", is_test=False, phone="555-0100")
```

(A user has more fields, such as `email`. They are left out here.)

- Each field needs a default, or `| None`. Bast makes users itself, when someone registers, and does not know your
  fields.
- Your action that returns a `User` sends your fields too. Mark a private one `hidden=True`. Bast's own answers, such
  as that of `login`, do not have them.
- Your type checker does not know the new fields. Write `cast(AccountFields, user).phone`.

## Add a method or a property to `User`

Write it in the same abstract model. It then works on every user:

<!-- features: auth -->
<!-- extend: User=AccountFields -->
```python title="Model"
from bast import Model, field
from bast.auth.models import User


class AccountFields(Model, abstract=True):
    phone: str | None = field(default=None, max_length=32)

    @property
    def masked_phone(self) -> str:
        return "no phone" if self.phone is None else f"...{self.phone[-4:]}"

    async def forget_phone(self) -> None:
        self.phone = None
        await self.save()
```

Rows in `User`:

| id | name | phone |
|---|---|---|
| 1 | Ada | 555-0100 |

```python title="Query"
user = await User.find_or_fail(1)
user.masked_phone
```

```python title="Response"
"...0100"
```

```python title="Query"
user = await User.find_or_fail(1)
await user.forget_phone()
user.masked_phone
```

```python title="Response"
"no phone"
```

- **It is not in any answer.** Bast sends fields only. To send a property, return it from your action.
- **Your type checker needs a hint**, as for the fields: `cast(AccountFields, user).masked_phone`, or
  `if isinstance(user, AccountFields):`. In a method, `cast(User, self).email` reads a field of Bast's own.
- **You cannot replace what `User` has**, such as `save` or `email`. The app does not start, and the error names it. If a later
  version of Bast adds a name that you use, you get the same error after the upgrade: rename yours.
- **`__str__` and `__repr__` are the only special methods you can write.** Another one, such as `__eq__` or `__len__`, would
  change how Python treats every user. Leave private data out of these two: an error message can quote a record, and it
  can end in a log.
- **Set up one app at a time in one process**, as in tests. Building an app changes the class `User` itself, so do not
  build two in two threads.

## Add fields to an organization, a member or an invitation

`Organization`, `Membership` and `Invitation` take fields the same way. A **membership** is one user in one
organization, so it is the place for what is true of a person only there. Hand them over together: `Bast(...,
model_extensions={User: AccountFields, Organization: OrganizationFields})`.

<!-- features: auth organizations -->
<!-- extend: Organization=OrganizationFields -->
```python title="Model"
from bast import Check, Model
from bast.organizations.models import Organization


class OrganizationFields(Model, abstract=True):
    seats: int = 5

    class Meta:
        checks = [Check("seats >= 1", name="seats_positive")]
```

<!-- as: user 1 org 1 -->
```python title="Query"
organization = await Organization.find_or_fail(ctx.organization_id)
organization.seats = 10
await organization.save()
```

```python title="Response"
Organization(id=1, name="Acme", seats=10)
```

`ctx` is the context your action gets. It has no organization when the action's policy is `public`. These four models
are shared by all organizations, and **Bast does not filter their queries**. Always name the organization, as here, or
as in `Membership.where(organization_id=ctx.organization_id)`.

## Link a member to some of an organization's records

Say each member works on some projects, but not all. Bast has no many-to-many relation, so make a model for the link,
with one row for each pair:

<!-- features: auth organizations -->
```python title="Model"
from bast import Index, Model, field
from bast.organizations.models import Membership


class Project(Model):
    name: str = field(max_length=100)


class MemberProject(Model):
    membership: Membership | None = field(on_delete="set_null")
    project: Project

    class Meta:
        indexes = [Index("membership_id", "project_id", unique=True, name="uq_member_projects_pair")]
```

Rows in `User`:

| id | name |
|---|---|
| 1 | Ada |

Rows in `Membership`:

| id | user_id | organization_id | role |
|---|---|---|---|
| 1 | 1 | 1 | member |

Rows in `Project`:

| id | name |
|---|---|
| 1 | Website |
| 2 | Shop |

Rows in `MemberProject`:

| id | membership_id | project_id |
|---|---|---|
| 1 | 1 | 2 |

To list what a member works on, read the links, then the projects:

<!-- as: user 1 org 1 -->
<!-- statements: 2 -->
```python title="Query"
links = await MemberProject.where(membership_id=1).limit(100).get()
projects = await Project.where(id__in=[link.project_id for link in links]).get()
```

```python title="Response"
[
    Project(id=2, name="Shop"),
]
```

Bast looks up each link before it saves it. A membership of another organization is refused as if it did not exist:

<!-- as: user 1 org 1 -->
```python title="Query"
link = MemberProject(membership_id=99, project_id=1)
await link.save()
```

```text title="Response"
InvalidInput: membership_id: no Membership with id 99
```

- Keep `| None` and `on_delete="set_null"` on the link to `Membership`. Without them, a member who has links cannot be
  removed.
- The unique index stops the same pair from being stored twice.
- For projects chosen when someone is invited, make the same kind of model with `Invitation`.
- Put the link in your own model, as here, not in the extension. `project: Project | None` on `MembershipFields` is
  refused when the app starts, because every organization shares that table.

## What is refused, and when

Bast checks all this when your app starts, or when Python reads the model. So a mistake shows at once, and not when a
user finds it.

A model that has a table cannot be inherited:

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)


class Reminder(Note):
    minutes: int
```

```text title="Error"
ConfigurationError: Reminder: subclassing another model is not supported
```

A plain class cannot hold fields. Bast would have to leave them out:

```python title="Model"
from bast import Model, field


class Stamps:
    source: str


class Note(Stamps, Model):
    title: str = field(max_length=200)
```

```text title="Error"
ConfigurationError: Note: mixin Stamps declares field(s) source, which would not become columns: declare it as class Stamps(Model, abstract=True)
```

A field is declared once. A child cannot give it another type or other options:

```python title="Model"
from bast import Model, field


class Named(Model, abstract=True):
    name: str = field(max_length=100)


class Tag(Named):
    name: str = field(max_length=20)
```

```text title="Error"
ConfigurationError: Tag.name: declared differently by Named and Tag; a field is declared once
```

A new field on `User` needs a value for the users that Bast makes:

<!-- features: auth -->
<!-- extend: User=AccountFields -->
```python title="Model"
from bast import Model, field
from bast.auth.models import User


class AccountFields(Model, abstract=True):
    phone: str = field(max_length=32)
```

```text title="Error"
ConfigurationError: User.phone (from AccountFields): an extension field must be nullable or have a default, because Bast creates User rows itself
```

More rules for the fields you add to Bast's models:

| You may not | Why |
|---|---|
| Use a name the model already has | It would change what Bast stores there |
| Add `organization_id` | The model is shared, or has one already |
| Set anything in `Meta` but `indexes` and `checks` | The rest belongs to Bast's model |
| Write a `Check` on one of Bast's own columns | It could refuse what Bast itself writes |
| Point at a model of one organization | See [the link above](#link-a-member-to-some-of-an-organizations-records) |
| Use `on_delete="cascade"` | To delete one record would delete users or organizations |
| Inherit `ChangeLogged`, `SoftDelete`, `CreatedBy`, `UserStamps` or `AppendOnly` | Only their fields would be added, not what they do |
| Give a method, a property or a constant a name the model has | It would change how Bast works |
| Write a special method other than `__str__` and `__repr__` | It would change how Python treats every record |
| Inherit `abc.ABC`, `Protocol` or a generic class | `User` cannot take what they add. Leave them out: the methods work without |
| Leave out the type of a `field(...)` | It would not become a column |

For example, this app would think that changes to its users are recorded:

<!-- features: auth audit -->
<!-- extend: User=AccountFields -->
```python title="Model"
from bast import ChangeLogged
from bast.auth.models import User


class AccountFields(ChangeLogged, abstract=True):
    is_test: bool = False
```

```text title="Error"
ConfigurationError: AccountFields: an extension cannot be ChangeLogged: it adds to User and never changes how it works, so changes to User would not be recorded; inherit Model instead, and call record_event() (the audit feature) where your code changes one; what Bast's own actions change is still not recorded
```

A constant or a nested class in the abstract model works on the user too: `user.MAX`. It cannot have the name of something
`User` has: `is_active = False` would not change that field.

## Add a field to a table that has rows

`panther migration:create` writes the new columns. For a `bool`, an `int`, a `Literal` or a `str` with a `max_length`,
the default of an extension field also goes into the migration, so users who are already there get it. For any other
type, such as a `Decimal` or a date, use `| None`, or fill the rows as in [When one value will not
do](migrations.md#when-one-value-will-not-do). The command warns you when that is needed.

If you take a field away, the next migration drops its column and all its values.

## Next

- [Migrations and databases](migrations.md): bring the new fields to a database that is in use.
- [Organizations](../features/organizations.md): members, roles and invitations.
- [What a query leaves out](hidden-rows.md): shared models, and models of one organization.
