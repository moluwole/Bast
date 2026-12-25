"""Typed action results: payload classes (Pydantic models, dataclasses, TypedDicts) that may hold records.

A Bast `Model` is a Pydantic field type: it validates as an instance check, dumps in JSON mode through
its output model (so a hidden field never leaves and a public id is `id`), and its JSON Schema is the
output model's. An action input cannot hold a record inside an object class: it takes its id instead.
"""

import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, NotRequired, TypedDict

import httpx
import pytest
from pydantic import BaseModel, Field, RootModel, SecretStr, TypeAdapter, ValidationError

import bast
from bast import Action, Context
from bast.errors import ConfigurationError
from bast.models import Model, field, registry
from bast.database import engine as bast_db
from bast.output_types import graphql_name, is_object_output
from bast.serialization import dumps, to_jsonable, to_python
from tests.conftest import ALL_FEATURES
from tests.test_rest import APP_MODULE, SECRET


@pytest.fixture
def store() -> Iterator[type[Model]]:
    """A model with a hidden field."""

    class TypedWarehouse(Model):
        name: str
        secret_code: str = field(hidden=True)

        class Meta:
            global_model = True

    try:
        registry.configure(features=frozenset(ALL_FEATURES))
        yield TypedWarehouse
    finally:
        registry.unregister("TypedWarehouse")


def a_record(model: type[Model]) -> Any:
    from datetime import UTC, datetime

    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    return model(id=7, name="North", secret_code="s3cr3t", created_at=now, updated_at=now)


# --- Model as a Pydantic field type ----------------------------------------------------------------


def test_payload_holding_a_record_declares(store: Any) -> None:
    class Payload(BaseModel):
        warehouse: store | None  # pyright: ignore[reportInvalidTypeForm]
        errors: list[str] = []

    record = a_record(store)
    payload = Payload(warehouse=record)
    assert payload.warehouse is record  # pyright: ignore[reportUnknownMemberType]  (python mode keeps the record itself)
    dumped = payload.model_dump(mode="json")
    assert dumped["warehouse"] == to_jsonable(record)
    assert "secret_code" not in dumped["warehouse"]
    assert dumped["warehouse"]["name"] == "North"
    assert payload.model_dump()["warehouse"] is record
    assert Payload(warehouse=None).model_dump(mode="json") == {"warehouse": None, "errors": []}


def test_a_record_field_refuses_anything_but_a_record(store: Any) -> None:
    class Payload(BaseModel):
        warehouse: store  # pyright: ignore[reportInvalidTypeForm]

    with pytest.raises(ValidationError):
        Payload(warehouse={"id": 7, "name": "North"})


def test_a_list_of_records_dumps_each_through_its_output_model(store: Any) -> None:
    class Payload(BaseModel):
        warehouses: list[store]  # pyright: ignore[reportInvalidTypeForm]

    record = a_record(store)
    dumped = Payload(warehouses=[record, record]).model_dump(mode="json")
    assert dumped["warehouses"] == [to_jsonable(record), to_jsonable(record)]
    assert b"s3cr3t" not in Payload(warehouses=[record]).model_dump_json().encode()


def test_dumps_of_a_payload_holding_a_record_leaves_no_hidden_field(store: Any) -> None:
    class Payload(BaseModel):
        warehouse: store | None  # pyright: ignore[reportInvalidTypeForm]

    body = dumps(Payload(warehouse=a_record(store)))
    assert b"s3cr3t" not in body
    assert b"secret_code" not in body
    shown = to_python(Payload(warehouse=a_record(store)))["warehouse"]
    assert shown["name"] == "North"
    assert "secret_code" not in shown


def test_dataclass_result_is_jsonable(store: Any) -> None:
    @dataclass
    class Result:
        count: int
        label: str | None = None

    assert to_jsonable(Result(count=2)) == {"count": 2, "label": None}
    assert to_python(Result(count=2, label="x")) == {"count": 2, "label": "x"}
    assert dumps(Result(count=3)) == b'{"count":3,"label":null}'


def test_dataclass_holding_a_record_is_jsonable_without_the_hidden_field(store: Any) -> None:
    @dataclass
    class Result:
        warehouse: store  # pyright: ignore[reportInvalidTypeForm]

    dumped = to_jsonable(Result(warehouse=a_record(store)))
    assert dumped == {"warehouse": to_jsonable(a_record(store))}
    assert "secret_code" not in dumped["warehouse"]
    shown = to_python(Result(warehouse=a_record(store)))
    assert shown["warehouse"]["name"] == "North"
    assert "secret_code" not in shown["warehouse"]


