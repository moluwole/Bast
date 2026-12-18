"""Opt-in model mixins recording which user created a row (`CreatedBy`) and which user last changed it (`UserStamps`).

    class Product(UserStamps):
        name: str

    product.created_by_id   # the user who created it, or None
    product.updated_by_id   # the user whose save last changed it, or None

The stamps are set at the flush (`bast.models.persistence`), so every write is stamped however it reached the
session (`save()`, an autoflush, a commit, a hook), on global and tenant models alike:

- A new row's stamp that is unset takes the acting user's id: `created_by`, and `updated_by` with `UserStamps`.
- A saved row's `updated_by` moves on every save that changes it (`session.is_modified`): a soft delete and a restore
  are changes. A save that changes nothing writes nothing and keeps it.
- Only a user is recorded: an actor of type `user` whose id is ASCII digits (a user's primary key). Every other actor,
  a system actor, an API key, an agent or an anonymous caller, and a session with no Bast context, stores NULL.
  Most API keys belong to an organization, not a user; the stamp is a convenience column, not an audit trail.
- `updated_by` names the last *user* to change the row; NULL means the last change came from a system-queued job
  (the scheduler, `system("dispatch")`), an API key or the system (the audit log records which, and the change log
  records the exact actor of every change to a `bast.ChangeLogged` model). A job runs as the
  actor that queued it, so a job a user queued is stamped with that user. A script running as `bast.system(...)`
  that edits stamped rows sets their `updated_by` to NULL; run it as the user it acts for to keep a name there.
- App code may set a stamp itself, and its value is kept: `created_by` (or `created_by_id`) on a new row, and
  `updated_by` on the save that sets it (the next save that does not set it moves it again). The doors can never set
  either: a client that sends one is refused.
- None on a new row and None on a saved row differ. On a new row, a stamp given None (`Product(created_by=None)`)
  counts as unset: the flush fills it with the acting user, or leaves it NULL when there is none. On a saved row,
  `updated_by` set to None by app code is a value set on that save, and is kept as NULL; `created_by` is never
  touched after the insert, so setting it to None clears it.
- The doors never take a stamp: the generated create and update inputs, and `Model.input_model()`, leave them out, so
  a client that sends one gets the answer any unknown field gets. Output shows each as the other belongs-to fields
  show theirs: `created_by_id`, the user's id (its public id when `User` has one), never the user's other columns.
- Both are nullable belongs-to fields with `on_delete="set_null"`: hard-deleting the user (`force_delete()`) clears
  them, and soft-deleting the user leaves them. Bast deactivates or soft-deletes users rather than deleting them.

A model naming a stamp has it shaped so: overriding `created_by` or `updated_by` with anything but a nullable
belongs-to to Bast's built-in `User` with `on_delete="set_null"` is a ConfigurationError when the class is defined.
The target is matched by identity, never by name: an app's own model called `User` is refused. Compose the
mixins as abstract bases: `class Base(SoftDelete, TestFlag, UserStamps, abstract=True)`.
"""

from typing import ClassVar

from bast.auth.models import User
from bast.models.base import Model
from bast.models.fields import field


class CreatedBy(Model, abstract=True):
    """A model whose rows record the user who created them, in `created_by` (see the module docstring)."""

    __bast_stamps__: ClassVar[frozenset[str]] = frozenset({"created_by"})

    created_by: User | None = field(on_delete="set_null")


class UserStamps(CreatedBy, abstract=True):
    """A model whose rows record the user who created them (`created_by`) and the user whose save last changed them
    (`updated_by`); see the module docstring."""

    __bast_stamps__: ClassVar[frozenset[str]] = frozenset({"created_by", "updated_by"})

    updated_by: User | None = field(on_delete="set_null")
