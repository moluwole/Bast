"""Typed outputs, review round 1: GraphQL sends exactly the fields REST sends (no excluded field), a list is a
list on every door, a return type Pydantic cannot serialize is refused at start, a mismatch message never
quotes the value, and a page template never sees a live record."""

import dataclasses
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

import pydantic
import pytest
from pydantic import BaseModel, Field, computed_field

from bast import Action, Bast, Context
from bast.errors import ConfigurationError
from bast.serialization import JsonRenderer, ResultMismatch, renderer_for, to_python
from tests.test_graphql_outputs import action, app_for, block, codes, gql, kebab, sdl_for  # noqa: F401  # pyright: ignore[reportUnusedImport]  (app_for: a fixture)
from tests.test_typed_outputs import a_record, store  # noqa: F401  # pyright: ignore[reportUnusedImport]  (store: a fixture)

# --- excluded fields never reach GraphQL (Cody H1, Shadow HIGH-1) ------------------------------------


@dataclass
class IssuedKey:
    label: str
    key_hash: str = Field(default="HASH-SECRET-dc", exclude=True)


@pydantic.dataclasses.dataclass
class IssuedPydanticKey:
    label: str
    key_hash: str = Field(default="HASH-SECRET-pdc", exclude=True)


@dataclass
class AnnotatedKey:
    label: str
    key_hash: Annotated[str, Field(exclude=True)] = "HASH-SECRET-adc"


class KeyRow(TypedDict):
    label: str
    key_hash: Annotated[str, Field(exclude=True)]


class OpenSession(BaseModel):
    user: str
    refresh_token: str = Field(default="REFRESH-SECRET-m", exclude_if=lambda value: True)


@dataclass
class OpenDataclassSession:
    user: str
    refresh_token: str = Field(default="REFRESH-SECRET-d", exclude_if=lambda value: value.startswith("REFRESH"))


class OpenKeysSession(TypedDict):
    user: str
    refresh_token: Annotated[str, Field(exclude_if=lambda value: True)]


class ComputedSecret(BaseModel):
    user: str

    @computed_field(exclude_if=lambda value: True)  # pyright: ignore[reportCallIssue, reportUntypedFunctionDecorator]
    @property
    def token(self) -> str:
        return "COMPUTED-SECRET-c"


EXCLUDED: list[tuple[str, Any, Any]] = [
    ("IssueKey", IssuedKey, IssuedKey(label="ci")),
    ("IssuePydanticKey", IssuedPydanticKey, IssuedPydanticKey(label="ci")),
    ("IssueAnnotatedKey", AnnotatedKey, AnnotatedKey(label="ci")),
    ("IssueKeyRow", KeyRow, {"label": "ci", "key_hash": "HASH-SECRET-td"}),
]
PER_VALUE: list[tuple[str, Any, Any]] = [
    ("OpenModelSession", OpenSession, OpenSession(user="ada")),
    ("OpenDcSession", OpenDataclassSession, OpenDataclassSession(user="ada", refresh_token="REFRESH-SECRET-d")),
    ("OpenTdSession", OpenKeysSession, {"user": "ada", "refresh_token": "REFRESH-SECRET-td"}),
    ("OpenComputed", ComputedSecret, ComputedSecret(user="ada")),
]


def test_an_excluded_field_is_not_in_the_schema() -> None:
    sdl = sdl_for(*(action(name, returns) for name, returns, _ in EXCLUDED))
    for _, returns, _ in EXCLUDED:
        fields = block(sdl, f"type {returns.__name__}")
        assert "label: String!" in fields and "keyHash" not in fields, returns


def test_a_class_with_a_per_value_exclusion_stays_json() -> None:
    """GraphQL cannot follow `exclude_if` (a field present for some values only): the class is `JSON` as a
    whole, dumped as REST dumps it, so the field is present exactly when REST sends it."""
    sdl = sdl_for(*(action(name, returns) for name, returns, _ in PER_VALUE))
    for name, returns, _ in PER_VALUE:
        assert f"{name[0].lower()}{name[1:]}: JSON\n" in sdl, name
        assert f"type {returns.__name__} " not in sdl
    assert "refreshToken" not in sdl and "token" not in sdl.lower().replace("tokens", "")


async def test_an_excluded_value_never_leaves_through_graphql(app_for: Any) -> None:
    for name, returns, value in (*EXCLUDED, *PER_VALUE):
        action(name, returns, value)
    client = await app_for()
    async with client:
        for name, returns, _ in EXCLUDED:
            field = f"{name[0].lower()}{name[1:]}"
            body = await gql(client, f"{{ {field} {{ label }} }}")
            assert body == {"data": {field: {"label": "ci"}}}, body
            refused = await gql(client, f"{{ {field} {{ label keyHash }} }}")
            assert "errors" in refused and "SECRET" not in str(refused), refused
            introspected = await gql(client, f'{{ __type(name: "{returns.__name__}") {{ fields {{ name }} }} }}')
            assert [f["name"] for f in introspected["data"]["__type"]["fields"]] == ["label"]
            rest = await client.post(f"/api/{kebab(field)}", json={})
            assert rest.status_code == 200 and rest.json() == {"label": "ci"}, rest.text
        for name, _, _ in PER_VALUE:
            field = f"{name[0].lower()}{name[1:]}"
            body = await gql(client, f"{{ {field} }}")
            rest = await client.post(f"/api/{kebab(field)}", json={})
            assert rest.status_code == 200 and body == {"data": {field: rest.json()}}, (body, rest.text)
            assert "SECRET" not in str(body) and "SECRET" not in rest.text


# --- a list is a list (Cody M1) -----------------------------------------------------------------------


