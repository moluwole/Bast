"""Typed outputs: a field (or a return type) written with a PEP 695 type alias is checked and typed as the
alias's value (Cody M1, Quinn L3). `type Errs = list[Err]` is `[Err!]!` on GraphQL, and `None` in it is
refused on every door before the commit (tests/test_typed_mismatch_rolls_back.py covers the doors). A
recursive alias ends: it is checked as far as it is not recursive, and stays `JSON` on GraphQL."""

from typing import Any, TypedDict

import pytest
from pydantic import BaseModel

from bast.serialization import JsonRenderer, ResultMismatch, renderer_for
from tests.test_graphql_outputs import action, app_for, block, gql, sdl_for  # noqa: F401  # pyright: ignore[reportUnusedImport]  (app_for: a fixture)


class AliasErr(BaseModel):
    code: str


type AliasErrs = list[AliasErr]
type MaybeAliasErr = AliasErr | None
type JustAliasErr = AliasErr
type AliasTree = list[AliasTree] | int


class AliasHolder(TypedDict):
    errors: AliasErrs
    maybe: MaybeAliasErr
    one: JustAliasErr


class AliasTreeHolder(BaseModel):
    tree: AliasTree


def holder(**changes: Any) -> Any:
    return {"errors": [AliasErr(code="a")], "maybe": None, "one": AliasErr(code="b")} | changes


def test_an_alias_field_is_typed_as_its_value() -> None:
    sdl = sdl_for(action("ShowAliasHolder", AliasHolder))
    fields = block(sdl, "type AliasHolder")
    assert "errors: [AliasErr!]!" in fields, fields
    assert "maybe: AliasErr\n" in fields + "\n", fields
    assert "one: AliasErr!" in fields, fields


def test_a_recursive_alias_stays_json_and_ends() -> None:
    sdl = sdl_for(action("ShowAliasTree", AliasTreeHolder))
    assert "tree: JSON!" in block(sdl, "type AliasTreeHolder")
    render = renderer_for(AliasTreeHolder)
    assert render(AliasTreeHolder(tree=[[1], [2, [3]]])) == b'{"tree":[[1],[2,[3]]]}'


def test_an_alias_field_is_checked() -> None:
    render = renderer_for(AliasHolder)
    assert isinstance(render, JsonRenderer)
    assert render(holder()) == b'{"errors":[{"code":"a"}],"maybe":null,"one":{"code":"b"}}'
    for bad, where in (
        (holder(errors=None), "at errors"),
        (holder(errors=[None]), "at errors[0]"),
        (holder(errors=[AliasErr.model_construct(code=None)]), "at errors[0].code"),  # pyright: ignore[reportArgumentType]
        (holder(one=None), "at one"),
    ):
        with pytest.raises(ResultMismatch, match=rf"{where.replace('[', r'\[').replace(']', r'\]')}$"):
            render(bad)


def test_a_return_type_written_as_an_alias_is_typed() -> None:
    render = renderer_for(AliasErrs)
    assert isinstance(render, JsonRenderer)
    with pytest.raises(ResultMismatch, match=r"at \[1\]$"):
        render([AliasErr(code="a"), None])
    sdl = sdl_for(action("ListAliasErrs", AliasErrs))
    assert "listAliasErrs: [AliasErr!]" in sdl


async def test_graphql_selects_into_an_alias_field(app_for: Any) -> None:
    action("ShowAliasHolder", AliasHolder, holder())
    client = await app_for()
    async with client:
        body = await gql(client, "{ showAliasHolder { errors { code } maybe { code } one { code } } }")
        assert body == {"data": {"showAliasHolder": {"errors": [{"code": "a"}], "maybe": None, "one": {"code": "b"}}}}, body
