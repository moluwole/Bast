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
- App code may set a stamp itself: `created_by` (or `created_by_id`) on a new row is kept, and so is `updated_by` on
  the save that sets it. The next save that does not set it moves it again.
- The doors never take a stamp: the generated create and update inputs, and `Model.input_model()`, leave them out, so
  a client that sends one gets the answer any unknown field gets. Output shows each as the other belongs-to fields
  show theirs: `created_by_id`, the user's id (its public id when `User` has one), never the user's other columns.
- Both are nullable belongs-to fields with `on_delete="set_null"`: hard-deleting the user (`force_delete()`) clears
  them, and soft-deleting the user leaves them. Bast deactivates or soft-deletes users rather than deleting them.

A model naming a stamp has it shaped so: overriding `created_by` or `updated_by` with anything but a nullable
belongs-to to `User` with `on_delete="set_null"` is a ConfigurationError when the class is defined. Compose the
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