def test_json_schema_of_a_record_is_its_output_model(store: Any) -> None:
    class Payload(BaseModel):
        warehouse: store | None  # pyright: ignore[reportInvalidTypeForm]

    schema = TypeAdapter(Payload).json_schema(mode="serialization")
    shapes = list(object_shapes(schema))
    assert set(store.output_model().model_fields) in shapes
    assert all("secret_code" not in shape for shape in shapes)
    assert "secret_code" not in str(schema)


def object_shapes(schema: Any) -> Iterator[set[str]]:
    """The property names of every object schema inside `schema`, at any depth (inlined or in `$defs`)."""
    if isinstance(schema, dict):
        if "properties" in schema:
            yield set(schema["properties"])  # pyright: ignore[reportUnknownArgumentType]
        for value in schema.values():  # pyright: ignore[reportUnknownVariableType]
            yield from object_shapes(value)
    elif isinstance(schema, list):
        for item in schema:  # pyright: ignore[reportUnknownVariableType]
            yield from object_shapes(item)


# --- the input refusal ------------------------------------------------------------------------------


def test_input_holding_a_record_is_refused(store: Any) -> None:
    class Move(BaseModel):
        target: store  # pyright: ignore[reportInvalidTypeForm]

    with pytest.raises(ConfigurationError, match="take its id"):

        class MoveStock(Action):  # pyright: ignore[reportUnusedClass]
            """Move stock."""

            policy = "public"

            async def handle(self, ctx: Context, move: Move) -> None:
                return None


def test_input_holding_a_record_deep_inside_is_refused(store: Any) -> None:
    class Leg(TypedDict):
        stop: NotRequired[store | None]  # pyright: ignore[reportInvalidTypeForm]

    @dataclass
    class Route:
        legs: list[Leg]

    class Plan(BaseModel):
        routes: dict[str, tuple[Annotated[Route, Field(description="a route")], ...]] | None = None
        again: "Plan | None" = None

    with pytest.raises(ConfigurationError, match="Leg holds a TypedWarehouse record.*take its id"):

        class PlanRoutes(Action):  # pyright: ignore[reportUnusedClass]
            """Plan routes."""

            policy = "public"

            async def handle(self, ctx: Context, plan: Plan) -> None:
                return None


def test_a_list_of_records_as_a_parameter_is_refused(store: Any) -> None:
    with pytest.raises(ConfigurationError, match="take its id"):

        class TouchAll(Action):  # pyright: ignore[reportUnusedClass]
            """Touch warehouses."""

            policy = "public"

            async def handle(
                self,
                ctx: Context,
                stores: list[store],  # pyright: ignore[reportInvalidTypeForm, reportUnknownParameterType]
            ) -> None:
                return None


def test_a_record_parameter_is_still_an_id(store: Any) -> None:
    from bast.actions import spec_for

    class Rename(Action):
        """Rename a warehouse."""

        policy = "public"

        async def handle(
            self,
            ctx: Context,
            warehouse: store,  # pyright: ignore[reportInvalidTypeForm, reportUnknownParameterType]
            name: str,
        ) -> None:
            return None

    spec = spec_for(Rename)
    assert set(spec.input_model.model_fields) == {"warehouse_id", "name"}
    assert spec.record_params == {"warehouse": store}


def test_an_input_class_without_a_record_is_accepted() -> None:
    from bast.actions import spec_for

    class Note(BaseModel):
        text: str
        again: "Note | None" = None

    class AddNote(Action):
        """Add a note."""

        policy = "public"

        async def handle(self, ctx: Context, note: Note) -> None:
            return None

    assert "note" in spec_for(AddNote).input_model.model_fields


# --- output_types -----------------------------------------------------------------------------------


def test_graphql_name_sets_the_type_name() -> None:
    @graphql_name("Renamed")
    class Thing(BaseModel):
        x: int

    assert Thing.__bast_graphql_name__ == "Renamed"  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    assert bast.graphql_name is graphql_name
    assert "graphql_name" in bast.__all__


def test_graphql_name_takes_a_string() -> None:
    with pytest.raises(ConfigurationError):
        graphql_name(3)  # pyright: ignore[reportArgumentType]


def test_is_object_output(store: Any) -> None:
    class Plain(BaseModel):
        x: int

    @dataclass
    class Data:
        x: int

    class Keys(TypedDict):
        x: int

    class Wrapped(RootModel[list[int]]):
        pass

    assert is_object_output(Plain)
    assert is_object_output(Data)
    assert is_object_output(Keys)
    assert not is_object_output(store)
    assert not is_object_output(Wrapped)
    assert not is_object_output(Data(x=1))
    assert not is_object_output(int)
    assert not is_object_output(dict)
    assert not is_object_output(list[Plain])


def test_is_object_output_is_false_for_a_page(store: Any) -> None:
    from bast.models.query import Page

    assert not is_object_output(Page)


