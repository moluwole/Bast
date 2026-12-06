"""The `reports` feature: report classes (`bast.reports.Report`), served by the doors like any action.

It installs nothing of its own: a report is an action, and an app without the feature does not serve
one (its `requires` names `reports`). Off, `bast.reports` is never imported by Bast.
"""

from typing import Final

from bast.modules import Module

MODULE: Final = Module(name="reports", requires=("database",), imports=("bast.reports",))