class Tags(BaseModel):
    tags: list[str]


async def test_graphql_refuses_anything_but_a_list_at_a_list(app_for: Any) -> None:
    action("TagsFromStr", Tags, Tags.model_construct(tags="abc"))
    action("TagsFromDict", Tags, Tags.model_construct(tags={"k1": 1}))  # pyright: ignore[reportArgumentType]
    action("TagsFromTuple", Tags, Tags.model_construct(tags=("a", "b")))  # pyright: ignore[reportArgumentType]
    client = await app_for()
    async with client:
        for name in ("tagsFromStr", "tagsFromDict", "tagsFromTuple"):
            body = await gql(client, f"{{ {name} {{ tags }} }}")
            assert body["data"] == {name: None} and codes(body) == ["internal_error"], body
            rest = await client.post(f"/api/{kebab(name)}", json={})
            assert rest.status_code == 500, rest.text


def test_the_graphql_list_presenter_refuses_anything_but_a_list() -> None:
    from bast import graphql as graphql_door

    _, output = graphql_door._Builder(()).output(Tags)  # pyright: ignore[reportPrivateUsage]
    for value in ("abc", {"k1": 1}, ("a", "b"), (each for each in "ab")):
        with pytest.raises(ResultMismatch, match="expected list"):
            output.present(Tags.model_construct(tags=value), None)  # pyright: ignore[reportArgumentType]


# --- a return type Pydantic cannot serialize is refused at start (Cody L1) -----------------------------


class NoSchema:
    """A plain class: Pydantic has no schema for it."""


class HoldsNoSchema(TypedDict):
    thing: NoSchema


def test_an_unserializable_return_type_is_refused_at_start(settings: Any, fresh_process: None) -> None:
    class ShowThing(Action):  # pyright: ignore[reportUnusedClass]
        """Answer a thing Pydantic cannot serialize."""

        policy = "public"

        async def handle(self, ctx: Context) -> HoldsNoSchema:
            return {"thing": NoSchema()}

    with pytest.raises(ConfigurationError, match=r"ShowThing \(show_thing\).*HoldsNoSchema.*cannot be rendered as JSON"):
        Bast(modules=[], features=(), settings=settings)


# --- a mismatch message names types, never the value (Shadow LOW-1) -----------------------------------


class Strings(BaseModel):
    s: list[str]


def test_a_mismatch_message_never_quotes_the_value() -> None:
    value = Strings.model_construct(s=["Expected `LEAK-IN-LOG` x", "input_type=LeakIdent", 3])  # pyright: ignore[reportArgumentType]
    with pytest.raises(ResultMismatch) as raised:
        renderer_for(Strings)(value)
    message = str(raised.value)
    assert "LEAK-IN-LOG" not in message and "LeakIdent" not in message
    assert "expected str, got int at s[2]" in message


def test_a_none_or_a_missing_key_is_refused_with_where() -> None:
    class Keys(TypedDict):
        name: str
        count: int

    render = renderer_for(Keys)
    assert isinstance(render, JsonRenderer)
    with pytest.raises(ResultMismatch, match="required key 'count'.*at count"):
        render({"name": "N"})
    with pytest.raises(ResultMismatch, match="expected list.*got NoneType at s"):
        renderer_for(Strings)(Strings.model_construct(s=None))


# --- what a page template gets (Shadow LOW-3) ----------------------------------------------------------


def test_to_python_never_leaves_a_record_in_a_set(store: Any) -> None:
    from bast.models import Model

    class SetHolder(BaseModel):
        wares: frozenset[Any]

    class AnyHolder(BaseModel):
        data: dict[str, Any]

    record = a_record(store)
    for shown in (to_python(SetHolder(wares=frozenset([record]))), to_python(AnyHolder(data={"r": {record}}))):
        assert "s3cr3t" not in str(shown) and "North" in str(shown)
        assert not _holds_instance(shown, Model)


def test_a_template_sees_the_declared_shape(store: Any) -> None:
    from bast.serialization import TemplateRenderer

    class Base(BaseModel):
        name: str

    class Wider(Base):
        internal: str

    @dataclass
    class Box:
        item: Base
        held: dict[str, store]  # pyright: ignore[reportInvalidTypeForm]

    render = TemplateRenderer(JsonRenderer(Box))
    shown = render(Box(item=Wider(name="North", internal="never"), held={"r": a_record(store)}))
    assert shown["item"] == {"name": "North"}
    assert shown["held"]["r"]["name"] == "North" and "secret_code" not in shown["held"]["r"]
    with pytest.raises(ResultMismatch):
        render(dataclasses.replace(Box(item=Base(name="x"), held=None), item=None))  # pyright: ignore[reportArgumentType]


def _holds_instance(value: Any, cls: type) -> bool:
    if isinstance(value, cls):
        return True
    if isinstance(value, dict):
        return any(_holds_instance(item, cls) for item in value.values())  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    if isinstance(value, list | tuple | set | frozenset):
        return any(_holds_instance(item, cls) for item in value)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return False


# --- one helper for the field types of an object class (Cody L3) ---------------------------------------


def test_the_input_walk_uses_object_field_types(monkeypatch: pytest.MonkeyPatch) -> None:
    import bast.actions as actions_module
    from bast import output_types

    assert not hasattr(actions_module, "_field_types")
    seen: list[Any] = []
    original = output_types.object_field_types

    def spy(cls: Any) -> Any:
        seen.append(cls)
        return original(cls)

    monkeypatch.setattr(output_types, "object_field_types", spy)

    class Note(BaseModel):
        text: str

    actions_module._held_record(Note, None, set())  # pyright: ignore[reportPrivateUsage]
    assert seen == [Note]
