"""Typed outputs, review round 2: a page template never gets a live record, also from a model with
`extra="allow"` or a field typed `SerializeAsAny`, and a live record left in a template's values is refused
(Shadow LOW); a TypedDict result is a `dict`, not any mapping (Cody L2); the views page path builds its template
renderer once per action (Vera M2)."""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, TypedDict

import pytest
from pydantic import BaseModel, ConfigDict, SerializeAsAny, field_serializer

from bast import serialization
from bast.serialization import JsonRenderer, ResultMismatch, TemplateRenderer, renderer_for, template_renderer_of, to_python
from tests.test_graphql_outputs import action, app_for, gql, kebab  # noqa: F401  # pyright: ignore[reportUnusedImport]  (app_for: a fixture)
from tests.test_typed_outputs import a_record, store  # noqa: F401  # pyright: ignore[reportUnusedImport]  (store: a fixture)


def holds_a_live_record(value: Any, model: type) -> bool:
    if isinstance(value, model):
        return True
    if isinstance(value, dict):
        return any(holds_a_live_record(item, model) for item in value.values())  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    if isinstance(value, list | tuple | set | frozenset):
        return any(holds_a_live_record(item, model) for item in value)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return False


# --- a template never gets a live record (Shadow LOW) ---------------------------------------------------


def test_an_extra_allow_model_holding_a_record_is_walked(store: Any) -> None:
    class Extra(BaseModel):
        model_config = ConfigDict(extra="allow")
        name: str

    record = a_record(store)
    value = Extra(name="x", ware=record)  # pyright: ignore[reportCallIssue]
    for shown in (to_python(value), TemplateRenderer(JsonRenderer(Extra))(value)):
        assert not holds_a_live_record(shown, store), shown
        assert shown["ware"]["name"] == "North" and "secret_code" not in shown["ware"]


def test_a_serialize_as_any_field_holding_a_record_is_walked(store: Any) -> None:
    class Base(BaseModel):
        name: str

    class Sub(Base):
        ware: store  # pyright: ignore[reportInvalidTypeForm]

    class Holder(BaseModel):
        item: SerializeAsAny[Base]

    value = Holder(item=Sub(name="x", ware=a_record(store)))
    for shown in (to_python(value), TemplateRenderer(JsonRenderer(Holder))(value)):
        assert not holds_a_live_record(shown, store), shown
        assert "secret_code" not in shown["item"]["ware"]


def test_a_custom_serializer_may_hold_a_record(store: Any) -> None:
    from bast.output_types import may_hold_records

    record = a_record(store)

    class Serialized(BaseModel):
        name: str

        @field_serializer("name")
        def _name(self, value: str) -> Any:
            return record

    assert may_hold_records(Serialized)
    for shown in (to_python(Serialized(name="x")), TemplateRenderer(JsonRenderer(Serialized))(Serialized(name="x"))):
        assert not holds_a_live_record(shown, store), shown


