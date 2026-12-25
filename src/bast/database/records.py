"""The `database` feature's record loader: an action's record parameters, loaded org-scoped."""

from collections.abc import Mapping
from typing import Any

from bast.actions import ActionSpec


class DatabaseRecords:
    """The record loader (`bast.hooks.RecordLoader`) of the `database` feature."""

    async def load(self, spec: ActionSpec, ids: Mapping[str, Any]) -> dict[str, Any]:
        """Each record parameter's record, in the current context's organization (NotFound if absent): by its
        public id for a model with one, else by its primary key (`bast.models.ids.load_record`). One the action
        names in `across_organizations` is of any organization, when its model is global."""
        records, across = spec.record_params, spec.across_organizations
        return {
            param: await records[param]._load_input(wanted, across=param in across)  # pyright: ignore[reportPrivateUsage]
            for param, wanted in ids.items()
        }
