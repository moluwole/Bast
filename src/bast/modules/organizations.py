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
        from bast.organizations.request import OrganizationActorResolver, OrganizationRulesStep, OrganizationStep

        if hooks.actors is None:
            raise ConfigurationError("'organizations' needs the 'auth' feature's actor resolver installed first")
        # With the app's own credential steps, the rules that trust no earlier check: the app's step answers a
        # user id only, whose account and membership are checked here (in one query, as for Bast's tokens).
        own_steps = getattr(app, "credential_steps", None) is not None
        step = OrganizationRulesStep(app.settings) if own_steps else OrganizationStep(app.settings)
        hooks.callers = (*hooks.callers, step)
        hooks.actors = OrganizationActorResolver(hooks.actors)


MODULE: Final = OrganizationsModule(name="organizations", requires=("auth",), imports=("bast.organizations",))
