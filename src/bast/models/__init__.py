"""Model declarations, mapped onto SQLAlchemy behind the scenes."""

from bast.models import registry
from bast.models.append_only import append_only_lifted
from bast.models.base import HasMany, Model, ModelInfo, Relation
from bast.models.changes import AppendOnly, ChangeLogged
from bast.models.fields import field
from bast.models.soft_delete import SoftDelete
from bast.models.table_schema import Check, Index, Lower, Trigger

# Registers the flush-boundary tenancy checks on every Bast session (ruling R10).
import bast.models.persistence as _persistence  # noqa: E402,F401  # pyright: ignore[reportUnusedImport]

__all__ = [
    "AppendOnly",
    "ChangeLogged",
    "Check",
    "HasMany",
    "Index",
    "Lower",
    "Model",
    "ModelInfo",
    "Relation",
    "SoftDelete",
    "Trigger",
    "append_only_lifted",
    "field",
    "registry",
]
