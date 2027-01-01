"""`Model`: data-only declarations, turned into tables behind the scenes.

    class Order(Model):
        customer: Customer                       # belongs-to: `customer_id` + FK
        customer_id: int                         # optional: declares the FK column for typing
        total: Decimal
        status: Literal["pending", "approved"] = "pending"
        items: HasMany["OrderItem"]              # reverse of OrderItem.order

        class Meta:
            expose = ["list", "get"]

Every model gets `id`, `created_at` and `updated_at`; in an app with the
`organizations` feature, tenant models (the default) also get `organization_id`.
Generated columns can be annotated for the type checker (`customer_id: int`,
`organization_id: int` on a tenant model): the annotation must match the
generated column and adds nothing else. The declaration is validated completely
before anything is registered, so a bad declaration leaves no trace.

`class Base(Model, abstract=True)` declares fields, relations and `Meta` defaults that concrete subclasses
inherit (`bast.models.inheritance`); it has no table and is never registered. Subclassing a concrete model is
refused.

Declaring a model only records it. Its table is built when the app starts, by
`registry.configure(features=...)`, because what it holds depends on the app's
features: the organization column (and per-organization unique constraints),
fields declared `field(requires=...)`, and whether the model exists at all
(`Meta.requires` / `Meta.excluded_by`).
"""

import builtins
import sys
import uuid
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, Final, ForwardRef, Literal, Self, cast, get_args, get_origin

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import Column, ForeignKey, Index, MetaData, Table, UniqueConstraint
from sqlalchemy import ColumnElement, text
from sqlalchemy.dialects import mssql, postgresql
from sqlalchemy.ext.compiler import compiles

from bast._annotations import evaluate_reference, shown
from bast._naming import pluralize, snake_case
from bast.errors import ConfigurationError, NotFound
from bast.models import registry
from bast.modules import FEATURES
from bast.models.append_only import (
    append_only_triggers,
    is_append_only,
    refuse_reference_actions,
    refuse_row_operations,
)
from bast.models.ddl import add_switched_off_index, add_table_schema
from bast.models.inheritance import (
    AbstractDeclaration,
    Entry,
    accumulated,
    collect,
    is_classvar,
    merged_meta,
    own_entries,
)
from bast.models.table_schema import Index as SchemaIndex
from bast.models.table_schema import TableSchema, Trigger, parse_table_schema
from bast.models.fields import (
    DECIMAL_MAX_DIGITS,
    DECIMAL_MAX_PLACES,
    DECIMAL_PRECISION,
    DECIMAL_SCALE,
    ID_TYPE,
    MISSING,
    ON_DELETE_VALUES,
    FieldOptions,
    FieldSpec,
    OnDelete,
    UnsupportedType,
    UTCDateTime,
    column_type,
    decimal_digits,
    fits_digits,
    literal_values,
    server_utc_now,
    string_type,
    unwrap_field,
    unwrap_optional,
)
from bast.models.values import field_check

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler
    from pydantic.json_schema import JsonSchemaValue
    from pydantic_core import CoreSchema

    from bast.cache.declare import Cached
    from bast.search.declaration import SearchSpec
    from bast.search.results import SearchPage
    from bast.models.on_delete import Blocker, Referrer
    from bast.models.query import Q, Query
    from bast.models.values import ModelRules

Operation = Literal["list", "get", "create", "update", "delete"]
type Pagination = Literal["cursor", "offset"]
"""How a model's generated `list` pages (`Meta.pagination`)."""
OPERATIONS: Final[frozenset[str]] = frozenset({"list", "get", "create", "update", "delete"})
META_OPTIONS: Final[frozenset[str]] = frozenset(
    {
        "table", "global_model", "expose", "tools", "plural", "requires", "excluded_by", "cached", "subscriptions",
        "search", "public_id", "indexes", "checks", "triggers", "external", "pagination",
    }
)


@dataclass
class Relation:
    """A belongs-to or has-many relation; `target`/`remote_column` are set by `registry.configure()`."""

    name: str
    kind: Literal["belongs_to", "has_many"]
    target_name: str
    column: str | None = None  # belongs-to: the local foreign key column, `<name>_id`
    nullable: bool = False
    target: "type[Model] | None" = None
    remote_column: str | None = None  # has-many: the foreign key column on the target
    requires: str | None = None  # belongs-to: the feature without which the relation does not exist
    keeps_column: bool = False  # belongs-to: `<name>_id` is annotated, so it stays when `requires` is off
    on_delete: OnDelete | None = None  # belongs-to: `field(on_delete=...)`; None: no ON DELETE (NO ACTION)


