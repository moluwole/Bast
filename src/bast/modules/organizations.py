"""The `organizations` feature: tenancy (every tenant model belongs to an organization).

Its caller step resolves the organization header; it runs after the `auth` step, which modules
install in `FEATURES` order.
"""

from typing import TYPE_CHECKING, Final, override

from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class OrganizationsModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.organizations.request import OrganizationStep

        hooks.callers = (*hooks.callers, OrganizationStep(app.settings))


MODULE: Final = OrganizationsModule(name="organizations", requires=("auth",), imports=("bast.organizations",))
