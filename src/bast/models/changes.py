"""The models layer of the change log (`bast.change_log`, the `audit` feature): append-only models, and recording the
changes of models that opt in (`ChangeLogged`).

An append-only model (`_bast_append_only = True`, `bast.change_log.ChangeEntry`) is never changed or deleted once saved
by any Bast session: a flush that would update or delete one is refused before anything is written, however the change
got into the session (an attribute set by hand and autoflushed, a session delete).

`bast.models` never imports the audit feature: the feature hands this layer what it needs.
"""

from typing import Any, ClassVar

from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session, UOWTransaction

from bast.database.engine import BastSession
from bast.errors import ConfigurationError
from bast.models.base import Model


def _refusal(model: type[Model]) -> ConfigurationError:
    return ConfigurationError(f"{model.__name__} is append-only: a saved one is never changed or deleted")


def is_saved(record: Model) -> bool:
    """Whether `record` is a saved row (it has an identity), not a new one."""
    return sa_inspect(record).key is not None


def is_append_only(model: type[Model]) -> bool:
    """Whether `model`'s saved rows are never changed or deleted (`_bast_append_only`)."""
    return bool(getattr(model, "_bast_append_only", False))


class AppendOnly(Model, abstract=True):
    """A model whose saved rows are never changed or deleted: `save()` of a saved row and `delete()` raise
    `ConfigurationError`, and so does a flush that would update or delete one."""

    _bast_append_only: ClassVar[bool] = True

    async def save(self) -> None:
        """Insert this new row; a saved one is never written again (`ConfigurationError`)."""
        if is_saved(self):
            raise _refusal(type(self))
        await super().save()

    async def delete(self) -> None:
        """Always refused (`ConfigurationError`)."""
        raise _refusal(type(self))


def _refuse_append_only_changes(session: Session, flush_context: UOWTransaction, instances: Any) -> None:
    for obj in session.deleted:
        if isinstance(obj, Model) and is_append_only(type(obj)):
            raise _refusal(type(obj))
    for obj in session.dirty:
        if isinstance(obj, Model) and is_append_only(type(obj)) and session.is_modified(obj):
            raise _refusal(type(obj))


event.listen(BastSession, "before_flush", _refuse_append_only_changes)