@dataclass
class ModelInfo:
    """Everything Bast knows about a declared model.

    `declared_fields` and `declared_relations` are what the class declares; `fields`, `relations`
    and `tenant` are what exists in the app's features, set by `registry.configure()`.
    """

    name: str
    table_name: str
    plural: str
    global_model: bool
    expose: tuple[Operation, ...]
    declared_fields: dict[str, FieldSpec]  # writable columns, in declaration order
    declared_relations: dict[str, Relation]
    requires: tuple[str, ...] = ()
    excluded_by: tuple[str, ...] = ()
    tools: tuple[Operation, ...] = ()
    cached: "dict[str, Cached]" = dataclass_field(default_factory=lambda: {})
    """`Meta.cached`: the cache of the generated `list` and `get`, by operation."""
    subscriptions: tuple[Literal["created", "updated", "deleted"], ...] = ()
    """`Meta.subscriptions`: the changes a client may subscribe to over GraphQL."""
    pagination: "Pagination" = "cursor"
    """`Meta.pagination`: how the generated `list` pages, by cursor (`first`, `after`: a `Page`) or by number
    (`page`, `page_size`: an `OffsetPage` with the total)."""
    stamps: frozenset[str] = frozenset()
    """The belongs-to relations stamped with the acting user at the flush (`created_by`, `updated_by`): the names
    every class in the model's MRO lists in `__bast_stamps__` (`bast.auth.CreatedBy`, `bast.auth.UserStamps`), each
    checked to be a nullable belongs-to to `User` with `on_delete="set_null"` (`restrict` once the model is
    append-only, whose rows are never changed). Never a door input (`bast.crud`)."""
    search: "SearchSpec | None" = None
    """`Meta.search`: what is searched, filtered and faceted, checked at declaration."""
    declared_public_id: str | None = None
    """`Meta.public_id`: the field that is the model's public id, whatever the app's `public_ids`."""
    table_schema: TableSchema = dataclass_field(default_factory=TableSchema)
    """`Meta.indexes`, `checks`, `triggers` and `external` (`bast.models.table_schema`)."""
    public_id: str | None = None
    """The field clients see as `id` instead of the primary key (`Meta.public_id`, else the app's `public_ids`),
    set by `registry.configure()`; None: the primary key is the id clients see. See `bast.models.ids`."""
    public_references: dict[str, str] = dataclass_field(default_factory=lambda: {})
    """Each `<name>_id` column (a belongs-to's, and `organization_id`) whose target has a public id, by the
    mapped attribute holding that target's public id (`bast.models.ids.reference_attribute`), set by
    `registry.configure()`: what the output shows for the column."""
    fields: dict[str, FieldSpec] = dataclass_field(default_factory=lambda: {})
    relations: dict[str, Relation] = dataclass_field(default_factory=lambda: {})
    referrers: "tuple[Referrer, ...]" = ()
    """Every mapped belongs-to with an `on_delete` action that targets this model, by model name then column, set
    by `registry.configure()`: what deleting one of its rows does to other rows (`bast.models.on_delete`)."""
    blockers: "tuple[Blocker, ...]" = ()
    """Every mapped model's foreign key to this model that refuses deleting a referenced row, by model name then
    column, set by `registry.configure()`: what Bast checks on SQLite, whose foreign keys it leaves off."""
    tenant: bool = False
    """The model has an `organization_id` and is scoped to the context's organization: a model not
    declared global, in an app with the `organizations` feature."""
    owned_by: str | None = None
    """The column tying each row of a global model to an organization (`organization_column`), in an app with the
    `organizations` feature; else None. The generated `create` sets it from the call. Set by `registry.configure()`."""
    never_inputs: tuple[str, ...] = ()
    """The columns left out of what a client sends because they are `owned_by`; before `registry.configure()`, each one
    that could turn out to be: an app may build an input class while its modules load."""
    mapped: bool = False
    schemas: dict[str, type[BaseModel]] = dataclass_field(default_factory=lambda: {})
    adapters: dict[str, "TypeAdapter[Any]"] = dataclass_field(default_factory=lambda: {})
    """Cached pydantic adapters over the output model (`output_adapter`, `output_list_adapter`)."""
    value_rules: "ModelRules | None" = None
    """What each column holds (`bast.models.values`), built at the first check and cleared by `apply_features`."""
    extension_fields: dict[str, FieldSpec] = dataclass_field(default_factory=lambda: {})
    """Fields the app's extensions add after the declared ones (`bast.models.extensions`), set by
    `registry.configure()` before `apply_features` and cleared when it starts over."""
    extension_relations: dict[str, Relation] = dataclass_field(default_factory=lambda: {})
    """Relations the app's extensions add after the declared ones, set and cleared as `extension_fields`."""
    extension_schema: TableSchema = dataclass_field(default_factory=TableSchema)
    """The extensions' `Meta.indexes` and `checks`, built after the model's own (`build_table`)."""
    extension_server_defaults: dict[str, str] = dataclass_field(default_factory=lambda: {})
    """Database defaults of the extensions' NOT NULL constant columns (column name to value)."""

    def __post_init__(self) -> None:
        self.fields = dict(self.declared_fields)
        self.relations = dict(self.declared_relations)
        self.never_inputs = self._possible_owners() if self.global_model else ()

    def _possible_owners(self) -> tuple[str, ...]:
        """The organization columns up to the first one that every app with organizations has."""
        found: list[str] = []
        for column in self.organization_columns:
            found.append(column)
            spec = self.declared_fields[column]
            kept = spec.relation is not None and self.declared_relations[spec.relation].keeps_column
            if kept or spec.requires in (None, "organizations"):
                break
        return tuple(found)

    @property
    def organization_columns(self) -> tuple[str, ...]:
        """Each column the model declares that names an organization, in any app: `organization_id` first, then those of
        its belongs-to `Organization`, in declaration order."""
        named = ("organization_id",) if "organization_id" in self.declared_fields else ()
        relations = [each for each in self.declared_relations.values() if each.kind == "belongs_to"]
        return named + tuple(each.column for each in relations if each.target_name == "Organization" and each.column)

    @property
    def organization_column(self) -> str | None:
        """See `bast.models.extensions.organization_column`."""
        return next((column for column in self.organization_columns if column in self.fields), None)

    @property
    def triggers(self) -> tuple[Trigger, ...]:
        return self.table_schema.triggers

    @property
    def external(self) -> tuple[str, ...]:
        return self.table_schema.external

    @property
    def attribute_names(self) -> frozenset[str]:
        base = {"id", "created_at", "updated_at"}
        if self.tenant:
            base.add("organization_id")
        return frozenset(base | set(self.fields) | set(self.relations))

    def enabled(self, features: frozenset[str]) -> bool:
        """Whether the model exists in an app with `features` (its `Meta.requires` and `excluded_by`)."""
        return set(self.requires) <= features and not set(self.excluded_by) & features

    def apply_features(self, features: frozenset[str], public_ids: str | None = None) -> None:
        """Set `fields`, `relations`, `tenant` and `public_id` to what exists with `features` and the app's
        `public_ids` (the field name every model's public id has, or None). The app's extensions
        (`extension_fields`, `extension_relations`) count as declared, after the model's own.

        A field or belongs-to whose `requires` is off is left out; such a belongs-to's `<name>_id`
        stays as a plain column if the model annotates it. With `public_ids` and no `Meta.public_id`, the
        model's public id is its field of that name, generated when it declares none (`public_id_field`)."""
        declared_relations = self.declared_relations | self.extension_relations
        fields: dict[str, FieldSpec] = {}
        for name, spec in (self.declared_fields | self.extension_fields).items():
            if spec.requires is None or spec.requires in features:
                fields[name] = spec
            elif spec.relation is not None and declared_relations[spec.relation].keeps_column:
                fields[name] = replace(spec, relation=None, requires=None)
        self.fields = fields
        self.relations = {
            name: relation
            for name, relation in declared_relations.items()
            if relation.requires is None or relation.requires in features
        }
        self.tenant = not self.global_model and "organizations" in features
        self.owned_by = self.organization_column if self.global_model and "organizations" in features else None
        self.never_inputs = () if self.owned_by is None else (self.owned_by,)
        self.public_id = None
        self.public_references = {}
        name = self.declared_public_id or public_ids
        if name is not None:
            spec = fields.get(name)
            if spec is None:
                if self.declared_public_id is not None or name in self.relations or name in _GENERATED_COLUMNS:
                    raise ConfigurationError(
                        f"{self.name}.Meta.public_id names {name!r}, which is not a field"
                        if self.declared_public_id is not None
                        else f"{self.name}: public_ids names {name!r}, which this model uses for something else"
                    )
                spec = fields[name] = public_id_field(name)
            _check_public_id(f"{self.name}.{name}", spec)
            self.public_id = name
        self.value_rules = None
        self.schemas.clear()
        self.adapters.clear()


_GENERATED_COLUMNS: Final = frozenset({"id", "created_at", "updated_at", "organization_id"})


def public_id_field(name: str) -> FieldSpec:
    """The public id a model gets from the app's `public_ids` when it declares no field of that name:
    `<name>: UUID = field(unique=True, default=uuid4, read_only=True)` (unique across the whole table, on a
    tenant model too: other unique fields of a tenant model are unique per organization)."""
    return FieldSpec(name=name, python_type=uuid.UUID, nullable=False, default=uuid.uuid4, unique=True, read_only=True)


def _check_public_id(where: str, spec: FieldSpec) -> None:
    """A public id identifies one record for good: a plain, unique, non-null, visible, read_only UUID or str field."""
    problem = None
    if spec.relation is not None:
        problem = "cannot be a relation's id column"
    elif spec.python_type is not uuid.UUID and spec.python_type is not str:
        problem = "must be a UUID or a str field"
    elif not spec.unique:
        problem = "must be unique (field(unique=True))"
    elif spec.nullable:
        problem = "cannot be nullable"
    elif spec.hidden:
        problem = "cannot be hidden: clients use it to name the record"
    elif not spec.read_only:
        problem = "must be read_only (field(read_only=True)): clients name the record by it, so it never changes"
    if problem is not None:
        raise ConfigurationError(f"{where}: a public id {problem}")


