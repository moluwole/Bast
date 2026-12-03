"""Model declarations, mapped onto SQLAlchemy behind the scenes."""

from bast.models import registry
from bast.models.base import HasMany, Model, ModelInfo, Relation
from bast.models.fields import field

# The built-in Organization model is the target of every `organization_id`; make sure it is
# always registered whenever models are used.
import bast.tenancy as _tenancy  # noqa: E402,F401  # pyright: ignore[reportUnusedImport]

# Registers the flush-boundary tenancy checks on every Bast session (ruling R10).
import bast.models.persistence as _persistence  # noqa: E402,F401  # pyright: ignore[reportUnusedImport]

__all__ = ["HasMany", "Model", "ModelInfo", "Relation", "field", "registry"]
