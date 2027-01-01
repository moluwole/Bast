"""The `audit` feature: one audit log entry for every mutating action, and the change log (`bast.change_log`)."""

from typing import TYPE_CHECKING, Final, override

from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class AuditModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.audit import DatabaseAuditSink

        hooks.audit = DatabaseAuditSink()


MODULE: Final = AuditModule(name="audit", requires=("database",), imports=("bast.audit", "bast.change_log"))
