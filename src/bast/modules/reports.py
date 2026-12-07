"""The `reports` feature: report classes (`bast.reports.Report`), served by the doors like any action.

A report is an action, and an app without the feature does not serve one (its `requires` names
`reports`). Installing only empties the report cache (`bast.reports.cache`), so a new app never
reuses a result an earlier one stored. Off, `bast.reports` is never imported by Bast.
"""

from typing import TYPE_CHECKING, Final, override

from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class ReportsModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.reports import cache

        cache.clear()


MODULE: Final = ReportsModule(name="reports", requires=("database",), imports=("bast.reports",))