def test_contains_object_output(store: Any) -> None:
    from bast.models.query import Page
    from bast.output_types import contains_object_output

    class Plain(BaseModel):
        x: int

    @dataclass
    class Data:
        x: int

    class Keys(TypedDict):
        x: NotRequired[int]

    assert contains_object_output(Plain)
    assert contains_object_output(Plain | None)
    assert contains_object_output(list[Data])
    assert contains_object_output(dict[str, tuple[Annotated[Keys, "meta"], ...]])
    for untyped in (None, int, str, Any, dict[str, Any], list[int], store, store | None, Page[store], Page, root_model()):
        assert not contains_object_output(untyped), untyped


def root_model() -> Any:  # a RootModel is not an object output: it dumps as its root
    class Root(RootModel[list[int]]):
        pass

    return Root


# --- REST renders the declared shape ---------------------------------------------------------------


def test_renderer_for_untyped_is_dumps(store: Any) -> None:
    from bast.models.query import Page
    from bast.serialization import JsonRenderer, renderer_for

    for untyped in (None, int, Any, dict[str, Any], list[str], store, store | None, Page[store]):
        assert renderer_for(untyped) is dumps, untyped

    class Payload(BaseModel):
        warehouse: store | None  # pyright: ignore[reportInvalidTypeForm]

    renderer = renderer_for(Payload | None)
    assert isinstance(renderer, JsonRenderer)
    assert renderer(None) == b"null"
    body = renderer(Payload(warehouse=a_record(store)))
    assert b"secret_code" not in body and b'"North"' in body


def test_typeddict_and_plain_dict_holding_a_record_dump_without_the_hidden_field(store: Any) -> None:
    class Payload(TypedDict):
        warehouse: store  # pyright: ignore[reportInvalidTypeForm]

    record = a_record(store)
    value: Any = {"warehouse": record}
    for dumped in (to_jsonable(value), to_python(value)):
        assert "secret_code" not in dumped["warehouse"] and dumped["warehouse"]["name"] == "North"
    assert b"secret_code" not in dumps(value)
    assert b"secret_code" not in TypeAdapter(Payload).dump_json(value)


async def post_to_app(tmp_path: Path, path: str) -> httpx.Response:
    """POST `{}` to `path` on the test app, built with the actions this test declared."""
    sys.modules.pop(APP_MODULE, None)  # the test app imports again, inside this test's registry snapshot
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/typed.db"
    app = bast.Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=bast.Settings(database_url=url, app_key=SECRET))
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(path, json={})
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def test_rest_body_is_the_declared_shape(store: Any, tmp_path: Path) -> None:
    class Payload(TypedDict):
        warehouse: store | None  # pyright: ignore[reportInvalidTypeForm]
        note: NotRequired[str]

    class ShowWarehouse(Action):  # pyright: ignore[reportUnusedClass]
        """Show a warehouse."""

        policy = "public"

        async def handle(self, ctx: Context) -> Payload:
            value: Any = {"warehouse": a_record(store), "extra": "never sent"}
            return value

    response = await post_to_app(tmp_path, "/api/show-warehouse")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"warehouse"}  # the undeclared key and the missing NotRequired key are both absent
    assert body["warehouse"]["name"] == "North"
    assert "secret_code" not in body["warehouse"]


