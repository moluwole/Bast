"""The `organizations` feature: tenancy (every tenant model belongs to an organization).

Its caller step resolves the organization header; it runs after the `auth` step, which modules
install in `FEATURES` order. Its actor resolver wraps the `auth` one, installed before it.
"""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class OrganizationsModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.organizations.request import OrganizationActorResolver, OrganizationArgumentClaims, OrganizationStep

        if hooks.actors is None:
            raise ConfigurationError("'organizations' needs the 'auth' feature's actor resolver installed first")
        hooks.callers = (*hooks.callers, OrganizationStep(app.settings))
        hooks.actors = OrganizationActorResolver(hooks.actors)
        hooks.organization_claims = OrganizationArgumentClaims()


MODULE: Final = OrganizationsModule(
    name="organizations",
    requires=("auth",),
    imports=("bast.organizations",),
    imports_with=(("jobs", "bast.organizations.delivery_job"),),
)
