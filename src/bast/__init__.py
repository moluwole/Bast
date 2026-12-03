"""Bast 2.0: define your domain once, serve it as REST, GraphQL and AI tools."""

from bast.audit import AuditEntry
from bast.events import on
from bast.models import HasMany, Model, field
from bast.policies import policy, scope

__version__ = "2.0.0.dev0"

__all__ = ["AuditEntry", "HasMany", "Model", "__version__", "field", "on", "policy", "scope"]
