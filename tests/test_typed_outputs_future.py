"""Typed outputs under `from __future__ import annotations` (Quinn M1): a TypedDict's `NotRequired` key is read
from its resolved annotation, so it is nullable in GraphQL and may be missing on every door, as Pydantic reads
it; a self-referencing TypedDict written with string annotations too."""

from __future__ import annotations

from typing import Any, NotRequired, Required, TypedDict

from bast.serialization import renderer_for
from tests.test_graphql_outputs import action, app_for, block, gql, sdl_for  # noqa: F401  # pyright: ignore[reportUnusedImport]  (app_for: a fixture)


class Keys(TypedDict):
    name: str
    nickname: NotRequired[str]


class Partial(TypedDict, total=False):
    name: Required[str]
    nickname: str


class Twig(TypedDict):
    name: str
    children: NotRequired[list[Twig]]


def test_required_keys_come_from_the_resolved_annotations() -> None:
    import typing

    from bast.output_types import object_fields, typeddict_required_keys

    assert Keys.__required_keys__ == {"name", "nickname"}  # what Python itself sees with string annotations
    for cls in (Keys, Partial, Twig):
        hints = typing.get_type_hints(cls, include_extras=True)
        assert typeddict_required_keys(cls, hints) == {"name"}, cls
    fields = object_fields(Twig)
    assert fields is not None
    assert [(field.name, field.may_be_missing) for field in fields] == [("name", False), ("children", True)]


def test_a_not_required_key_is_nullable_in_graphql() -> None:
    sdl = sdl_for(action("GetKeys", Keys), action("GetPartial", Partial), action("GetTwig", Twig))
    for name in ("Keys", "Partial"):
        fields = block(sdl, f"type {name}") + "\n"
        assert "  name: String!\n" in fields and "  nickname: String\n" in fields, (name, fields)
    assert "  children: [Twig!]\n" in block(sdl, "type Twig") + "\n"


async def test_a_missing_not_required_key_answers_on_every_door(app_for: Any) -> None:
    action("GetKeys", Keys, {"name": "N"})
    action("GetTwig", Twig, {"name": "root", "children": [{"name": "leaf"}]})
    assert renderer_for(Keys)({"name": "N"}) == b'{"name":"N"}'
    client = await app_for()
    async with client:
        body = await gql(client, "{ getKeys { name nickname } }")
        assert body == {"data": {"getKeys": {"name": "N", "nickname": None}}}, body
        rest = await client.post("/api/get-keys", json={})
        assert rest.status_code == 200 and rest.json() == {"name": "N"}
        body = await gql(client, "{ getTwig { name children { name children { name } } } }")
        assert body == {"data": {"getTwig": {"name": "root", "children": [{"name": "leaf", "children": None}]}}}, body
