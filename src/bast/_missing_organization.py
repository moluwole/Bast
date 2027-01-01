"""Framework-internal: a call that came through a door (REST, GraphQL, MCP, the WebSocket, a page) and names no
organization, with the `organizations` feature on (17tnw2bwj59).

Only such calls ever reach this module, so a call in an organization pays nothing for it. The pipeline marks the call's
context (`Context.missing_organization`); whatever then reaches an organization's records refuses it (`refuse`) instead
of finding nothing. Never marked: a script, a job, `bast.context(...)`, the caller lookup, an event handler, a system
actor, and a `public` action (it runs in no organization whatever the caller sends, so telling the caller to send one
would be wrong). An action a marked call runs (`via="internal"`) carries its caller's mark.
"""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from bast._context import Actor, Context, Via
from bast.errors import BastError, OrganizationRequired, PolicyDenied, Unauthenticated, bare_copy
from bast.hooks import get_hooks
from bast.settings import get_settings

if TYPE_CHECKING:
    from bast.actions import ActionSpec
    from bast.models.base import Model

DOORS: Final = frozenset({"rest", "graphql", "tool", "websocket", "page"})


@dataclass(frozen=True)
class MissingOrganization:
    """The mark on a call that names no organization."""

    door: Via
    refuses: bool = True
    """Whether reaching an organization's records is refused; False (`Action.needs_organization = False`): they are
    empty, as in a script."""

    def needed_by(self, spec: "ActionSpec", validated: Any) -> bool:
        """Whether a call of `spec` can be refused before its policy is asked: the action declares it, is a generated
        one on an organization's model, or was given a record that belongs to one."""
        if spec.needs_organization:
            return True
        if spec.crud_op is not None and spec.resource is not None:
            info = spec.resource.__bast__
            if info.tenant or (spec.crud_op in ("list", "create") and info.owned_by is not None):
                return True
        return any(
            name not in spec.across_organizations and getattr(validated, f"{name}_id") is not None and _belongs(model)
            for name, model in spec.record_params.items()
        )

    def replaces(self, denied: PolicyDenied, actor: Actor) -> bool:
        """Whether a policy's `denied`, given no record, is answered with `refusal`: a signed-in user holds no role
        outside an organization, so a plain "not allowed" says less than the missing organization does. An error or a
        message of the policy's own is kept."""
        plain = type(denied) is PolicyDenied and denied.message == PolicyDenied.default_message
        return plain and self.refuses and actor.type != "anonymous"

    def refusal(self, actor: Actor) -> BastError:
        """What the call answers when it needs an organization: it depends on nothing that was looked up. For an anonymous
        caller whose refused credential was kept (`Actor.credential_refusal`), that refusal, as `bast.policies.check`
        answers it."""
        if actor.type == "anonymous":
            if actor.credential_refusal is not None:
                return bare_copy(actor.credential_refusal)
            return Unauthenticated("Authentication is required to act in an organization")
        if self.door == "page":
            return OrganizationRequired("Choose an organization first")
        if self.door == "websocket":
            return OrganizationRequired("This action needs an organization: name it when the connection authenticates")
        header = get_settings().organization_header
        return OrganizationRequired(f"This action needs an organization: send the {header} header")

    def asked_to_sign_in(self, exc: BaseException, actor: Actor) -> bool:
        """Whether `exc` is the `refusal` of an anonymous caller, not an error of the app's own."""
        if actor.type != "anonymous" or not self.refuses:
            return False
        refusal = self.refusal(actor)
        return type(exc) is type(refusal) and str(exc) == str(refusal)


def at_door(via: Via, actor: Actor, organization_id: int | None) -> MissingOrganization | None:
    """The mark of a context a door opens for a caller; None when it needs none."""
    if organization_id is not None or via not in DOORS or actor.type == "system":
        return None
    if "organizations" not in get_hooks().features:
        return None
    return MissingOrganization(via)


def for_action(spec: "ActionSpec", via: Via, actor: Actor, running: Context | None) -> MissingOrganization | None:
    """The mark of a run of `spec` in no organization; `running` is the context it is run from."""
    if spec.policy == "public" or actor.type == "system":
        return None
    if via == "internal":
        mark = None if running is None else running.missing_organization
    else:
        mark = at_door(via, actor, None)
    if mark is None or spec.needs_organization is None:
        return mark
    return replace(mark, refuses=spec.needs_organization)


def refuse(ctx: Context) -> None:
    """Raise the refusal when `ctx` is a marked call's: for code about to find nothing, or to refuse, because `ctx`
    has no organization."""
    mark = ctx.missing_organization
    if mark is not None and mark.refuses:
        raise mark.refusal(ctx.actor)


def _belongs(model: "type[Model]") -> bool:
    """Whether each record of `model` belongs to an organization: an organization's model, or a global one whose rows
    name theirs."""
    from bast.models.extensions import organization_column

    return model.__bast__.tenant or organization_column(model) is not None


__all__ = ["MissingOrganization", "at_door", "for_action", "refuse"]
