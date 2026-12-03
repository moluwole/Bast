"""Tenancy: the built-in Organization model every tenant model belongs to."""

from bast.models.base import Model
from bast.models.fields import field


class Organization(Model):
    name: str
    slug: str = field(unique=True)

    class Meta:
        global_model = True