class Model:
    """Base class for Bast models. Subclass it and annotate fields; never instantiate it directly."""

    __table__: ClassVar[Table]
    __bast__: ClassVar[ModelInfo]

    id: int
    created_at: datetime
    updated_at: datetime
    # `organization_id` is deliberately not declared here: global models have no such column.
    # Tenant models that read it declare `organization_id: int` themselves.

    def __init_subclass__(cls, *, abstract: bool = False, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        _declare(cls, abstract=abstract)

    def __init__(self, **values: Any) -> None:
        info = type(self).__bast__
        unknown = set(values) - info.attribute_names
        if unknown:
            raise TypeError(f"{type(self).__name__} has no field(s) {', '.join(sorted(unknown))}")
        for spec in info.fields.values():
            if spec.name not in values and spec.has_default:
                setattr(self, spec.name, spec.make_default())
        for name, value in values.items():
            setattr(self, name, value)

    # --- querying and persistence (implemented in query.py / persistence.py) --------------------

    @classmethod
    def query(cls) -> "Query[Self]":
        """A query over this model, scoped to the current context when it runs."""
        from bast.models.query import Query

        if is_abstract(cls):
            raise _abstract_model_error(cls.__name__)

        return Query(cls)

    @classmethod
    def where(cls, *groups: "Q", **filters: Any) -> "Query[Self]":
        """`Model.query().where(...)`: keyword filters, and `bast.Q` groups for OR."""
        return cls.query().where(*groups, **filters)

    @classmethod
    async def find(cls, id: int) -> Self | None:
        """The record with this id in the current scope, or None."""
        return await cls.query().where(id=id)._only()  # pyright: ignore[reportPrivateUsage]

    @classmethod
    async def find_or_fail(cls, id: int) -> Self:
        """The record with this id in the current scope; raises NotFound otherwise."""
        record = await cls.query().where(id=id)._only()  # pyright: ignore[reportPrivateUsage]
        if record is None:
            raise NotFound(f"{cls.__name__} not found")
        return record

    @classmethod
    async def _load_input(cls, value: Any, *, across: bool = False) -> Self:
        """For framework use (the record loader): the record a validated input id names (`bast.models.ids`), of any
        organization with `across`."""
        from bast.models.ids import load_record

        return cast(Self, await load_record(cls, value, across=across))

    @classmethod
    async def find_by_public_id(cls, value: Any) -> Self | None:
        """The record with this public id (`Meta.public_id`, or the app's `public_ids`) in the current scope, or
        None (also for a value that is no public id of this model). `ConfigurationError` without a public id."""
        from bast.models.ids import find_by_public_id

        return cast(Self | None, await find_by_public_id(cls, value))

    @classmethod
    async def find_by_public_id_or_fail(cls, value: Any) -> Self:
        """The record with this public id in the current scope; raises NotFound otherwise."""
        record = await cls.find_by_public_id(value)
        if record is None:
            raise NotFound(f"{cls.__name__} not found")
        return record

    @classmethod
    async def search(
        cls,
        q: str,
        *,
        first: int | None = None,
        after: str | None = None,
        facets: "bool | Sequence[str]" = False,
        across_organizations: bool = False,
        **filters: Any,
    ) -> "SearchPage[Self]":
        """Full-text search of this model's records in the current context, scoped as `list` is (organization
        first, then the actor's policy scopes): `await Contract.search("late fee", status="signed", facets=True)`.

        A global model whose rows belong to an organization is searched in the context's, as its generated list is.
        `across_organizations=True` searches every organization's rows of such a model; a tenant model stays in its
        own.

        `filters` are the model's declared `Meta.search` filters, `facets` the declared facets to count (`True`
        for all). Raises `ConfigurationError` when the `search` feature is off or the model has no
        `Meta.search`, and `InvalidInput` for an unusable query, filter, facet or cursor."""
        from bast.hooks import get_hooks

        if get_hooks().search is None:
            raise ConfigurationError("the search feature is off: add 'search' to features in config/app.py")
        if cls.__bast__.search is None:
            raise ConfigurationError(f"{cls.__name__} is not searchable: declare what it searches in Meta.search")
        from bast.search.database import search_model  # lazy: nothing of search is imported with it off

        return await search_model(
            cls, q, first=first, after=after, facets=facets, across_organizations=across_organizations, filters=filters
        )

    async def save(self) -> None:
        """Insert or update this record in the current context."""
        from bast.models.persistence import save

        await save(self)

    async def delete(self) -> None:
        """Delete this record in the current context."""
        from bast.models.persistence import delete

        await delete(self)

    async def related(self, name: str) -> Any:
        """Load a relation through the scoped query API: the instance (or None), or a list for HasMany."""
        from bast.models.persistence import related

        return await related(self, name)

    @classmethod
    def input_model(cls, partial: bool = False) -> type[BaseModel]:
        """Pydantic model for create (`partial=False`) or update (`partial=True`) input.

        Excludes id, timestamps and the row's organization; belongs-to is `<name>_id: int`. A class built before
        `Bast(...)` knows the app's features, as while its modules load, leaves out a global model's `organization_id` (or
        its belongs-to `Organization`) even in an app without organizations. There, build the class after `Bast(...)`, or
        rename the field, to keep it.
        """
        from bast.models.schema import build_input_model

        key = "patch" if partial else "input"
        schemas = cls.__bast__.schemas
        if key not in schemas:
            schemas[key] = build_input_model(cls, partial=partial)
        return schemas[key]

    @classmethod
    def output_model(cls) -> type[BaseModel]:
        """Pydantic model that reads an instance (`model_validate(obj)`) for output."""
        from bast.models.schema import build_output_model

        schemas = cls.__bast__.schemas
        if "output" not in schemas:
            schemas["output"] = build_output_model(cls)
        return schemas["output"]

    @classmethod
    def output_adapter(cls) -> "TypeAdapter[BaseModel]":
        """`output_model()` as an adapter: reads an instance (`from_attributes=True`), dumps JSON bytes."""
        adapters = cls.__bast__.adapters
        if "output" not in adapters:
            adapters["output"] = TypeAdapter(cls.output_model())
        return adapters["output"]

    @classmethod
    def output_list_adapter(cls) -> "TypeAdapter[list[BaseModel]]":
        """A list of `output_model()`s, validated and dumped in one call (a page of records)."""
        adapters = cls.__bast__.adapters
        if "output_list" not in adapters:
            list_of_outputs: Any = list.__class_getitem__(cls.output_model())  # list[<output model>]
            adapters["output_list"] = TypeAdapter(list_of_outputs)
        return adapters["output_list"]

    # --- as a Pydantic field type (a record inside a result class) -------------------------------

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: "GetCoreSchemaHandler") -> "CoreSchema":
        """A record as a field of a Pydantic model, dataclass or TypedDict: validated as an instance of
        `cls`; dumped in JSON mode through `output_model()` (`to_jsonable`, so a hidden field never leaves and
        a public id is `id`), and in Python mode as the record itself."""
        from pydantic_core import core_schema

        def record_json(record: object) -> Any:
            """A record held by a result class, in JSON mode: its output model's dump (`to_jsonable`). Anything
            but a `cls` record (a dict built by hand, say) is refused, naming types only, never dumped by
            inference, which would send its keys."""
            if not isinstance(record, cls):
                raise TypeError(f"Expected `{cls.__name__}`, got input_type={type(record).__name__}")
            return _record_json(record)

        return core_schema.is_instance_schema(
            cls, serialization=core_schema.plain_serializer_function_ser_schema(record_json, when_used="json")
        )

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: "CoreSchema", handler: "GetJsonSchemaHandler") -> "JsonSchemaValue":
        """The JSON Schema of `output_model()`: what a record dumps as."""
        return handler(cls.output_model().__pydantic_core_schema__)


