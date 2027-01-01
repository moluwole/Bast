"""What an app refuses to start on over `Action.across_organizations` (17tnw2bvq8r). The records themselves are held to
the caller's organization where they are loaded (`bast.models.ids.load_record`)."""

from collections.abc import Iterable

from bast.actions import ActionSpec
from bast.errors import ConfigurationError
from bast.models.extensions import organization_column


def check_across_organizations(specs: Iterable[ActionSpec]) -> None:
    """ConfigurationError, for an app with `organizations`, for an action in `specs` that:

    - is public and takes a record of a global model whose rows belong to an organization, without naming that
      parameter in `across_organizations`: a public action runs in no organization, so it could never load one. A job
      or an `internal` action is left alone: no door serves it, and it runs in the organization of the code that
      dispatches or calls it, so opting out would open it to every organization for nothing;
    - names a parameter `across_organizations` does nothing for: a tenant model's record is never another
      organization's, and one of a model that belongs to no organization is loaded for everyone already."""
    for spec in specs:
        across = spec.across_organizations
        label = spec.action_cls.__name__
        owned = {
            name for name, model in spec.record_params.items()
            if not model.__bast__.tenant and organization_column(model) is not None
        }  # fmt: skip
        for name in across:
            if name not in owned:
                model = spec.record_params[name]
                why = (
                    "is a tenant model, whose records are never loaded from another organization"
                    if model.__bast__.tenant
                    else "belongs to no organization, so its records are loaded for everyone already"
                )
                raise ConfigurationError(
                    f"Action {label}: across_organizations names {name!r}, but {model.__name__} {why}: remove it"
                )
        if spec.policy != "public" or spec.internal:
            continue
        missing = [name for name in spec.record_params if name in owned and name not in across]
        if missing:
            line = ", ".join(f'"{name}"' for name in spec.record_params if name in owned)
            line += "," if len(owned) == 1 else ""
            first = missing[0]
            raise ConfigurationError(
                f"Action {label}: a public action runs in no organization, so its parameter {first!r} "
                f"({spec.record_params[first].__name__}, whose rows belong to an organization) would never be found. "
                f"If anyone may name any organization's, add `across_organizations = ({line})` to {label} and check in "
                "`handle` what the caller may see; otherwise give it a policy other than \"public\""
            )


__all__ = ["check_across_organizations"]