async def test_rest_refuses_a_dict_returned_for_a_model(
    store: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An action declared `-> Summary` that returns a plain dict: refused as an internal error, logged with
    the action and the type names, never the value; nothing of the dict is sent."""

    class Summary(BaseModel):
        name: str

    class Summarize(Action):  # pyright: ignore[reportUnusedClass]
        """Summarize."""

        policy = "public"

        async def handle(self, ctx: Context) -> Summary:
            value: Any = {"name": "North", "extra": "inferred"}
            return value

    response = await post_to_app(tmp_path, "/api/summarize")
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "internal_error"
    assert "inferred" not in response.text and "North" not in response.text
    logged = "\n".join(f"{r.getMessage()} {r.exc_info[1] if r.exc_info else ''}" for r in caplog.records)
    assert "summarize" in logged and "Summary" in logged and "dict" in logged
    assert "inferred" not in logged and "North" not in logged


async def test_rest_sends_the_declared_fields_of_a_subclass_and_drops_undeclared_typeddict_keys(
    tmp_path: Path,
) -> None:
    class Base(BaseModel):
        name: str

    class Wider(Base):
        secret: str

    class Box(TypedDict):
        item: Base

    class ShowBox(Action):  # pyright: ignore[reportUnusedClass]
        """Show a box."""

        policy = "public"

        async def handle(self, ctx: Context) -> Box:
            value: Any = {"item": Wider(name="North", secret="never"), "extra": "never"}
            return value

    response = await post_to_app(tmp_path, "/api/show-box")
    assert response.status_code == 200, response.text
    assert response.json() == {"item": {"name": "North"}}


async def test_rest_refuses_a_leaf_of_the_wrong_type(tmp_path: Path) -> None:
    class Counted(BaseModel):
        count: int

    class Miscount(Action):  # pyright: ignore[reportUnusedClass]
        """Miscount."""

        policy = "public"

        async def handle(self, ctx: Context) -> Counted:
            value: Any = Counted.model_construct(count="many")
            return value

    response = await post_to_app(tmp_path, "/api/miscount")
    assert response.status_code == 500, response.text
    assert "many" not in response.text


def test_an_unresolvable_object_class_is_taken_to_hold_records_and_secrets() -> None:
    from bast.cache.actions import _mentions_records, _secret_in  # pyright: ignore[reportPrivateUsage]
    from bast.output_types import object_field_types

    @dataclass
    class Dangling:
        ref: "NoSuchName"  # pyright: ignore[reportUndefinedVariable]  # noqa: F821

    class Keys(TypedDict):
        ref: "NoSuchName"  # pyright: ignore[reportUndefinedVariable]  # noqa: F821

    for cls in (Dangling, Keys):
        assert object_field_types(cls) is None
        assert _mentions_records(cls, set())  # never cached in the value form: it fails closed
        assert _secret_in(cls, "the result", set()) == cls.__name__
        assert _mentions_records(list[cls] | None, set())


def test_a_dataclass_refusing_setattr_still_gets_an_adapter() -> None:
    from bast.serialization import _dataclass_adapter  # pyright: ignore[reportPrivateUsage]

    class Locked(type):
        def __setattr__(cls, name: str, value: Any) -> None:
            if name.startswith("__bast"):  # the dataclass machinery may set its own attributes; Bast may not
                raise AttributeError(name)
            super().__setattr__(name, value)

    @dataclass
    class Sealed(metaclass=Locked):
        x: int

    assert to_jsonable(Sealed(x=1)) == {"x": 1}
    assert _dataclass_adapter(Sealed) is not _dataclass_adapter(Sealed)  # built each time, never cached
    assert "__bast_type_adapter__" not in Sealed.__dict__


def test_cache_does_not_value_cache_payload_with_record(store: Any) -> None:
    from bast.actions import spec_for
    from bast.cache.actions import FORM_JSON, form_for, holds_records, holds_secrets
    from bast.serialization import JsonRenderer, renderer_for

    class Payload(BaseModel):
        warehouse: store | None  # pyright: ignore[reportInvalidTypeForm]
        again: "Payload | None" = None

    class Plain(BaseModel):
        x: int

    @dataclass
    class Held:
        warehouse: store  # pyright: ignore[reportInvalidTypeForm]

    class Keys(TypedDict):
        held: NotRequired[list[Held]]

    class Hush(TypedDict):
        token: SecretStr

    @dataclass
    class Hidden:
        inner: Hush

    class Returns(Action):
        """Return something."""

        policy = "public"

        async def handle(self, ctx: Context) -> int:
            return 1

    def spec_returning(output: Any) -> Any:
        import dataclasses

        return dataclasses.replace(spec_for(Returns), output_type=output)

    with_record = spec_returning(Payload)
    assert holds_records(with_record)
    assert holds_records(spec_returning(Keys | None))
    assert not holds_records(spec_returning(Plain))
    assert form_for(with_record, None) is None  # never the value form
    renderer = renderer_for(Payload)
    assert isinstance(renderer, JsonRenderer)
    assert form_for(with_record, renderer) == FORM_JSON
    assert holds_secrets(spec_returning(Hidden))
    assert form_for(spec_returning(Hidden), None) is None
    assert not holds_secrets(spec_returning(Plain))


async def test_three_doors_same_answer(tmp_path: Path, settings: Any, fresh_process: None) -> None:
    """The done-when payload: a record with a hidden field and a list of errors, one `data` through every door."""
    from bast import Bast
    from bast.testing import TestClient
    from bast.testing.database import create_tables, drop_tables, test_database_url

    module = "tests.apps.typed_doors"
    sys.modules.pop(module, None)
    app = Bast(
        modules=[module], features=("database", "mcp", "realtime"),
        settings=settings.model_copy(update={"database_url": test_database_url(tmp_path)}),
    )
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as client:
            results = {
                via: await client.call("create_warehouse", {}, via=via) for via in ("rest", "graphql", "tool", "websocket")
            }
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()
    expected = results["rest"].ok()
    assert expected["warehouse"]["name"] == "North"
    assert expected["errors"] == [
        {"code": "taken", "field": "name", "message": "Name taken"},
        {"code": "note", "field": None, "message": "Heads up"},
    ]
    for via, result in results.items():
        assert result.error is None, (via, result.message)
        assert result.data == expected, via
        assert "secret_code" not in str(result.data), via
