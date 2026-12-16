"""The `database` feature's record loader: an action's record parameters, loaded org-scoped."""

from collections.abc import Mapping
from typing import Any

from bast.actions import ActionSpec


class DatabaseRecords:
    """The record loader (`bast.hooks.RecordLoader`) of the `database` feature."""

    async def load(self, spec: ActionSpec, ids: Mapping[str, Any]) -> dict[str, Any]:
        """Each record parameter's record, in the current context's organization (NotFound if absent): by its
        public id for a model with one, else by its primary key (`bast.models.ids.load_record`)."""
        records = spec.record_params
        return {param: await records[param]._load_input(wanted) for param, wanted in ids.items()}  # pyright: ignore[reportPrivateUsage]