def _record_json(record: Model) -> Any:
    """A record held by a result class, in JSON mode: its output model's dump (`to_jsonable`)."""
    from bast.serialization import to_jsonable

    return to_jsonable(record)


if TYPE_CHECKING:
    _Records = Sequence
else:

    class _Records[T]:
        """Nothing when the app runs: the annotation is read when the model is declared, and never made."""


class HasMany[T: Model](_Records[T]):
    """Annotation for the reverse side of a belongs-to: `items: HasMany["OrderItem"]`.

    Load it explicitly with `await order.related("items")`, or for a whole list with `Order.query().with_related("items")`,
    after which `order.items` holds the records. To a type checker it is a sequence nothing can be added to, because
    adding a record to it would save nothing: save the record with its link set instead.
    """


# --- declaration -------------------------------------------------------------------------------


class _ModelRef:
    """Stand-in for a model name that is not defined yet (a forward reference)."""

    ref_name: ClassVar[str]


class _AnnotationNamespace(dict[str, Any]):
    """Locals for evaluating string annotations: unknown names become model references."""

    def __init__(self, module_globals: dict[str, Any]) -> None:
        super().__init__()
        self._globals = module_globals

    def __missing__(self, key: str) -> Any:
        if key in self._globals or hasattr(builtins, key):
            raise KeyError(key)  # let eval fall through to globals / builtins
        if key in registry.models:
            return registry.models[key]
        return type(key, (_ModelRef,), {"ref_name": key})


def _evaluate(cls: type, annotation: Any) -> Any:
    module = sys.modules.get(cls.__module__)
    module_globals: dict[str, Any] = dict(vars(module)) if module is not None else {}
    unknown = _AnnotationNamespace(module_globals)
    if isinstance(annotation, str):
        return eval(annotation, module_globals, unknown)  # noqa: S307
    if sys.version_info >= (3, 14):
        if isinstance(annotation, ForwardRef):  # written with no quotes, with a name that did not exist yet
            return evaluate_reference(annotation, cls, module_globals, unknown)
    return annotation


def _model_name(where: str, target: Any) -> str | None:
    """The model name an annotation refers to, or None if it is not a model reference. An abstract model is
    refused: it has no table to point at."""
    if isinstance(target, str):
        return target if target.isidentifier() else None
    forward_arg = getattr(target, "__forward_arg__", None)  # typing.ForwardRef
    if isinstance(forward_arg, str):
        return _model_name(where, forward_arg)
    if isinstance(target, type) and issubclass(target, _ModelRef):
        return target.ref_name
    if isinstance(target, type) and issubclass(target, Model) and target is not Model:
        if is_abstract(target):
            raise ConfigurationError(
                f"{where}: {target.__name__} is an abstract model, which has no table; "
                "point the relation at a concrete model"
            )
        return target.__name__
    return None


def is_abstract(model: type) -> bool:
    """Whether `model` itself was declared `abstract=True` (its subclasses are not, unless they say so)."""
    return "__bast_abstract__" in vars(model)


def _is_concrete(klass: type) -> bool:
    return issubclass(klass, Model) and klass is not Model and not is_abstract(klass)


class _AbstractModel:
    """The `__bast__` of an abstract model: every attribute is a ConfigurationError, so querying it, building
    it, or asking for its schemas says plainly that it has no table."""

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str) -> Any:
        if attr.startswith("__"):  # hasattr, getattr(default), copy and pickle probe dunders: absent, not an error
            raise AttributeError(attr)
        raise _abstract_model_error(self._name)


def _abstract_model_error(name: str) -> ConfigurationError:
    return ConfigurationError(f"{name} is an abstract model: it has no table; declare a concrete subclass")


@dataclass(frozen=True)
class _Meta:
    table: str
    plural: str
    global_model: bool
    expose: tuple[Operation, ...]
    requires: tuple[str, ...]
    excluded_by: tuple[str, ...]
    tools: tuple[Operation, ...] = ()
    cached: "dict[str, Cached]" = dataclass_field(default_factory=lambda: {})
    subscriptions: tuple[Literal["created", "updated", "deleted"], ...] = ()
    search: Any = None  # the raw `Meta.search`, parsed once the fields are known
    public_id: str | None = None
    table_schema: "dict[str, Any]" = dataclass_field(default_factory=lambda: {})
    """The raw `Meta.indexes`, `checks`, `triggers` and `external`, parsed once the fields are known."""
    pagination: "Pagination" = "cursor"


def _subscription_events(
    where: str, raw: Any, expose: tuple[Operation, ...], *, append_only: str | None
) -> tuple[Literal["created", "updated", "deleted"], ...]:
    """`Meta.subscriptions` as event names: `True` is all three; False, None or an empty list is none. On an
    append-only model (`append_only` is its name) `True` is `created`, the only one that happens."""
    from bast.subscriptions import MODEL_EVENTS

    if raw is None or raw is False or (isinstance(raw, list | tuple) and not raw):
        return ()
    if raw is True:
        events = MODEL_EVENTS if append_only is None else ("created",)
    elif isinstance(raw, list | tuple):
        items: list[Any] = list(cast(Any, raw))
        if not all(isinstance(item, str) and item in MODEL_EVENTS for item in items) or len(set(items)) != len(items):
            raise ConfigurationError(
                f"{where} must be True or a list of distinct events: {', '.join(MODEL_EVENTS)}"
            )
        events = tuple(items)
        if append_only is not None:
            refuse_row_operations(where, append_only, events, ("updated", "deleted"))
    else:
        raise ConfigurationError(f"{where} must be True or a list of events: {', '.join(MODEL_EVENTS)}")
    for op in ("list", "get"):
        if op not in expose:
            raise ConfigurationError(
                f"{where} needs {op!r} exposed (subscribing is checked with `list`, delivery with `get`): "
                f"add {op!r} to Meta.expose"
            )
    return cast(tuple[Literal["created", "updated", "deleted"], ...], events)


def _cached_ops(where: str, raw: Any, expose: tuple[Operation, ...]) -> "dict[str, Cached]":
    """`Meta.cached` as {operation: Cached}: one Cached for every exposed `list` and `get`, or a dict naming them."""
    from bast.cache.declare import Cached

    if raw is None:
        return {}
    if isinstance(raw, Cached):
        return {op: raw for op in ("list", "get") if op in expose}
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{where} must be a Cached, or a dict of 'list'/'get' to a Cached")
    out: dict[str, Cached] = {}
    for op, value in cast(dict[object, object], raw).items():
        if op not in ("list", "get"):
            raise ConfigurationError(f"{where}: only 'list' and 'get' can be cached (they do not write), not {op!r}")
        if op not in expose:
            raise ConfigurationError(f"{where} names {op!r}, which is not exposed: add it to Meta.expose")
        if not isinstance(value, Cached):
            raise ConfigurationError(f"{where}[{op!r}] must be a bast.cache.Cached")
        out[op] = value
    return out


def _feature_names(where: str, value: Any) -> tuple[str, ...]:
    items: list[Any] = list(cast(tuple[Any, ...], value)) if isinstance(value, list | tuple) else [None]
    if not all(isinstance(item, str) and item in FEATURES for item in items):
        raise ConfigurationError(f"{where} must be a list of feature names: {', '.join(FEATURES)}")
    return tuple(cast(list[str], items))


def _operations(where: str, raw: Any) -> tuple[Operation, ...]:
    items: list[Any] = list(cast(tuple[Any, ...], raw)) if isinstance(raw, list | tuple) else [None]
    if not all(isinstance(op, str) and op in OPERATIONS for op in items):
        raise ConfigurationError(f"{where} must be a list of {', '.join(sorted(OPERATIONS))}")
    return cast(tuple[Operation, ...], tuple(items))


