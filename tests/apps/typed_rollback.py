"""A small app (`database`, `audit`, `mcp`, `realtime`) whose mutating tools save a row and then return a value
that does not match the declared return type: on every door the action fails before its commit, so no row is
left behind and the audit entry says "failed" (tests/test_typed_mismatch_rolls_back.py)."""

from typing import Any, Literal, TypedDict

from pydantic import BaseModel

from bast import Action, Context, Model

class RollbackCrate(Model):
    """The row each action writes."""

    label: str

    class Meta:
        global_model = True


class CrateError(BaseModel):
    code: str
    message: str


class PackPayload(BaseModel):
    label: str
    errors: list[CrateError]


class PackKeys(TypedDict):
    label: str
    count: int


type CrateErrors = list[CrateError]


class PackAliased(TypedDict):
    """A TypedDict whose field is typed with a PEP 695 type alias: checked as the alias's value."""

    label: str
    errors: CrateErrors


class PackStatus(BaseModel):
    """A field typed with a `Literal`: its value must be one of the literal's."""

    label: str
    status: Literal["open", "shut"]


async def _save(label: str) -> None:
    await RollbackCrate(label=label).save()


class PackDictForModel(Action):
    """Saves a crate, then answers a dict where a model is declared."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> PackPayload:
        await _save("dict-for-model")
        value: Any = {"label": "x", "errors": []}
        return value


class PackNoneForList(Action):
    """Saves a crate, then answers `None` in a field that is not optional (a model built unvalidated)."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> PackPayload:
        await _save("none-for-list")
        return PackPayload.model_construct(label="x", errors=None)


class PackMissingKey(Action):
    """Saves a crate, then answers a TypedDict without one of its required keys."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> PackKeys:
        await _save("missing-key")
        value: Any = {"label": "x"}
        return value


class PackNoneInAlias(Action):
    """Saves a crate, then answers `None` in a field typed with a type alias of a list (not optional)."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> PackAliased:
        await _save("none-in-alias")
        value: Any = {"label": "x", "errors": None}
        return value


class PackObjectAtLiteral(Action):
    """Saves a crate, then answers an object (not one of the literal's values) at a `Literal` field."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> PackStatus:
        await _save("object-at-literal")
        return PackStatus.model_construct(label="x", status=object())


class PackWrongLiteral(Action):
    """Saves a crate, then answers a string that is not one of the literal's values."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> PackStatus:
        await _save("wrong-literal")
        return PackStatus.model_construct(label="x", status="ajar")


class PackBlob(BaseModel):
    """A `bytes` field: REST writes it as UTF-8 text, so bytes that are not UTF-8 have no JSON."""

    label: str
    data: bytes


class PackBadBytes(Action):
    """Saves a crate, then answers bytes that are not UTF-8 at a `bytes` field."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> PackBlob:
        await _save("bad-bytes")
        return PackBlob(label="x", data=b"\xff\xfe")
