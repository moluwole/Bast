"""GraphQL documents for an action, read from the app's built schema, and its answer back in REST's shape.

`bast.graphql.root_field` says where an action sits (root, field name, argument names); the schema
says the rest: the argument types (printed as GraphQL type strings), the fields of the return type,
and the GraphQL name of each field of an input type (from its `INPUT_KEY` metadata: the key REST
accepts, so an aliased field is found by its alias, never by `camel()`).

Values go both ways in REST's spelling: inputs as `call` takes them (snake_case, Python values
allowed: `jsonable_input`), results with REST's keys (each object field's Python name, which is the
key REST renders; JSON scalars are the action's own value, left as they are).
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import UUID
from weakref import WeakKeyDictionary, ref

import strawberry
from graphql import (
    GraphQLEnumType,
    GraphQLField,
    GraphQLInputObjectType,
    GraphQLList,
    GraphQLNamedType,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLScalarType,
    GraphQLSchema,
    build_schema,
    get_named_type,
)
from strawberry.types.base import StrawberryObjectDefinition

from bast.actions import ActionSpec
from bast.graphql import INPUT_KEY, OUTPUT_KEY, root_field
from bast.serialization import to_jsonable

_UPPER = re.compile(r"(?<=[a-z0-9])([A-Z])")


def snake(name: str) -> str:
    """`createdAt` -> `created_at` (the rule of tests/e2e's GraphQL door)."""
    return _UPPER.sub(r"_\1", name).lower()


def jsonable_input(value: Any) -> Any:
    """An input value in the JSON spelling an HTTP door sends: `to_jsonable` (Decimal as a string,
    datetimes in REST's spelling, models dumped), and a UUID as its string, at any depth."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {key: jsonable_input(item) for key, item in cast(dict[Any, Any], value).items()}
    if isinstance(value, list | tuple):
        return [jsonable_input(item) for item in cast(list[Any] | tuple[Any, ...], value)]
    return to_jsonable(value)


@dataclass
class _View:
    """The schema as the client reads it: graphql-core types, and strawberry's names per type.

    It holds its schema weakly: it is cached under that schema in `_VIEWS`, and a strong reference
    here would keep the key, and so the schema, alive for good."""

    schema_ref: "ref[strawberry.Schema]"
    core: GraphQLSchema
    _input_keys: dict[str, dict[str, str]] = field(default_factory=dict[str, dict[str, str]])
    _python_names: dict[str, dict[str, str]] = field(default_factory=dict[str, dict[str, str]])

    @property
    def schema(self) -> strawberry.Schema:
        schema = self.schema_ref()
        if schema is None:  # only read while a caller holds the schema
            raise RuntimeError("The GraphQL schema of this view is gone")
        return schema

    def _definition(self, name: str) -> StrawberryObjectDefinition | None:
        # not `Schema.get_type_by_name`: it is an `lru_cache` on the method, which keeps the schema alive for good
        entry = self.schema.schema_converter.type_map.get(name)
        definition = None if entry is None else entry.definition
        return definition if isinstance(definition, StrawberryObjectDefinition) else None

    def input_keys(self, name: str) -> dict[str, str]:
        """REST key -> GraphQL field name, for the input type `name`."""
        keys = self._input_keys.get(name)
        if keys is None:
            definition = self._definition(name)
            converter = self.schema.config.name_converter
            keys = {}
            for item in definition.fields if definition is not None else []:
                graphql_name = converter.get_graphql_name(item)
                keys[str(item.metadata.get(INPUT_KEY, graphql_name))] = graphql_name
            self._input_keys[name] = keys
        return keys

    def python_names(self, name: str) -> dict[str, str]:
        """GraphQL field name -> Python name (REST's key), for the object type `name`."""
        names = self._python_names.get(name)
        if names is None:
            definition = self._definition(name)
            converter = self.schema.config.name_converter
            fields = definition.fields if definition is not None else []
            generated = self.is_output(name)
            names = {
                converter.get_graphql_name(item): (
                    str(item.metadata.get(OUTPUT_KEY, item.python_name)) if generated else item.python_name
                )
                for item in fields
            }
            self._python_names[name] = names
        return names

    def is_output(self, name: str) -> bool:
        """Whether `name` is a type generated for an action's object result class (not a record's type)."""
        definition = self._definition(name)
        return definition is not None and bool(getattr(definition.origin, "__bast_output__", False))


_VIEWS: WeakKeyDictionary[strawberry.Schema, _View] = WeakKeyDictionary()


def _view(schema: strawberry.Schema) -> _View:
    """The schema's view, built once per schema (from its printed SDL: graphql-core's public way in)."""
    view = _VIEWS.get(schema)
    if view is None:
        view = _VIEWS[schema] = _View(ref(schema), build_schema(schema.as_str()))
    return view


def _type(item: Any) -> Any:
    """The GraphQL type of a field or argument (graphql-core leaves its wrappers' parameter unknown)."""
    return item.type


def _of(wrapper: Any) -> Any:
    """The type a `GraphQLNonNull` or `GraphQLList` wraps."""
    return wrapper.of_type


def _named(tp: Any) -> GraphQLNamedType | None:
    """The named type under a type's wrappers; None for no type (a key the schema does not name)."""
    return None if tp is None else cast(GraphQLNamedType, get_named_type(tp))


def _root_field(view: _View, spec: ActionSpec) -> GraphQLField:
    where = root_field(spec)
    root = view.core.mutation_type if where.root == "mutation" else view.core.query_type
    if root is None or where.name not in root.fields:
        raise LookupError(f"The GraphQL schema has no {where.root} field {where.name!r} for {spec.name!r}")
    return root.fields[where.name]


def document_for(
    schema: strawberry.Schema, spec: ActionSpec, inputs: Mapping[str, Any], *, select: str | None
) -> tuple[str, dict[str, Any]]:
    """The document calling `spec` with `inputs` (snake_case, as REST takes them) and its variables.

    Only the inputs given are declared, each typed as the schema types its argument. Object inputs
    get their input type's field names. `select` replaces the default selection: every scalar, enum
    and JSON field of the return type (`items { ... } nextCursor` for a page, `items { ... } totalCount page pageSize
    hasNextPage` for an offset page), no relation fields;
    a scalar result has none. `ValueError` for an input the action's field has no argument for."""
    where = root_field(spec)
    view = _view(schema)
    gql_field = _root_field(view, spec)
    unknown = [key for key in inputs if key not in where.arguments]
    if unknown:
        raise ValueError(f"{spec.name!r} has no GraphQL argument for the input(s) {', '.join(map(repr, unknown))}")
    declarations: list[str] = []
    arguments: list[str] = []
    variables: dict[str, Any] = {}
    for key, name in where.arguments.items():
        if key not in inputs:
            continue
        arg_type = _type(gql_field.args[name])
        declarations.append(f"${name}: {arg_type}")
        arguments.append(f"{name}: ${name}")
        variables[name] = _variable(view, arg_type, jsonable_input(inputs[key]))
    selection = select if select is not None else _default_selection(view, _type(gql_field))
    call = f"{where.name}({', '.join(arguments)})" if arguments else where.name
    if selection:
        call = f"{call} {{ {selection} }}"
    operation = f"{where.root}({', '.join(declarations)})" if declarations else where.root
    return f"{operation} {{ {call} }}", variables


def subscription_document(
    schema: strawberry.Schema, field: str, *, select: str | None = None, arguments: Mapping[str, Any] | None = None
) -> tuple[str, dict[str, Any]]:
    """The document subscribing to the `Subscription` field `field` (`orderCreated`, `orderUpdated`, a declared
    event's field) and its variables. `arguments` are the field's arguments by GraphQL name (`{"id": 3}` for
    `orderUpdated`), declared as variables typed as the schema types them; `ValueError` for one the field does
    not have, `LookupError` for no such field. `select` replaces the default selection (as `document_for`: every
    scalar, enum and JSON field of the event's type; a scalar event has none)."""
    root = _view(schema).core.subscription_type
    if root is None or field not in root.fields:
        raise LookupError(f"The GraphQL schema has no Subscription field {field!r}")
    gql_field = root.fields[field]
    view = _view(schema)
    given = dict(arguments or {})
    unknown = [name for name in given if name not in gql_field.args]
    if unknown:
        raise ValueError(f"Subscription.{field} has no argument(s) {', '.join(map(repr, unknown))}")
    declarations = [f"${name}: {_type(gql_field.args[name])}" for name in given]
    variables = {name: _variable(view, _type(gql_field.args[name]), jsonable_input(value)) for name, value in given.items()}
    selection = select if select is not None else _default_selection(view, _type(gql_field))
    call = f"{field}({', '.join(f'{name}: ${name}' for name in given)})" if given else field
    if selection:
        call = f"{call} {{ {selection} }}"
    operation = f"subscription({', '.join(declarations)})" if declarations else "subscription"
    return f"{operation} {{ {call} }}", variables


def _variable(view: _View, tp: Any, value: Any) -> Any:
    """A JSON input value with each object's REST keys renamed to its input type's field names
    (keys the type does not have are sent as given: GraphQL answers for them)."""
    if isinstance(tp, GraphQLNonNull):
        return _variable(view, _of(tp), value)
    if isinstance(tp, GraphQLList) and isinstance(value, list):
        item_type = _of(tp)
        return [_variable(view, item_type, item) for item in cast(list[Any], value)]
    if isinstance(tp, GraphQLInputObjectType) and isinstance(value, dict):
        keys = view.input_keys(tp.name)
        out: dict[str, Any] = {}
        for key, item in cast(dict[str, Any], value).items():
            name = keys.get(key, key)
            target = tp.fields.get(name)
            out[name] = item if target is None else _variable(view, _type(target), item)
        return out
    return value


def _is_leaf(tp: Any) -> bool:
    return isinstance(_named(tp), GraphQLScalarType | GraphQLEnumType)


def _is_page(tp: GraphQLObjectType) -> bool:
    items = tp.fields.get("items")
    return (
        set(tp.fields) == {"items", "nextCursor"}
        and items is not None
        and isinstance(_named(_type(items)), GraphQLObjectType)
    )


def _is_offset_page(tp: GraphQLObjectType) -> bool:
    items = tp.fields.get("items")
    return (
        set(tp.fields) == {"items", "totalCount", "page", "pageSize", "hasNextPage"}
        and items is not None
        and isinstance(_named(_type(items)), GraphQLObjectType)
    )


def _leaves(named: GraphQLObjectType) -> list[str]:
    return [name for name, item in named.fields.items() if _is_leaf(_type(item)) and not item.args]


def _default_selection(view: _View, tp: Any, path: frozenset[str] = frozenset()) -> str:
    """The default selection of `tp`: a page's `items` and `nextCursor` (an offset page's `items`, `totalCount`,
    `page`, `pageSize` and `hasNextPage`); a generated output type's leaves and,
    recursively, its object fields (a type already on the path is `__typename` only); any other object
    type (a record's) its leaves, never its relation fields. A union or interface field of an output type is
    skipped: it has no selection that fits every member, so pass `select=` to read one."""
    named = _named(tp)
    if not isinstance(named, GraphQLObjectType):
        return ""
    if _is_page(named):
        return f"items {{ {_default_selection(view, _type(named.fields['items']), path)} }} nextCursor"
    if _is_offset_page(named):
        return f"items {{ {_default_selection(view, _type(named.fields['items']), path)} }} totalCount page pageSize hasNextPage"
    if not view.is_output(named.name):
        return " ".join(_leaves(named)) or "__typename"
    if named.name in path:
        return "__typename"
    inside = path | {named.name}
    parts: list[str] = []
    for name, item in named.fields.items():
        if item.args:
            continue
        if _is_leaf(_type(item)):
            parts.append(name)
        elif isinstance(_named(_type(item)), GraphQLObjectType):
            parts.append(f"{name} {{ {_default_selection(view, _type(item), inside)} }}")
    return " ".join(parts) or "__typename"


def returns_nothing(spec: ActionSpec) -> bool:
    """Whether `spec` returns None (GraphQL answers `true`, REST 204): its data is None through every door."""
    return spec.output_type is None or spec.output_type is type(None)


def data_for(schema: strawberry.Schema, spec: ActionSpec, value: Any) -> Any:
    """The root field's `value` in REST's shape: object keys renamed to their Python names (keys the
    schema does not name, such as aliases in a selection, snake_cased); None for an action that
    returns nothing."""
    if returns_nothing(spec):
        return None
    view = _view(schema)
    return _rest_shape(view, _type(_root_field(view, spec)), value)


def _rest_shape(view: _View, tp: Any, value: Any) -> Any:
    named = _named(tp)
    if isinstance(value, list):
        return [_rest_shape(view, tp, item) for item in cast(list[Any], value)]
    if not isinstance(value, dict) or (named is not None and not isinstance(named, GraphQLObjectType)):
        return cast(Any, value)  # a scalar; a JSON one is the action's own value, as REST sends it
    names: dict[str, str] = {} if named is None else view.python_names(named.name)
    fields: dict[str, GraphQLField] = {} if named is None else named.fields
    out: dict[str, Any] = {}
    for key, item in cast(dict[str, Any], value).items():
        if key in names:
            out[names[key]] = _rest_shape(view, _type(fields[key]), item)
        else:
            out[snake(key)] = _rest_shape(view, None, item)
    return out