def _meta_options(cls: type) -> dict[str, Any]:
    """The options of the `Meta` written on `cls` itself; an unknown one is refused."""
    meta: Any = cls.__dict__.get("Meta")
    meta_vars = cast(dict[str, Any], vars(meta)) if meta is not None else {}
    options = {key: value for key, value in meta_vars.items() if not key.startswith("__")}
    unknown = set(options) - META_OPTIONS
    if unknown:
        raise ConfigurationError(
            f"{cls.__name__}.Meta: unknown option(s) {', '.join(sorted(unknown))}; "
            f"allowed: {', '.join(sorted(META_OPTIONS))}"
        )
    return options


ACCUMULATED_OPTIONS: Final = ("indexes", "checks")
"""Table-level schema options that add up along the hierarchy: a child adds to its abstract bases', never drops."""


def _check_abstract_meta(name: str, own: dict[str, Any]) -> None:
    """What an abstract model's own `Meta` cannot set: what names one table, since every child is a table."""
    for option in ("table", "plural"):
        if option in own:
            raise ConfigurationError(f"{name}.Meta.{option}: a table name is per model; set it on each concrete model")
    for option in ("triggers", "external"):
        if option in own:
            raise ConfigurationError(f"{name}.Meta.{option}: names objects on one table; set it on each concrete model")
    indexes: Any = own.get("indexes")
    if isinstance(indexes, list | tuple) and any(
        isinstance(index, SchemaIndex) and index.name is not None for index in cast("Sequence[Any]", indexes)
    ):
        raise ConfigurationError(
            f"{name}.Meta.indexes: an index on an abstract model cannot set name; its name is made per table"
        )


def _inherited_options(cls: type, own: dict[str, Any]) -> dict[str, Any]:
    """`Meta` options of `cls`: each option from the nearest class that sets it (`merged_meta`), except the
    table-level schema in `ACCUMULATED_OPTIONS`, which is every abstract base's, base first, then its own."""
    options = merged_meta(cls, own)
    for option in ACCUMULATED_OPTIONS:
        if option in options:
            options[option] = accumulated(cls, own, option)
    return options


def _parse_meta(cls: type, options: dict[str, Any]) -> _Meta:
    """`options` (the merged `Meta` of `cls`) checked; the table name and plural default to `cls`'s own name."""
    global_model = options.get("global_model", False)
    if not isinstance(global_model, bool):
        raise ConfigurationError(f"{cls.__name__}.Meta.global_model must be a bool")
    expose = _operations(f"{cls.__name__}.Meta.expose", options.get("expose", []))
    tools = _operations(f"{cls.__name__}.Meta.tools", options.get("tools", []))
    for op in tools:
        if op not in expose:
            raise ConfigurationError(
                f"{cls.__name__}.Meta.tools names {op!r}, which is not exposed: "
                f"add it to Meta.expose or remove it from Meta.tools"
            )
    if is_append_only(cls):
        refuse_row_operations(f"{cls.__name__}.Meta.expose", cls.__name__, expose, ("update", "delete"))
    plural = options.get("plural") or pluralize(snake_case(cls.__name__))
    table = options.get("table") or plural
    if not isinstance(plural, str) or not isinstance(table, str):
        raise ConfigurationError(f"{cls.__name__}.Meta.table and Meta.plural must be strings")
    requires = _feature_names(f"{cls.__name__}.Meta.requires", options.get("requires", ()))
    excluded_by = _feature_names(f"{cls.__name__}.Meta.excluded_by", options.get("excluded_by", ()))
    cached = _cached_ops(f"{cls.__name__}.Meta.cached", options.get("cached"), expose)
    subscriptions = _subscription_events(
        f"{cls.__name__}.Meta.subscriptions", options.get("subscriptions"), expose,
        append_only=cls.__name__ if is_append_only(cls) else None,
    )
    public_id = options.get("public_id")
    if public_id is not None and (not isinstance(public_id, str) or not public_id):
        raise ConfigurationError(f"{cls.__name__}.Meta.public_id must be a string: the name of a field")
    pagination = options.get("pagination", "cursor")
    if pagination not in ("cursor", "offset"):
        raise ConfigurationError(f"{cls.__name__}.Meta.pagination must be \"cursor\" or \"offset\", got {pagination!r}")
    return _Meta(
        table, plural, global_model, expose, requires, excluded_by, tools, cached, subscriptions,
        options.get("search"), public_id,
        {key: options[key] for key in ("indexes", "checks", "triggers", "external") if key in options},
        pagination,
    )


def _declare(cls: type[Model], *, abstract: bool = False) -> None:
    """Validate the declaration of `cls` completely, then record it: an abstract model keeps its own entries and
    `Meta` for its subclasses (`__bast_abstract__`) and is not registered; a concrete one is registered with every
    field it declares or inherits."""
    name = cls.__name__
    if any(_is_concrete(base) for base in cls.__mro__[1:]):
        raise ConfigurationError(f"{name}: subclassing another model is not supported")
    own = _meta_options(cls)
    if abstract:
        _check_abstract_meta(name, own)
    elif name in registry.models:
        raise ConfigurationError(f"A model named {name!r} is already declared")

    meta = _parse_meta(cls, _inherited_options(cls, own))
    if not abstract and any(model.__bast__.table_name == meta.table for model in registry.models.values()):
        raise ConfigurationError(f"{name}: table {meta.table!r} is already used by another model")

    record = own_entries(cls)  # before the defaults are removed below
    entries = collect(cls, is_abstract_model=is_abstract, is_model=lambda klass: issubclass(klass, Model), evaluate=_evaluate)
    fields, relations, search, table_schema = _parse(cls, entries, meta, abstract=abstract)
    stamps = _stamps(cls, fields, relations)
    if is_append_only(cls):
        refuse_reference_actions(name, relations, stamps)
        if not abstract:
            table_schema = _with_append_only_triggers(name, meta.table, table_schema)

    # Everything is validated: record the declaration (`registry.configure()` builds a concrete model's table).
    for entry in record:
        if entry.attr in cls.__dict__ and (entry.attr in fields or entry.attr in relations):
            delattr(cls, entry.attr)  # defaults live on the column / FieldSpec, not the class
    if abstract:
        cls.__bast_abstract__ = AbstractDeclaration(tuple(record), own)  # pyright: ignore[reportAttributeAccessIssue]
        cls.__bast__ = cast(ModelInfo, _AbstractModel(name))
        return
    cls.__bast__ = ModelInfo(
        name=name,
        table_name=meta.table,
        plural=meta.plural,
        global_model=meta.global_model,
        expose=meta.expose,
        declared_fields=fields,
        declared_relations=relations,
        requires=meta.requires,
        excluded_by=meta.excluded_by,
        tools=meta.tools,
        cached=meta.cached,
        pagination=meta.pagination,
        subscriptions=meta.subscriptions,
        stamps=stamps,
        search=search,
        declared_public_id=meta.public_id,
        table_schema=table_schema,
    )
    registry.register(cls)


def _with_append_only_triggers(name: str, table: str, schema: TableSchema) -> TableSchema:
    """`schema` with the triggers that refuse a change of `table`'s rows before the model's own."""
    added = append_only_triggers(table)
    for trigger in added:
        if trigger.name in (own.name for own in schema.triggers):
            raise ConfigurationError(
                f"{name}.Meta.triggers: Bast adds {trigger.name} to an append-only model: give yours another name"
            )
    return replace(schema, triggers=(*added, *schema.triggers))


