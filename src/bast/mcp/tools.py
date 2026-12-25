"""Which marked actions the app serves as tools, checked at startup."""

import logging
import re
from collections.abc import Callable, Iterable, Sequence
from typing import Annotated, Any, Final, cast, get_args, get_origin

from mcp.types import Tool, ToolAnnotations
from pydantic import PydanticInvalidForJsonSchema, TypeAdapter
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue
from pydantic_core import core_schema

from bast._lazy import offset_page_class
from bast.actions import ActionSpec, runs_with
from bast.errors import ConfigurationError
from bast.output_types import TypedPage, is_object_output, type_label, typed_page

logger = logging.getLogger("bast.mcp")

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


class ToolJsonSchema(GenerateJsonSchema):
    """The JSON Schema generator of the tool schemas: a `Decimal` is `{"type": "string", "format": "decimal"}`, in
    input and output alike, wherever it stands (an action's parameter, a model's field, an app's own Pydantic
    model, a list). Pydantic's own input schema is `anyOf [number, string]`, which tells a client a float will do."""

    def decimal_schema(self, schema: core_schema.DecimalSchema) -> JsonSchemaValue:
        return {"type": "string", "format": "decimal"}


class PageJsonSchema(ToolJsonSchema):
    """The generator of a page of rows' output schema: what Bast's renderer writes (`serialization.JsonRenderer`), since
    a client refuses an answer that does not fit. Pydantic's own names every field by its alias; here a class's fields
    go by their aliases only where it is written so (`serialize_by_alias=True`). A `float` may be null (NaN and the
    infinities are written so). A serializer that does not say what it returns has no schema
    (`PydanticInvalidForJsonSchema`)."""

    def _named(self, schema: Any, generate: Callable[[Any], JsonSchemaValue]) -> JsonSchemaValue:
        outer = self.by_alias
        self.by_alias = schema.get("config", {}).get("serialize_by_alias") is True
        try:
            return generate(schema)
        finally:
            self.by_alias = outer

    def model_schema(self, schema: core_schema.ModelSchema) -> JsonSchemaValue:
        return self._named(schema, super().model_schema)

    def dataclass_schema(self, schema: core_schema.DataclassSchema) -> JsonSchemaValue:
        return self._named(schema, super().dataclass_schema)

    def typed_dict_schema(self, schema: core_schema.TypedDictSchema) -> JsonSchemaValue:
        return self._named(schema, super().typed_dict_schema)

    def float_schema(self, schema: core_schema.FloatSchema) -> JsonSchemaValue:
        return {"anyOf": [super().float_schema(schema), {"type": "null"}]}

    def ser_schema(self, schema: Any) -> JsonSchemaValue | None:
        if schema["type"] in ("function-plain", "function-wrap") and schema.get("return_schema") is None:
            return self.handle_invalid_for_json_schema(schema, "a serializer that does not say what it returns")
        return super().ser_schema(schema)


def tool_definitions(specs: Sequence[ActionSpec]) -> list[Tool]:
    """What `tools/list` tells a client about each marked action in `specs`, in order: its name, its
    `tool_description` (else its docstring), its input model's JSON Schema, and the hints Bast knows."""
    return [
        Tool(
            name=spec.name,
            description=spec.tool_description or spec.description,
            input_schema=spec.input_model.model_json_schema(schema_generator=ToolJsonSchema),
            output_schema=_output_schema(spec),
            annotations=_hints(spec),
        )
        for spec in specs
        if spec.tool
    ]


_output_schemas: dict[str, tuple[ActionSpec, dict[str, Any] | None]] = {}


def declares_output_schema(spec: ActionSpec) -> bool:
    """Whether the tool declares an output schema, so its result carries structured content: only when the
    action is declared to return one object class (a Pydantic model, a dataclass or a TypedDict) or a page of one
    (`Page[Row]`, `OffsetPage[Row]`), not an optional one nor a list of them (MCP wants an object at the root of the
    schema)."""
    return _output_schema(spec) is not None


def _root(tp: Any) -> Any:
    while get_origin(tp) is Annotated:
        tp = get_args(tp)[0]
    return tp


def _output_schema(spec: ActionSpec) -> dict[str, Any] | None:
    """The JSON Schema of what the tool returns (its serialization shape), when it declares one. Built once per spec,
    kept by action name (bounded by the registry, as `serialization.renderer_of`)."""
    held = _output_schemas.get(spec.name)
    if held is not None and held[0] is spec:
        return held[1]
    page = typed_page(spec.output_type)
    schema: dict[str, Any] | None = None
    if page is not None:
        schema = None if page.nullable else _page_schema(spec, page)
    elif is_object_output(_root(spec.output_type)):
        schema = _schema_of(_root(spec.output_type))
    _output_schemas[spec.name] = (spec, schema)
    return schema


def _schema_of(tp: Any, generator: type[ToolJsonSchema] = ToolJsonSchema) -> dict[str, Any]:
    return _inline_root_ref(TypeAdapter(tp).json_schema(mode="serialization", schema_generator=generator))


def _page_schema(spec: ActionSpec, page: TypedPage) -> dict[str, Any] | None:
    """The schema of a page of a result class. None, with a warning, when a row holds a type that has no JSON Schema or
    a serializer that does not say what it returns: the tool still answers, without structured content."""
    try:
        schema = _schema_of(spec.output_type, PageJsonSchema)
    except PydanticInvalidForJsonSchema:
        logger.warning(
            "Tool %r declares no output schema: its row class %s holds a type that has no JSON Schema, or a serializer "
            "without a return annotation, so its answers carry no structured content", spec.name, type_label(page.item),
        )
        return None
    numbered = page.page is offset_page_class()
    schema["description"] = (  # not the Python class's docstring, which is for the app's author
        "One numbered page of results, with the total."
        if numbered
        else "One page of results; `next_cursor` gives the next page, and is null on the last."
    )
    return schema


_LOCAL_DEFS: Final = "#/$defs/"


def _inline_root_ref(schema: dict[str, Any]) -> dict[str, Any]:
    """A schema whose root is a bare `$ref` into `$defs` (Pydantic's form for a self-referencing class) with
    the definition copied onto the root, `$defs` kept for the nested references: MCP wants `"type":
    "object"` at the root of an output schema. As the MCP SDK's own `func_metadata._inline_root_ref`."""
    ref = schema.get("$ref")
    if not isinstance(ref, str) or not ref.startswith(_LOCAL_DEFS):
        return schema
    definition = cast(dict[str, Any], schema["$defs"][ref.removeprefix(_LOCAL_DEFS)])
    siblings = {key: value for key, value in schema.items() if key != "$ref"}
    return {**definition, **siblings}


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
