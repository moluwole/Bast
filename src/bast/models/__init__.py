"""Model declarations, mapped onto SQLAlchemy behind the scenes."""

from bast.models import registry
from bast.models.base import HasMany, Model, ModelInfo, Relation
from bast.models.fields import field

# Registers the flush-boundary tenancy checks on every Bast session (ruling R10).
import bast.models.persistence as _persistence  # noqa: E402,F401  # pyright: ignore[reportUnusedImport]

__all__ = ["HasMany", "Model", "ModelInfo", "Relation", "field", "registry"]