def test_a_live_record_left_in_a_template_dump_is_refused(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The backstop: should the shortcut ever say a class holds no record when its dump does hold one, the dump
    is refused rather than handed to the template."""
    from bast import output_types

    class Holds(BaseModel):
        ware: store  # pyright: ignore[reportInvalidTypeForm]

    def never(tp: Any) -> bool:
        return False

    monkeypatch.setattr(output_types, "may_hold_records", never)
    monkeypatch.setattr(output_types, "annotation_may_hold_records", never)
    value = Holds(ware=a_record(store))
    with pytest.raises(TypeError, match="live record"):
        to_python(value)
    with pytest.raises(TypeError, match="live record"):
        TemplateRenderer(JsonRenderer(Holds))(value)


def test_a_dump_with_no_record_is_handed_over() -> None:
    class Plain(BaseModel):
        name: str
        tags: list[str]

    assert to_python(Plain(name="x", tags=["a"])) == {"name": "x", "tags": ["a"]}
    assert TemplateRenderer(JsonRenderer(Plain))(Plain(name="x", tags=["a"])) == {"name": "x", "tags": ["a"]}


# --- the page path (Vera M2) ------------------------------------------------------------------------------


class PageReport(BaseModel):
    title: str


def test_the_template_renderer_is_built_once_per_action(monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.actions import spec_for

    spec = spec_for(action("ShowPageReport", PageReport))
    first = template_renderer_of(spec)
    assert isinstance(first, TemplateRenderer)
    built: list[Any] = []
    monkeypatch.setattr(serialization, "TemplateRenderer", lambda *args: built.append(args))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    assert template_renderer_of(spec) is first
    assert built == []


def test_the_template_renderer_dumps_once(monkeypatch: pytest.MonkeyPatch) -> None:
    render = TemplateRenderer(JsonRenderer(PageReport))
    calls: list[str] = []
    adapter = render.json.adapter

    class Counting:
        def dump_python(self, *args: Any, **kwargs: Any) -> Any:
            calls.append(kwargs.get("mode", "python"))
            return adapter.dump_python(*args, **kwargs)

        def dump_json(self, *args: Any, **kwargs: Any) -> Any:
            calls.append("json")
            return adapter.dump_json(*args, **kwargs)

    render.json.adapter = Counting()  # pyright: ignore[reportAttributeAccessIssue]
    assert render(PageReport(title="t")) == {"title": "t"}
    assert calls == ["python"]


# --- a TypedDict result is a dict (Cody L2) ----------------------------------------------------------------


class Named(TypedDict):
    name: str


async def test_a_typed_dict_result_must_be_a_dict(app_for: Any) -> None:
    with pytest.raises(ResultMismatch, match="expected Named, got mappingproxy"):
        renderer_for(Named)(MappingProxyType({"name": "x"}))
    action("ProxyForTypedDict", Named, MappingProxyType({"name": "proxied-value"}))
    client = await app_for()
    async with client:
        body = await gql(client, "{ proxyForTypedDict { name } }")
        assert body["data"] == {"proxyForTypedDict": None} and "proxied-value" not in str(body)
        assert [error["extensions"]["code"] for error in body["errors"]] == ["internal_error"]
        rest = await client.post(f"/api/{kebab('proxyForTypedDict')}", json={})
        assert rest.status_code == 500


def test_the_graphql_presenter_takes_a_dict_only() -> None:
    from bast.graphql import _Caller, _object_presenter  # pyright: ignore[reportPrivateUsage]

    present = _object_presenter(Named, [])
    caller: Any = _Caller(actor=None, organization_id=None)  # pyright: ignore[reportArgumentType]
    assert present({"name": "x"}, caller) is not None
    with pytest.raises(ResultMismatch, match="got mappingproxy"):
        present(MappingProxyType({"name": "x"}), caller)


def test_the_rules_for_trusting_a_class_have_one_copy() -> None:
    """Which classes and fields a dump does not follow from (custom serializers, `SerializeAsAny`, extra fields)
    is said once, in `output_types`: the JSON conversion, the record walk and GraphQL import it (Cody L2, round 3)."""
    from bast import graphql, output_types

    for name in ("_reshapes", "_bare", "_dump_unforeseen"):
        assert not hasattr(serialization, name) and not hasattr(output_types, name) and not hasattr(graphql, name), name
    assert graphql.has_serializer is output_types.has_serializer
    assert graphql.serializes_itself is output_types.serializes_itself


# --- a class with no fields (Quinn, round 3) ----------------------------------------------------------------


def test_a_result_class_with_no_fields_is_json() -> None:
    """GraphQL has no empty object type: a class with no fields, and `SerializeAsAny[BaseModel]` (whose GraphQL
    type would be the empty `BaseModel`), stay `JSON`, as REST sends them."""
    from pydantic import BaseModel, SerializeAsAny

    from tests.test_graphql_outputs import block, sdl_for

    class Empty(BaseModel):
        pass

    @dataclass
    class EmptyBox:
        pass

    class NoKeys(TypedDict):
        pass

    class Holder(BaseModel):
        item: SerializeAsAny[BaseModel]
        empty: Empty

    sdl = sdl_for(
        action("ShowEmpty", Empty), action("ShowEmptyBox", EmptyBox), action("ShowNoKeys", NoKeys), action("ShowHolder", Holder)
    )
    query = block(sdl, "type Query")
    assert "showEmpty: JSON\n" in query and "showEmptyBox: JSON\n" in query and "showNoKeys: JSON\n" in query
    assert "item: JSON!" in block(sdl, "type Holder") and "empty: JSON!" in block(sdl, "type Holder")


async def test_a_result_class_with_no_fields_is_sent_on_every_door(app_for: Any) -> None:
    from pydantic import BaseModel

    class Ack(BaseModel):
        pass

    action("Acknowledge", Ack, Ack())
    client = await app_for()
    async with client:
        body = await gql(client, "{ acknowledge }")
        assert body == {"data": {"acknowledge": {}}}, body
        rest = await client.post(f"/api/{kebab('acknowledge')}", json={})
        assert rest.status_code == 200 and rest.json() == {}


# --- SerializeAsAny is JSON on GraphQL, as REST dumps it (Quinn M1, round 4) ---------------------------------


class AnyBase(BaseModel):
    kind: str = "base"


class AnySub(AnyBase):
    name: str = "sub"


class AnyHolder(BaseModel):
    item: SerializeAsAny[BaseModel]
    other: SerializeAsAny[AnyBase]
    many: list[SerializeAsAny[AnyBase]]
    n: int


@dataclass
class AnyBox:
    other: SerializeAsAny[AnyBase]
    n: int


class AnyKeys(TypedDict):
    other: SerializeAsAny[AnyBase]
    n: int


async def test_a_serialize_as_any_field_is_json_with_the_rest_value(app_for: Any) -> None:
    """A `SerializeAsAny` field is dumped by the value's own class: GraphQL cannot type that, so the field is
    `JSON`, its value REST's (the subclass's fields), on a model, a dataclass and a `TypedDict`."""
    from tests.test_graphql_outputs import block, sdl_for

    holder = AnyHolder(item=AnySub(), other=AnySub(), many=[AnySub(), AnyBase()], n=1)
    holder_action = action("ShowAnyHolder", AnyHolder, holder)
    box_action = action("ShowAnyBox", AnyBox, AnyBox(other=AnySub(), n=2))
    keys_action = action("ShowAnyKeys", AnyKeys, {"other": AnySub(), "n": 3})
    sdl = sdl_for(holder_action, box_action, keys_action)
    assert "item: JSON!" in block(sdl, "type AnyHolder") and "other: JSON!" in block(sdl, "type AnyHolder")
    assert "many: JSON!" in block(sdl, "type AnyHolder")
    assert "other: JSON!" in block(sdl, "type AnyBox") and "other: JSON!" in block(sdl, "type AnyKeys")
    client = await app_for()
    async with client:
        for name, selection in (("showAnyHolder", "{ item other many n }"), ("showAnyBox", "{ other n }"), ("showAnyKeys", "{ other n }")):
            body = await gql(client, f"{{ {name} {selection} }}")
            rest = await client.post(f"/api/{kebab(name)}", json={})
            assert rest.status_code == 200
            assert body == {"data": {name: rest.json()}}, (body, rest.json())

    class Maybe(BaseModel):
        other: SerializeAsAny[AnyBase] | None

    assert "other: JSON\n" in block(sdl_for(action("ShowMaybe", Maybe)), "type Maybe") + "\n"
