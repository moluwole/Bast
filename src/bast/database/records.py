"""The `database` feature's record loader: an action's record parameters, loaded org-scoped."""

from collections.abc import Mapping
from typing import Any

from bast.actions import ActionSpec


class DatabaseRecords:
    """The record loader (`bast.hooks.RecordLoader`) of the `database` feature."""

    async def load(self, spec: ActionSpec, ids: Mapping[str, int]) -> dict[str, Any]:
        """Each record parameter's record, in the current context's organization (NotFound if absent)."""
        return {param: await spec.record_params[param].find_or_fail(wanted) for param, wanted in ids.items()}