_stamp_target: "type[Model] | None" = None
"""Bast's built-in user (`bast.auth.models.User`), which every stamp references: set by `register_stamp_target` when
that class is declared, since this layer never imports auth. Matched by identity, never by name: an app's own model
called `User` is not it."""


def register_stamp_target(model: "type[Model]") -> None:
    """Record `model` as the one class a stamp may reference (`bast.auth.models` calls it for its `User`)."""
    global _stamp_target
    _stamp_target = model


def _is_stamp_target(target_name: str) -> bool:
    """Whether the model declared as `target_name` is Bast's built-in user itself (`register_stamp_target`)."""
    return _stamp_target is not None and registry.models.get(target_name) is _stamp_target


def _stamps(cls: type, fields: dict[str, FieldSpec], relations: "dict[str, Relation]") -> frozenset[str]:
    """The stamps `cls` declares or inherits (every `__bast_stamps__` in its MRO), each checked to be a nullable
    belongs-to to Bast's built-in `User` (by identity) with `on_delete="set_null"`: a stamp holds a user's id, or
    nothing once that user is gone."""
    names = frozenset[str]().union(
        *(cast("frozenset[str]", vars(klass).get("__bast_stamps__", frozenset[str]())) for klass in cls.__mro__)
    )
    for name in sorted(names):
        relation = relations.get(name)
        where = f"{cls.__name__}.{name}"
        if relation is None and name not in fields:
            raise ConfigurationError(f"{where}: __bast_stamps__ names a stamp with no such field")
        if (
            relation is None
            or relation.kind != "belongs_to"
            or not relation.nullable
            or relation.on_delete != "set_null"
            or not _is_stamp_target(relation.target_name)
        ):
            raise ConfigurationError(
                f"{where}: a stamp must be a nullable belongs-to to Bast's built-in User (bast.auth.User) with "
                f"on_delete='set_null': declare it `{name}: User | None = field(on_delete=\"set_null\")`"
            )
    return names


def _where(cls: type, entry: Entry, *, extension: bool = False) -> str:
    """`<Model>.<field>` for error messages, naming the abstract base an inherited field comes from (or, for an
    extension of a built-in model, the extension it comes from)."""
    where = f"{cls.__name__}.{entry.attr}"
    if entry.owner is cls:
        return where
    return f"{where} ({'from' if extension else 'inherited from'} {entry.owner.__name__})"


def _options(value: Any) -> FieldOptions:
    return value if isinstance(value, FieldOptions) else FieldOptions(default=value)


def _parse(
    cls: type, entries: list[Entry], meta: _Meta, *, abstract: bool = False, extension: bool = False
) -> "tuple[dict[str, FieldSpec], dict[str, Relation], SearchSpec | None, TableSchema]":
    """The fields, relations, search and table-level schema `entries` (every attribute `cls` declares or inherits,
    base first) and `meta` declare, checked. Records nothing.

    With `extension`, `entries` are an extension's, parsed in the context of the built-in model `cls`
    (`bast.models.extensions`): errors name them `Model.field (from Extension)`.

    `organization_id` on a global model is a plain field only when a concrete model declares it itself: an
    abstract base's, or an inherited one, is refused (every child would inherit a column only tenants have)."""
    name, global_model = cls.__name__, meta.global_model
    reserved = {"id", "created_at", "updated_at"}
    if not global_model:
        reserved.add("organization_id")
    fields: dict[str, FieldSpec] = {}
    relations: dict[str, Relation] = {}
    by_attr = {entry.attr: entry for entry in entries}

    for entry in entries:
        attr, raw = entry.attr, entry.raw
        where = _where(cls, entry, extension=extension)
        try:
            annotation = _evaluate(entry.owner, raw)
        except Exception as exc:
            raise ConfigurationError(f"{where}: cannot evaluate annotation {shown(raw)} ({exc})") from exc
        if is_classvar(annotation):
            continue
        options = _options(entry.value)
        if options.requires is not None and options.requires not in FEATURES:
            raise ConfigurationError(f"{where}: requires must be a feature name: {', '.join(FEATURES)}")
        if options.on_delete is not None and options.on_delete not in ON_DELETE_VALUES:
            raise ConfigurationError(
                f"{where}: on_delete must be one of {', '.join(repr(value) for value in ON_DELETE_VALUES)}, "
                f"got {options.on_delete!r}"
            )

        if attr == "organization_id" and not global_model:
            _check_generated_annotation(where, annotation, options, nullable=False)
            if options.unique:
                raise ConfigurationError(f"{where}: organization_id cannot be unique")
            continue  # typing-only declaration of the generated tenant column
        if attr == "organization_id" and (abstract or entry.owner is not cls):
            raise ConfigurationError(f"{where}: only a tenant model has organization_id")
        if attr in reserved or hasattr(Model, attr):
            raise ConfigurationError(f"{where}: {attr!r} is reserved by Bast")

        if get_origin(annotation) is HasMany:
            target_name = _model_name(where, get_args(annotation)[0])
            if target_name is None:
                raise ConfigurationError(f"{where}: HasMany[...] needs a model or model name")
            if options != FieldOptions():
                raise ConfigurationError(f"{where}: a HasMany relation takes no default or options")
            relations[attr] = Relation(name=attr, kind="has_many", target_name=target_name)
            continue

        try:
            inner, nullable, marker = unwrap_field(annotation)
        except UnsupportedType as exc:
            why = f": {exc}" if str(exc) else ""
            raise ConfigurationError(f"{where}: unsupported field type {shown(raw)}{why}") from None

        target_name = _model_name(where, inner)
        digits = _decimal_digits(where, inner, options)
        if target_name is not None:
            if options.default is not MISSING or options.max_length is not None:
                raise ConfigurationError(f"{where}: a belongs-to relation takes no default or max_length")
            if options.read_only or options.hidden:
                raise ConfigurationError(f"{where}: read_only and hidden are not supported on a belongs-to relation")
            if options.on_delete == "set_null" and not nullable:
                raise ConfigurationError(
                    f"{where}: on_delete='set_null' needs an optional belongs-to, which the reference can be "
                    f"cleared to: annotate it `{target_name} | None`"
                )
            column = f"{attr}_id"
            unique = options.unique
            if column in fields:  # `<attr>_id: int` was annotated first
                explicit = fields.pop(column)
                if explicit.relation is not None:
                    raise ConfigurationError(f"{where}: column {column!r} is already used")
                unique = unique or explicit.unique
            relations[attr] = Relation(
                name=attr,
                kind="belongs_to",
                target_name=target_name,
                column=column,
                nullable=nullable,
                requires=options.requires,
                keeps_column=column in by_attr,
                on_delete=options.on_delete,
            )
            fields[column] = FieldSpec(
                name=column,
                python_type=int,
                nullable=nullable,
                unique=unique,
                index=True,
                relation=attr,
                requires=options.requires,
            )
            continue

        if options.on_delete is not None:
            raise ConfigurationError(f"{where}: on_delete is only for a belongs-to relation, not a plain field")
        try:
            column_type(inner, options.max_length, digits=digits)
            literal_values(inner)
            if inner is str:
                string_type(
                    max_length=options.max_length,
                    indexed=options.unique or options.index,
                    model=name,
                    field=where.removeprefix(f"{name}."),  # with " (inherited from <Base>)"
                    tenant_unique=options.unique and not global_model,
                )
        except UnsupportedType:
            raise ConfigurationError(f"{where}: unsupported field type {shown(raw)}") from None
        existing = fields.get(attr)
        if existing is not None and existing.relation is not None:
            # `<relation>_id: int` annotated after its belongs-to: typing-only (checked below).
            if options.unique:
                fields[attr] = replace(existing, unique=True)
            continue
        if options.default is None and not nullable:
            raise ConfigurationError(f"{where}: default None needs an optional type (`X | None`)")
        allowed = literal_values(inner)
        if allowed is not None and options.default not in (MISSING, None) and options.default not in allowed:
            raise ConfigurationError(f"{where}: default {options.default!r} is not one of {allowed}")
        fields[attr] = FieldSpec(
            name=attr,
            python_type=inner,
            nullable=nullable,
            default=options.default,
            unique=options.unique,
            index=options.index,
            max_length=options.max_length,
            read_only=options.hidden if options.read_only is None else options.read_only,
            hidden=options.hidden,
            requires=options.requires,
            api_type=None if marker is None else marker.kind,
            max_digits=None if digits is None else digits[0],
            decimal_places=None if digits is None else digits[1],
        )
        if options.default not in (MISSING, None) and not callable(options.default):
            refused = field_check(fields[attr])(options.default)
            if refused is not None and refused.details is not None:
                rule = refused.details[attr][0]["message"]
                raise ConfigurationError(f"{where}: default {options.default!r} is not a value this field holds: {rule}")

    clashes = (set(fields) & set(relations)) | (set(fields) & reserved)
    if clashes:
        raise ConfigurationError(f"{name}: field name(s) clash: {', '.join(sorted(clashes))}")
    for relation in relations.values():
        if relation.column is not None:
            explicit = by_attr.get(relation.column)
            if explicit is not None:  # an annotated FK column must match the relation
                _check_generated_annotation(
                    _where(cls, explicit, extension=extension),
                    _evaluate(explicit.owner, explicit.raw),
                    _options(explicit.value),
                    nullable=relation.nullable,
                )

    search = None
    if meta.search is not None:
        from bast.search.declaration import parse_search  # lazy: the module stays cheap with search off

        search = parse_search(f"{name}.Meta.search", meta.search, fields, relations)
    table_schema = parse_table_schema(
        name,
        meta.table_schema,
        {column: (None if spec.relation else spec.python_type) for column, spec in fields.items()},
        global_model=global_model,
    )
    return fields, relations, search, table_schema


