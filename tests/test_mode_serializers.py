"""A serializer in a return type is never told that the answer is JSON, so one whose own code looks at the mode is refused when the
app starts (17tnw2bx7qb). Pydantic's own serializers are not, nor is one that takes `info` for something else."""

import dataclasses
from collections.abc import Callable
from functools import partial, wraps
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, TypedDict

import pydantic
import pytest
from pydantic import BaseModel, Field, PlainSerializer, SerializationInfo, Tag, WrapSerializer, field_serializer, model_serializer
from pydantic_core import core_schema

from bast import Action, Bast, Context, Settings
from bast.actions import registry
from bast.errors import ConfigurationError
from bast.serialization import JsonRenderer, template_renderer_of
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app


def by_mode(value: Any, info: SerializationInfo) -> Any:
    return "***" if info.mode == "json" else value


def by_method(value: Any, asked: SerializationInfo) -> Any:
    return "***" if asked.mode_is_json() else value


def wrapped(value: Any, handler: Any, info: SerializationInfo) -> Any:
    return "***" if info.mode == "json" else handler(value)


def in_a_generator(value: Any, info: SerializationInfo) -> Any:
    return "".join("*" if info.mode == "json" else letter for letter in value)


def beside_the_value(value: Any, info: SerializationInfo) -> Any:
    return [value, info.mode]


class Masker:
    def mask(self, value: Any, info: SerializationInfo) -> Any:
        return "***" if info.mode == "json" else value

    def __call__(self, value: Any, info: SerializationInfo) -> Any:
        return "***" if info.mode == "json" else value


class ClassMasker:
    @classmethod
    def __call__(cls, value: Any, info: SerializationInfo) -> Any:
        return "***" if info.mode == "json" else value


class FieldMasks(BaseModel):
    token: str

    @field_serializer("token")
    def mask(self, value: str, info: SerializationInfo) -> str:
        return "***" if info.mode == "json" else value


class FieldWraps(BaseModel):
    token: str

    @field_serializer("token", mode="wrap")
    def mask(self, value: str, handler: Any, info: SerializationInfo) -> Any:
        return "***" if info.mode == "json" else handler(value)


class FieldStatic(BaseModel):
    token: str

    @field_serializer("token")
    @staticmethod
    def mask(value: str, info: SerializationInfo) -> str:
        return "***" if info.mode == "json" else value


class ModelMasks(BaseModel):
    token: str

    @model_serializer
    def mask(self, info: SerializationInfo) -> dict[str, str]:
        return {"token": "***" if info.mode == "json" else self.token}


class ModelWraps(BaseModel):
    token: str

    @model_serializer(mode="wrap")
    def mask(self, handler: Any, info: SerializationInfo) -> Any:
        return {"token": "***"} if info.mode_is_json() else handler(self)


class Inherits(FieldMasks):
    label: str


@pydantic.dataclasses.dataclass
class PydanticDataclass:
    token: Annotated[str, PlainSerializer(by_mode)]


@dataclasses.dataclass
class StandardDataclass:
    token: Annotated[str, PlainSerializer(by_mode)]


class Row(TypedDict):
    token: Annotated[str, PlainSerializer(by_mode)]


class Hook:
    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        return core_schema.str_schema(serialization=core_schema.plain_serializer_function_ser_schema(by_mode, info_arg=True))


class HoldsHook(BaseModel):
    token: Annotated[str, Hook()]


class InATaggedUnion(BaseModel):
    held: Annotated[Annotated[str, PlainSerializer(by_mode)], Tag("text")] | Annotated[int, Tag("number")]


class ByKey(BaseModel):
    held: dict[Annotated[str, PlainSerializer(by_mode)], int]


