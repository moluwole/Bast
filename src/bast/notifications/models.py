"""The in-app notification model (the `notifications` feature).

A global model with an explicit organization (as `ApiKey` and `Membership` are), not a tenant model: a job
running as the system, with no organization, can still notify a user, and the code reading it filters by
organization itself. It is not exposed through CRUD.
"""

from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

from bast.auth.models import User
from bast.models.base import Model
from bast.models.fields import field

if TYPE_CHECKING:
    from bast.organizations.models import (
        Organization,  # only with the `organizations` feature
    )


class InAppNotification(Model):
    """One notification in one user's in-app list: what it is about (`kind`), what it says, its `data`, and
    when the user read it (`read_at`, None while unread). `organization` is the one it was sent in (None
    outside any organization)."""

    organization: "Organization | None" = field(requires="organizations")
    organization_id: int | None  # the FK column, declared so apps without organizations keep it (always null there)
    user: User
    user_id: int  # indexed: every belongs-to column is
    kind: str = field(max_length=128)
    title: str = field(max_length=255)
    body: str | None = None
    data: dict[str, Any] = field(default={})
    read_at: datetime | None = None

    _bast_indexes: ClassVar[tuple[tuple[tuple[str, ...], str | None], ...]] = (
        # the list, newest first, and the unread count's newest id (its organization filter read from the index)
        (("user_id", "id", "organization_id"), None),
        (("user_id", "id", "organization_id"), "read_at"),  # the unread count and list: unread rows only
    )

    class Meta:
        global_model = True
        requires = ("notifications",)
