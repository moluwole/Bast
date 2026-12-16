"""An abstract base declared in a module of its own, for `tests/models/test_abstract.py`.

Its string annotations name things only this module knows (`Moment`), so they resolve only when they are
evaluated here, in the base's module, and not in the module of the concrete model that inherits them.
`AbModuleStaff` is a model name: it is looked up in the registry when the child is configured.

Only abstract models live here: importing this module registers nothing and adds no table.
"""

from datetime import datetime as Moment

from bast import Model


class AbModuleAuditBase(Model, abstract=True):
    created_by: "AbModuleStaff | None"  # type: ignore[name-defined]  # noqa: F821
    reviewed_at: "Moment | None" = None


__all__ = ["AbModuleAuditBase", "Moment"]