REFUSED: dict[str, tuple[Any, str]] = {
    "field_serializer": (FieldMasks, "FieldMasks has a serializer, FieldMasks.mask,"),
    "field_serializer_that_wraps": (FieldWraps, "FieldWraps has a serializer, FieldWraps.mask,"),
    "static_field_serializer": (FieldStatic, "FieldStatic has a serializer, FieldStatic.mask,"),
    "model_serializer": (ModelMasks, "ModelMasks has a serializer, ModelMasks.mask,"),
    "model_serializer_that_wraps": (ModelWraps, "ModelWraps has a serializer, ModelWraps.mask,"),
    "inherited": (Inherits, "Inherits has a serializer, FieldMasks.mask,"),
    "pydantic_dataclass": (PydanticDataclass, "PydanticDataclass has a serializer, by_mode,"),
    "standard_dataclass": (StandardDataclass, "StandardDataclass has a serializer, by_mode,"),
    "typed_dict": (Row, "Row has a serializer, by_mode,"),
    "return_type": (Annotated[str, PlainSerializer(by_mode)], "a serializer, by_mode,"),
    "wrap_serializer": (Annotated[str, WrapSerializer(wrapped)], "a serializer, wrapped,"),
    "in_a_list": (list[FieldMasks], "FieldMasks has a serializer, FieldMasks.mask,"),
    "another_name_for_info": (Annotated[str, PlainSerializer(by_method)], "a serializer, by_method,"),
    "in_a_generator": (Annotated[str, PlainSerializer(in_a_generator)], "a serializer, in_a_generator,"),
    "beside_the_value": (Annotated[str, PlainSerializer(beside_the_value)], "a serializer, beside_the_value,"),
    "bound_method": (Annotated[str, PlainSerializer(Masker().mask)], "a serializer, Masker.mask,"),
    "callable_object": (Annotated[str, PlainSerializer(Masker())], "a serializer, Masker,"),
    "callable_object_by_its_class": (Annotated[str, PlainSerializer(ClassMasker())], "a serializer, ClassMasker,"),
    "tagged_union": (InATaggedUnion, "InATaggedUnion has a serializer, by_mode,"),
    "hook": (HoldsHook, "HoldsHook has a serializer, by_mode,"),
    "key": (ByKey, "ByKey has a serializer, by_mode,"),
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_serializer_that_looks_at_the_mode_is_refused_at_start(name: str) -> None:
    output, named = REFUSED[name]
    with pytest.raises(ConfigurationError) as refused:
        JsonRenderer(output)
    assert named in str(refused.value)
    assert "never told that the answer is JSON" in str(refused.value)
    assert "mask it always" in str(refused.value)


def test_the_app_does_not_start_and_the_error_names_the_action(settings: Settings, fresh_process: None) -> None:
    class ShowCard(Action):
        """Shows it."""

        policy = "public"

        async def handle(self, ctx: Context) -> FieldMasks:
            return FieldMasks(token="LEAK")

    with pytest.raises(ConfigurationError, match=r"Action ShowCard .*FieldMasks has a serializer, FieldMasks\.mask,"):
        Bast(modules=[], features=(), settings=settings)
    assert registry["show_card"].action_cls is ShowCard


def test_a_serializer_that_takes_no_info_may_read_the_mode_of_its_value() -> None:
    JsonRenderer(Annotated[str, PlainSerializer(lambda colour: colour.mode)])


def test_a_json_only_serializer_in_a_tagged_union_is_refused_too() -> None:
    json_only = Annotated[str, PlainSerializer(str.upper, when_used="json")]
    with pytest.raises(ConfigurationError, match="JSON mode only"):
        JsonRenderer(list[Annotated[json_only, Tag("text")] | Annotated[int, Tag("number")]])


OWN_VALUES: list[Any] = [
    {"type": "union"},
    [{"type": "union", "choices": None}],
    {"type": "union", "choices": [()]},
    {"serialization": "csv"},
    (1, {"serialization": 1}),
    [("orders", {"serialization": "csv"})],
    {"a": [("b", {"serialization": 1})]},
    {"type": "str", "serialization": {"type": "function-plain", "when_used": "json"}},
]


@pytest.mark.parametrize("value", OWN_VALUES)
def test_a_value_of_the_app_is_not_read_as_a_schema(value: Any) -> None:
    default = pydantic.create_model("HasADefault", held=(Any, value))
    assert JsonRenderer(default)(default()) == JsonRenderer(dict[str, Any])({"held": value})
    JsonRenderer(pydantic.create_model("HasAnExample", held=(Any, Field(None, examples=[value]))))
    JsonRenderer(pydantic.create_model("HasExtraSchema", held=(Any, Field(None, json_schema_extra={"type": "union", "held": value}))))


def test_a_field_called_as_a_key_of_a_schema_is_read() -> None:
    masked = Annotated[str, PlainSerializer(by_mode)]
    for name in ("default", "metadata"):
        fields: dict[str, Any] = {name: (masked, "x"), "type": (str, "union"), "choices": (str, "x")}
        with pytest.raises(ConfigurationError, match="Named has a serializer, by_mode,"):
            JsonRenderer(pydantic.create_model("Named", **fields))


def test_a_long_serializer_is_read_too() -> None:
    names = "\n".join(f"    value.a{number}" for number in range(300))
    made: dict[str, Any] = {}
    exec(f"def long(value, info):\n{names}\n    return info.mode", made)
    with pytest.raises(ConfigurationError, match="a serializer, long,"):
        JsonRenderer(Annotated[str, PlainSerializer(made["long"])])


OTHER = SimpleNamespace(mode="json")


def by_field(value: Any, info: Any) -> Any:
    return f"{info.field_name}:{value}"


def by_another_mode(value: Any, info: Any) -> Any:
    return f"{info.field_name}{OTHER.mode}"


def by_the_mode_of_the_value(value: Any, info: SerializationInfo) -> Any:
    return value.mode


def by_the_mode_of_the_context(value: Any, info: Any) -> Any:
    return info.context.mode


def by_the_info_of_the_value(value: Any, info: SerializationInfo) -> Any:
    return value.info.mode


def with_a_default(value: Any, info: SerializationInfo, style: Any = OTHER) -> Any:
    return style.mode


def without_arguments() -> Any:
    return OTHER.mode


def passes_info_on(value: Any, info: SerializationInfo) -> Any:
    return by_mode(value, info)


@wraps(by_mode)
def wrapper(*args: Any) -> Any:
    return by_mode(*args)


class PassesInfoOn:
    def __call__(self, value: Any, info: SerializationInfo) -> Any:
        return by_mode(value, info)


def _written(function: Any) -> Any:
    """A class with a serializer that is `function` itself, whatever kind of callable it is."""

    class Marks:
        @classmethod
        def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
            return core_schema.str_schema(serialization=core_schema.plain_serializer_function_ser_schema(function, info_arg=True))

    return pydantic.create_model("Written", token=(Annotated[str, Marks()], ...))


STARTS: dict[str, Callable[..., Any]] = {
    "field_name": by_field,
    "mode_of_another_object": by_another_mode,
    "mode_of_the_value": by_the_mode_of_the_value,
    "mode_of_the_context": by_the_mode_of_the_context,
    "mode_of_the_info_of_the_value": by_the_info_of_the_value,
    "mode_of_an_argument_with_a_default": with_a_default,
    "no_arguments": without_arguments,
    "helper": passes_info_on,
    "wrapper": wrapper,
    "partial": partial(by_mode),
    "callable_object": PassesInfoOn(),
    "built_in": max,
}


@pytest.mark.parametrize("name", STARTS)
def test_a_serializer_is_not_refused_where_its_own_code_does_not_look_at_the_mode(name: str) -> None:
    JsonRenderer(_written(STARTS[name]))


def test_a_mask_in_a_helper_is_not_seen_and_does_not_apply() -> None:
    """A known limit: docs/limitations.md."""

    class Card(BaseModel):
        token: Annotated[str, PlainSerializer(passes_info_on)]

    assert JsonRenderer(Card)(Card(token="LEAK")) == b'{"token":"LEAK"}'


@pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket"])
async def test_pydantics_own_types_start_and_stay_masked(via: Via, tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    async with built_app("tests.apps.pydantic_info", ("database", "mcp", "realtime"), tmp_path, settings) as app:
        async with TestClient(app) as client:
            assert (await client.call("show_pydantic_types", {}, via=via)).ok() == {
                "text": "**********", "data": "**********", "number": "**********", "own": "****own", "many": ["**********"],
                "by_name": {"a": "**********", "b": None}, "url": "http://example.com/a", "dsn": "postgresql://db/shop",
                "path": "/a/b", "address": "1.1.1.1", "network": "fe80::/64", "numbers": [1, 2],
            }  # fmt: skip


async def test_pydantics_secrets_stay_masked_in_a_page_template(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    async with built_app("tests.apps.pydantic_info", ("database", "mcp", "realtime"), tmp_path, settings):
        from tests.apps.pydantic_info import PydanticTypes

        given = template_renderer_of(registry["show_pydantic_types"])(PydanticTypes())
        assert str(given["text"]) == "**********" and "LEAK" not in repr(given)