_DIGITS_RULE: Final = (
    f"max_digits is a whole number from 1 to {DECIMAL_MAX_DIGITS} (SQL Server holds at most {DECIMAL_MAX_DIGITS} digits)"
)
_PLACES_RULE: Final = (
    f"decimal_places is a whole number from 0 to {DECIMAL_MAX_PLACES} (MySQL and MariaDB hold at most "
    f"{DECIMAL_MAX_PLACES}) and at most max_digits"
)


def _is_count(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _decimal_digits(where: str, inner: Any, options: FieldOptions) -> tuple[int, int] | None:
    """A `Decimal` field's digits and places, its declared ones or 18 and 2 (`field(max_digits=, decimal_places=)`);
    None for any other field. ConfigurationError for digits on another type, outside what every supported database
    holds (1 to 38 digits, 0 to 30 places, places at most digits), or a default that does not fit them."""
    declared = options.max_digits is not None or options.decimal_places is not None
    if inner is not Decimal:
        if declared:
            raise ConfigurationError(f"{where}: max_digits and decimal_places are only for a Decimal field")
        return None
    digits = DECIMAL_PRECISION if options.max_digits is None else options.max_digits
    places = DECIMAL_SCALE if options.decimal_places is None else options.decimal_places
    if not _is_count(digits, 1, DECIMAL_MAX_DIGITS):
        raise ConfigurationError(f"{where}: {_DIGITS_RULE}")
    if not _is_count(places, 0, DECIMAL_MAX_PLACES) or places > digits:
        raise ConfigurationError(f"{where}: {_PLACES_RULE}")
    default = options.default
    if isinstance(default, Decimal | int) and not isinstance(default, bool) and not fits_digits(default, digits, places):
        raise ConfigurationError(
            f"{where}: default {default!r} does not fit max_digits={digits}, decimal_places={places}"
        )
    return digits, places


def _check_generated_annotation(where: str, annotation: Any, options: FieldOptions, *, nullable: bool) -> None:
    """An annotation of a generated id column (`customer_id`, `organization_id`) must match it."""
    try:
        inner, is_nullable = unwrap_optional(annotation)
    except UnsupportedType:
        inner, is_nullable = None, False
    expected = "int | None" if nullable else "int"
    if inner is not int or is_nullable != nullable:
        raise ConfigurationError(f"{where}: a generated id column must be annotated `{expected}`")
    if (
        options.default is not MISSING
        or options.max_length is not None
        or options.index
        or options.read_only
        or options.hidden
        or options.requires is not None
        or options.max_digits is not None
        or options.decimal_places is not None
    ):
        raise ConfigurationError(
            f"{where}: a generated id column takes no default, index, max_length, max_digits, decimal_places, read_only, "
            "hidden or requires"
        )


def _utcnow() -> datetime:
    return datetime.now(UTC)


def build_table(model: type[Model], metadata: MetaData, *, organization_owners: str = "many") -> Table:
    """The table of `model` as its features left it (`ModelInfo.apply_features`), in `metadata`.

    Foreign keys of belongs-to relations are added by `registry.configure()` once targets resolve. The model's
    `Meta.indexes`, `checks` and `triggers` are added by `bast.models.ddl.add_table_schema`: the public way.
    Bast's own models use private class attributes instead, internal and kept because their constraint names are
    in existing databases: extra unique column sets in `_bast_unique_together`, extra
    indexes in a private `_bast_indexes` one (see `_index`), and database defaults for columns in a private
    `_bast_server_defaults` one (column name to value), so a migration can add a NOT NULL column to rows. The
    app's extensions (`bast.models.extensions`) add their columns after the model's own fields, their database
    defaults (`extension_server_defaults`), and their indexes and checks after the model's own. With
    `organization_owners` "one", a model's private `_bast_one_owner_index` (`Membership`'s) is added too: on MySQL
    and MariaDB, which have no partial indexes, it gets the CASE form (`bast.models.ddl`); with "many" it is kept
    aside (`bast.models.ddl.switched_off_indexes`), so a migration drops it from a database made with "one".
    Only `organization_id`, when the `organizations` feature that its field requires is off, is left out of a set (a set left empty
    is a `ConfigurationError`); any other column the features leave out fails as an unknown column.
    On SQLite the table is AUTOINCREMENT: without it SQLite hands out a deleted row's id again, and stored
    actor references (API keys, tokens) look rows up by id. Other databases never reuse ids; the flag is ignored there.
    """
    info = model.__bast__
    organization = info.declared_fields.get("organization_id")
    drop_organization = (
        organization is not None and organization.requires == "organizations" and "organization_id" not in info.fields
    )

    def kept(columns: tuple[str, ...], attribute: str) -> tuple[str, ...]:
        left = tuple(name for name in columns if not (drop_organization and name == "organization_id"))
        if not left:
            raise ConfigurationError(
                f"{model.__name__}: {attribute} is left empty without the organizations feature "
                "(it names only organization_id)"
            )
        return left

    declared: tuple[tuple[str, ...], ...] = getattr(model, "_bast_unique_together", ())
    together = tuple(kept(columns, "_bast_unique_together") for columns in declared)
    indexes: tuple[tuple[tuple[str, ...], str | None], ...] = getattr(model, "_bast_indexes", ())
    keyed = {name for columns in together for name in columns}
    keys: list[tuple[str, ...]] = list(together)
    for spec in info.fields.values():
        # A tenant model's public id is unique across the whole table: its column's own key (`_columns`).
        if spec.unique and (spec.nullable or (info.tenant and spec.name != info.public_id)):
            keys.append(("organization_id", spec.name) if info.tenant else (spec.name,))
    # Every class's own, nearest last: composed mixins (`SoftDelete`) each add theirs.
    server_defaults: dict[str, str] = {
        name: value
        for klass in reversed(model.__mro__)
        for name, value in cast(dict[str, str], vars(klass).get("_bast_server_defaults", {})).items()
    }
    server_defaults.update(info.extension_server_defaults)  # an app's extensions add theirs after
    table = Table(
        info.table_name, metadata, *_columns(info.fields, info.tenant, keyed, server_defaults, public_id=info.public_id),
        sqlite_autoincrement=True
    )
    for columns in keys:
        _unique_key(table, columns)
    for columns, null in indexes:
        _index(table, kept(columns, "_bast_indexes"), null)
    schema = info.table_schema
    if info.extension_schema.indexes or info.extension_schema.checks:  # an app's extensions add theirs after
        schema = replace(
            schema,
            indexes=schema.indexes + info.extension_schema.indexes,
            checks=schema.checks + info.extension_schema.checks,
        )
    case_form: frozenset[str] = frozenset()
    one_owner: SchemaIndex | None = getattr(model, "_bast_one_owner_index", None)
    if one_owner is not None and organization_owners == "one":
        schema = replace(schema, indexes=(*schema.indexes, one_owner))
        case_form = frozenset({str(one_owner.name)})
    add_table_schema(model.__name__, table, schema, kept, tenant=info.tenant, case_form=case_form)
    if one_owner is not None and organization_owners != "one":  # a database made with "one" may still have it
        add_switched_off_index(model.__name__, table, one_owner, kept, tenant=info.tenant, case_form=True)
    return table


MAX_INDEX_NAME: Final = 63
"""The longest index name PostgreSQL keeps (MySQL allows 64, SQL Server 128)."""


def _index(table: Table, names: tuple[str, ...], null: str | None) -> None:
    """A (non-unique) index of `table` over `names`, declared by a built-in model in `_bast_indexes` as
    `((columns...), null)`: partial to the rows where the column `null` IS NULL when it is given, else over
    every row. Named `ix_<table>_<columns>` (plus `_<null>_null` when partial); a name over 63 characters
    is a ConfigurationError.

    PostgreSQL, SQLite and SQL Server keep only the matching rows. MySQL and MariaDB have no partial
    indexes and index every row: the same queries use it, it is only larger. The filter is written in the
    quoting every one of them reads, whatever database a migration is autogenerated against: `"col"` for
    PostgreSQL and SQLite, `[col]` for SQL Server."""
    name = f"ix_{table.name}_{'_'.join(names)}" + (f"_{null}_null" if null else "")
    if len(name) > MAX_INDEX_NAME:
        raise ConfigurationError(f"{table.name}: the index name {name} is longer than {MAX_INDEX_NAME} characters")
    columns = [table.c[column] for column in names]
    if null is None:
        Index(name, *columns)
        return
    null_column = table.c[null]  # an unknown column fails here, as one in `names` does
    ansi = text(f"{_POSTGRESQL_PREPARER.quote_identifier(null_column.name)} IS NULL")
    Index(
        name,
        *columns,
        postgresql_where=ansi,
        sqlite_where=ansi,
        mssql_where=SqlServerPresent((null_column.name,), present=False),
    )


def _unique_key(table: Table, names: tuple[str, ...]) -> None:
    """A unique key over `names` of `table`: a unique constraint when every column is NOT NULL, else a
    unique index that SQL Server filters to the rows where the nullable columns have a value.

    SQL Server's unique constraints and indexes treat NULL as one value (a second row without a value is
    a duplicate); every other database lets any number of rows have NULL. The filtered index gives SQL
    Server the same rule. Elsewhere `mssql_where` is ignored: a plain unique index, which behaves as the
    constraint would. Named as the constraint would be (`uq_<table>_<columns>`)."""
    columns = [table.c[name] for name in names]
    nullable = [column for column in columns if column.nullable]
    if not nullable:
        table.append_constraint(UniqueConstraint(*columns))
        return
    present = SqlServerPresent(tuple(column.name for column in nullable))
    Index(f"uq_{table.name}_{'_'.join(names)}", *columns, unique=True, mssql_where=present)


class SqlServerPresent(ColumnElement[bool]):
    """`<col> IS NOT NULL AND ...` (or, with `present=False`, `<col> IS NULL AND ...`), quoted as SQL Server
    quotes (`[key] IS NOT NULL`) whatever database compiles it: it is only ever read by SQL Server (an index's
    `mssql_where`), and a migration autogenerated against another database writes it in that database's quoting
    otherwise (`key` on MySQL), which SQL Server rejects."""

    inherit_cache = False  # DDL only: never cached

    def __init__(self, names: tuple[str, ...], *, present: bool = True) -> None:
        self.names = names
        self.present = present


@compiles(SqlServerPresent)
def _sql_server_present(element: SqlServerPresent, compiler: Any, **kw: Any) -> str:
    quote = _MSSQL_PREPARER.quote
    test = "IS NOT NULL" if element.present else "IS NULL"
    return " AND ".join(f"{quote(name)} {test}" for name in element.names)


_MSSQL_PREPARER: Final = mssql.dialect().identifier_preparer
_POSTGRESQL_PREPARER: Final = postgresql.dialect().identifier_preparer


def _columns(
    fields: dict[str, FieldSpec],
    tenant: bool,
    keyed: set[str],
    server_defaults: dict[str, str] | None = None,
    *,
    public_id: str | None = None,
) -> list[Any]:
    items: list[Any] = [Column("id", ID_TYPE, primary_key=True, autoincrement=True)]
    if tenant:
        items.append(
            Column("organization_id", ID_TYPE, ForeignKey("organizations.id"), nullable=False, index=True)
        )
    for spec in fields.values():
        in_key = spec.unique or spec.index or spec.name in keyed
        sa_type = (
            ID_TYPE
            if spec.relation
            else column_type(
                spec.python_type,
                spec.max_length,
                keyed=in_key,
                digits=decimal_digits(spec) if spec.python_type is Decimal else None,
            )
        )
        default: Any = None
        if spec.has_default:
            default = spec.make_default if isinstance(spec.default, dict | list) or spec.default_is_factory else spec.default
        items.append(
            Column(
                spec.name,
                sa_type,
                nullable=spec.nullable,
                default=default,
                index=spec.index,
                server_default=(server_defaults or {}).get(spec.name),
                # A nullable one, and a tenant model's other than its public id (unique per organization), is a key
                # of its own (`_unique_key`); a public id is unique across the whole table, tenant or not.
                unique=spec.unique and not spec.nullable and (not tenant or spec.name == public_id),
            )
        )
    # Timestamps are generated in Python so every backend stores them in the column type's own
    # format (on SQLite, CURRENT_TIMESTAMP's format would not compare equal to bound values, which
    # breaks cursor pagination); the server default covers rows inserted outside Bast.
    items.append(
        Column("created_at", UTCDateTime(), nullable=False, default=_utcnow, server_default=server_utc_now())
    )
    items.append(
        Column(
            "updated_at",
            UTCDateTime(),
            nullable=False,
            default=_utcnow,
            onupdate=_utcnow,
            server_default=server_utc_now(),
        )
    )
    return items
