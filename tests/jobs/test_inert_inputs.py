"""`inert_inputs`: a job's input schema that provably cannot hold a secret, so `split_inputs` returns
its JSON dump as it is and skips the walk. The check reads pydantic's core schema, so every shape that
could carry a secret object, or a value a function chose, must stay "not inert" (fail closed): these
guards fail loudly if a pydantic upgrade changes the schema the check relies on."""

import datetime
import enum
import uuid
from collections.abc import Iterator
from typing import Any, Literal

import pytest
from pydantic import (
    BaseModel, ConfigDict, Field, Secret, SecretBytes, SecretStr, computed_field, field_serializer,
    field_validator, model_validator,
)  # fmt: skip

from bast import Action, Context, Model, field
from bast._redaction import inert_inputs
from bast.actions import ActionSpec, spec_for
from bast.jobs.job import split_inputs
from bast.models import registry as models_registry


class Sub(BaseModel):
    a: int
    label: str = ""


class Recursive(BaseModel):
    kids: list["Recursive"] = []
    n: int = 0


class Colour(enum.Enum):
    RED = "red"


class HoldsSecret(BaseModel):
    user: str
    password: SecretStr


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")
    a: int


class Serialized(BaseModel):
    x: int

    @field_serializer("x")
    def _x(self, value: int) -> Any:
        return SecretStr(str(value))


class Validated(BaseModel):
    x: str

    @field_validator("x", mode="after")
    @classmethod
    def _x(cls, value: str) -> Any:
        return SecretStr(value)


class ModelValidated(BaseModel):
    x: str

    @model_validator(mode="after")
    def _check(self) -> "ModelValidated":
        return self


class Computed(BaseModel):
    x: int

    @computed_field
    @property
    def y(self) -> Any:
        return SecretStr("q")


class Factory(BaseModel):
    k: Any = Field(default_factory=lambda: SecretStr("x"))


def spec_taking(**annotations: Any) -> ActionSpec:
    """The spec of an action whose handle takes `annotations` (name: type), with no default."""
    names = ", ".join(f"{name}: T_{name}" for name in annotations)
    scope: dict[str, Any] = {f"T_{name}": kind for name, kind in annotations.items()} | {"Context": Context}
    exec(f"async def handle(self, ctx: Context, {names}) -> None: return None", scope)  # noqa: S102
    action = type("TakesShape", (Action,), {"__doc__": "Take a shape.", "policy": "shapes.take", "handle": scope["handle"]})
    return spec_for(action)


@pytest.fixture
def pad_input() -> Iterator[Any]:
    class InertPad(Model):
        label: str
        pin: str = field(hidden=True, read_only=False)

        class Meta:
            global_model = True
            expose = ["create"]

    try:
        yield InertPad.input_model()
    finally:
        models_registry.unregister("InertPad")


NOT_INERT: dict[str, dict[str, Any]] = {
    "secret-str": {"k": SecretStr},
    "secret-bytes": {"k": SecretBytes},
    "secret-int": {"k": Secret[int]},
    "model-holding-a-secret": {"creds": HoldsSecret},
    "any": {"x": Any},
    "dict-str-any": {"x": dict[str, Any]},
    "list-any": {"x": list[Any]},
    "object": {"x": object},
    "extra-allow": {"x": Loose},
    "field-serializer": {"x": Serialized},
    "after-validator": {"x": Validated},
    "model-validator": {"x": ModelValidated},
    "computed-field": {"x": Computed},
    "default-factory-returning-a-secret": {"x": Factory},
}

INERT: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "plain": ({"label": str, "n": int}, {"label": "a", "n": 1}),
    "nested-model": ({"items": list[Sub]}, {"items": [{"a": 1}, {"a": 2, "label": "b"}]}),
    "dict-str-str": ({"d": dict[str, str]}, {"d": {"a": "b"}}),
    "time-uuid-enum-literal": (
        {"t": datetime.datetime | None, "u": uuid.UUID, "c": Colour, "l": Literal["a", "b"]},
        {"t": "2026-01-01T00:00:00", "u": str(uuid.uuid4()), "c": "red", "l": "a"},
    ),
    "recursive": ({"r": Recursive}, {"r": {"kids": [{"n": 1}]}}),
    "leaf-default": ({"x": Sub}, {"x": {"a": 1}}),
}


@pytest.mark.parametrize("annotations", list(NOT_INERT.values()), ids=list(NOT_INERT))
def test_a_shape_that_could_hold_a_secret_is_not_inert(annotations: dict[str, Any]) -> None:
    assert inert_inputs(spec_taking(**annotations)) is False


def test_a_hidden_field_is_not_inert(pad_input: Any) -> None:
    assert inert_inputs(spec_taking(pad=pad_input)) is False


def _secrets_in(value: Any) -> int:
    if isinstance(value, SecretStr | SecretBytes | Secret):
        return 1
    if isinstance(value, dict):
        return sum(_secrets_in(k) + _secrets_in(v) for k, v in value.items())  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    if isinstance(value, list | tuple | set | frozenset):
        return sum(_secrets_in(item) for item in value)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return 0


@pytest.mark.parametrize(("annotations", "inputs"), list(INERT.values()), ids=list(INERT))
def test_a_plain_shape_is_inert_and_its_dump_holds_no_secret(annotations: dict[str, Any], inputs: dict[str, Any]) -> None:
    spec = spec_taking(**annotations)
    assert inert_inputs(spec) is True
    validated = spec.input_model.model_validate(inputs)
    assert _secrets_in(validated.model_dump(mode="python")) == 0
    full, public = split_inputs(spec, validated)
    assert full is public and public == validated.model_dump(mode="json")


def test_a_list_default_factory_stays_inert() -> None:
    class Defaults(BaseModel):
        tags: list[str] = Field(default_factory=list)

    assert inert_inputs(spec_taking(d=Defaults)) is True


@pytest.mark.filterwarnings("ignore::UserWarning")  # pydantic warns about the mismatch it dumps
@pytest.mark.parametrize("beside", [False, True], ids=["inert-spec", "beside-a-secret"])
def test_a_secret_smuggled_into_a_plain_field_unvalidated_is_still_redacted(beside: bool) -> None:
    """Pydantic keeps a model instance passed in as it is, unvalidated: one built with `model_construct`
    can hold a `SecretStr` where a `str` is declared, and the JSON dump then falls back to the mask. A
    plain schema proves nothing about it, so it is walked like any other."""
    annotations: dict[str, Any] = {"items": list[Sub]} | ({"api": SecretStr} if beside else {})
    spec = spec_taking(**annotations)
    smuggled = Sub.model_construct(a=1, label=SecretStr("SMUGGLED-1"))
    inputs: dict[str, Any] = {"items": [smuggled]} | ({"api": "API-1"} if beside else {})
    full, public = split_inputs(spec, spec.input_model.model_validate(inputs))
    assert public["items"] == [{"a": 1, "label": "[redacted]"}]
    assert full["items"] == [{"a": 1, "label": "SMUGGLED-1"}]
