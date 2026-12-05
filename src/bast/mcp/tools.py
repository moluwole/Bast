"""Which marked actions the app serves as tools, checked at startup."""

import re
from collections.abc import Iterable, Sequence
from typing import Final

from mcp.types import Tool, ToolAnnotations

from bast.actions import ActionSpec, runs_with
from bast.errors import ConfigurationError

TOOL_NAME_RE: Final = re.compile(r"[A-Za-z0-9_.-]{1,128}")
"""What MCP allows in a tool name."""


def check_tools(specs: Iterable[ActionSpec], features: frozenset[str]) -> tuple[ActionSpec, ...]:
    """The tools the app serves, in registry order; `ConfigurationError` when a marked action cannot be
    served with `features`, is `internal` (refused when declared too: defence in depth), or its name is not
    a valid MCP tool name."""
    marked = [spec for spec in specs if spec.tool]
    for spec in marked:
        if spec.internal:
            raise ConfigurationError(f"Action {spec.name!r} is `internal`, so it cannot be a tool: remove `tool = True`")
        if runs_with(spec, features):
            continue
        for feature in spec.requires:
            if feature not in features:
                raise ConfigurationError(
                    f"Action {spec.name!r} is marked `tool = True` but is not served: it needs the '{feature}' "
                    f"feature (turn '{feature}' on or remove `tool = True`)"
                )
        for feature in spec.excluded_by:
            if feature in features:
                raise ConfigurationError(
                    f"Action {spec.name!r} is marked `tool = True` but is not served: the '{feature}' feature "
                    f"excludes it (turn '{feature}' off or remove `tool = True`)"
                )
    served = tuple(marked)
    for spec in served:
        if not TOOL_NAME_RE.fullmatch(spec.name):
            raise ConfigurationError(
                f"Action {spec.name!r} is marked `tool = True` but its name is not a valid tool name: use 1 to 128 "
                "characters from A-Z, a-z, 0-9, _, . and - (set a `name`)"
            )
    return served


def tool_definitions(specs: Sequence[ActionSpec]) -> list[Tool]:
    """What `tools/list` tells a client about each marked action in `specs`, in order: its name, its
    `tool_description` (else its docstring), its input model's JSON Schema, and the hints Bast knows."""
    return [
        Tool(
            name=spec.name,
            description=spec.tool_description or spec.description,
            input_schema=spec.input_model.model_json_schema(),
            annotations=_hints(spec),
        )
        for spec in specs
        if spec.tool
    ]


def _hints(spec: ActionSpec) -> ToolAnnotations | None:
    """Read-only when the action does not mutate; destructive for a generated delete, additive for a
    generated create; nothing for the rest (Bast does not know)."""
    if not spec.mutates:
        return ToolAnnotations(read_only_hint=True)
    if spec.crud_op == "delete":
        return ToolAnnotations(destructive_hint=True)
    if spec.crud_op == "create":
        return ToolAnnotations(destructive_hint=False)
    return None
