"""An app module declaring a model, for an app built without the `database` feature (tests/test_modules.py)."""

from bast import Model


class Gadget(Model):
    name: str
