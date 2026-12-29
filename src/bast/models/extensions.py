"""Extensions: an app's abstract models whose fields join a built-in model's own table.

    class AccountFields(Model, abstract=True):
        is_test: bool = False

    registry.configure(features=..., extensions={User: (AccountFields,)})

`parse_extension` reads the extensions of one target: their fields and relations (parsed as the target's
own, with the target's reserved names, as a global model), their `Meta.indexes` and `Meta.checks` (named
for the target's table) and the database defaults their NOT NULL columns get. `registry.configure` sets
the result on the target's `ModelInfo` before `apply_features`, so everything after reads the extended
`fields` and `relations`. `parse_extension` refuses a belongs-to with `on_delete="cascade"` and a check that
names one of the target's own columns; `check_extension_targets` refuses a belongs-to whose target belongs to
one organization (a tenant model, or a global one with an `organization_id`), once relations resolve.

Bast inserts these models' rows itself, without knowing the app's fields, so an extension field must be
nullable or have a default. An extension adds new names only: never one the target, or another extension
of it, already has. It adds nothing else, so whatever would be dropped is refused: one of Bast's own abstract models
(`ChangeLogged`, `SoftDelete`, ...), a method or a property, a `_bast_` name, a `field(...)` with no annotation
(`_refuse_mixin`, `_refuse_dropped`). This module knows nothing of `bast.auth` or `bast.organizations`: the targets are
whatever models `configure` is given.
"""

import enum
import math
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from functools import cached_property, partial, partialmethod
from types import FunctionType, MethodDescriptorType, MethodType, WrapperDescriptorType
from typing import Any, Final, cast

from bast._naming import snake_case
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.base import Model, Relation, _inherited_options, _Meta, _parse, is_abstract  # pyright: ignore[reportPrivateUsage]
from bast.models.fields import FieldOptions, FieldSpec
from bast.models.inheritance import Entry
from bast.models.table_schema import Check, Index, TableSchema, parse_table_schema

type Extensions = Mapping[type[Model], tuple[type[Model], ...]]
"""The abstract models attached to each built-in model, in order."""

ALLOWED_META: Final = frozenset({"indexes", "checks"})
"""The `Meta` options an extension may set: table-level schema that adds up after the target's own."""

_ADDS_ONLY: Final = "it adds fields to {target} and nothing else, so "
MIXIN_REFUSALS: Final[Mapping[str, str]] = {
    "AppendOnly": "it adds fields to {target}, whose rows Bast changes and deletes; inherit Model instead",
    "ChangeLogged": _ADDS_ONLY + "changes to {target} would not be recorded; inherit Model instead, and call "
    "record_event() (the audit feature) where your code changes one; what Bast's own actions change is still not recorded",
    "CreatedBy": _ADDS_ONLY + "nothing would fill created_by; inherit Model instead, declare "
    '`created_by: User | None = field(on_delete="set_null")` and set it in your code',
    "SoftDelete": _ADDS_ONLY + "it would not change how {target} is deleted; inherit Model instead",
    "UserStamps": _ADDS_ONLY + "nothing would fill created_by and updated_by; inherit Model instead, declare "
    '`created_by: User | None = field(on_delete="set_null")` (and updated_by) and set them in your code',
}
"""Why an extension cannot inherit each of Bast's own abstract models, by class name, and what to do instead. The refusal
does not depend on this list (`_refuse_mixin`): one that is missing here is refused in general words."""


@dataclass(frozen=True)
class ParsedExtension:
    """What a target's extensions add to it: fields and relations after its own, the indexes and checks
    (named for its table), each NOT NULL constant default's database default (column name to SQL text), and
    the name of the extension each field and relation comes from (for errors raised later)."""

    fields: dict[str, FieldSpec]
    relations: dict[str, Relation]
    schema: TableSchema
    server_defaults: dict[str, str]
    owners: dict[str, str] = dataclass_field(default_factory=lambda: {})


def entries(extension: type[Model]) -> list[Entry]:
    """Every entry `extension` declares or inherits, base first, each name once.

    Read from the records abstract models keep (`__bast_abstract__`): an abstract model's defaults are
    removed from the class once declared, and its declaration already refused two owners declaring one
    name differently."""
    found: dict[str, Entry] = {}
    for klass in reversed(extension.__mro__):
        if issubclass(klass, Model) and is_abstract(klass):
            for entry in vars(klass)["__bast_abstract__"].entries:
                found.setdefault(entry.attr, entry)
    return list(found.values())


def parse_extension(
    target: type[Model], extensions: tuple[type[Model], ...], public_ids: str | None = None
) -> ParsedExtension:
    """The fields, relations, schema and database defaults `extensions` add to `target`, checked.

    Raises `ConfigurationError` for an extension that inherits one of Bast's own abstract models (`ChangeLogged`,
    `SoftDelete`, ...), or holds a method, a property, a `_bast_` name or a `field(...)` that is no column; naming
    `Target.attr (from Owner)` for a
    name the target or an earlier extension already has, for a field that is NOT NULL with no default, for a belongs-to with
    `on_delete="cascade"`, and for a reserved name; and `Owner.Meta.<option>` for any `Meta` option but
    `indexes` and `checks`, and `Owner.Meta.checks` for a check naming one of the target's own columns."""
    info = target.__bast__
    taken: set[str] = {"id", "created_at", "updated_at", *info.declared_fields, *info.declared_relations}
    meta = _Meta(table=info.table_name, plural=info.plural, global_model=True, expose=(), requires=(), excluded_by=())
    fields: dict[str, FieldSpec] = {}
    relations: dict[str, Relation] = {}
    indexes: list[Index] = []
    checks: list[Check] = []
    check_names = {check.name for check in info.table_schema.checks}
    public_id = info.declared_public_id or public_ids  # the app's public id column is Bast's too
    own = ("id", "created_at", "updated_at", *info.declared_fields, *([public_id] if public_id else []))
    builtin_columns = {column.lower(): column for column in own}
    owner_names: dict[str, str] = {}
    for extension in extensions:
        _refuse_mixin(target, extension)
        found = entries(extension)
        options = _extension_options(target, extension)
        own_fields, own_relations, _, _ = _parse(target, found, meta, extension=True)
        owners = {entry.attr: entry.owner for entry in found}
        in_table = [entry for entry in found if entry.attr in own_fields or entry.attr in own_relations]
        _refuse_dropped(target, extension, in_table, taken)

        def where(name: str, spec: FieldSpec | None = None) -> str:
            # A belongs-to's `<name>_id` column comes from whoever declares the belongs-to.
            owner = owners[spec.relation if spec is not None and spec.relation is not None else name]
            return f"{target.__name__}.{name} (from {owner.__name__})"

        for name in [*own_fields, *own_relations]:
            if name in taken:
                raise ConfigurationError(
                    f"{where(name, own_fields.get(name))}: {target.__name__} already has {name}; "
                    "an extension adds new fields only"
                )
        for name, spec in own_fields.items():
            if not (spec.nullable or spec.has_default):
                raise ConfigurationError(
                    f"{where(spec.relation or name)}: an extension field must be nullable or have a default, "
                    f"because Bast creates {target.__name__} rows itself"
                )
        for name, relation in own_relations.items():
            if relation.kind == "belongs_to" and relation.on_delete == "cascade":
                raise ConfigurationError(
                    f"{where(name)}: on_delete='cascade' is refused: deleting one {relation.target_name} would "
                    f"delete {target.__name__} rows, which every organization shares; "
                    "use on_delete='set_null' or on_delete='restrict'"
                )
        taken |= set(own_fields) | set(own_relations)
        for name in own_relations:
            owner_names[name] = owners[name].__name__
        for name, spec in own_fields.items():
            owner_names[name] = owners[spec.relation or name].__name__
        fields |= own_fields
        relations |= own_relations

        columns = {column: (None if spec.relation else spec.python_type) for column, spec in (info.declared_fields | fields).items()}
        schema = parse_table_schema(extension.__name__, options, columns, global_model=True)
        for check in schema.checks:
            _refuse_builtin_columns(target, extension, check, builtin_columns)
            if check.name in check_names:
                raise ConfigurationError(
                    f"{extension.__name__}.Meta.checks: {target.__name__} already has a check named {check.name}"
                )
            check_names.add(check.name)
        indexes.extend(schema.indexes)
        checks.extend(schema.checks)
    server_defaults = {
        name: default for name, spec in fields.items() if (default := server_default(spec)) is not None
    }
    return ParsedExtension(fields, relations, TableSchema(tuple(indexes), tuple(checks)), server_defaults, owner_names)


def _refuse_mixin(target: type[Model], extension: type[Model]) -> None:
    """Refuse an extension that is, or inherits, an abstract model of Bast's: only its fields would reach `target`, and
    what it does would be missing. Told by its module, so a new one needs no change here."""
    for klass in extension.__mro__:
        if klass is Model or not issubclass(klass, Model) or klass.__module__.partition(".")[0] != "bast":
            continue
        name = klass.__name__
        why = MIXIN_REFUSALS.get(name, _ADDS_ONLY + "what {mixin} does would be missing; inherit Model instead")
        raise ConfigurationError(
            f"{extension.__name__}: an extension cannot be {name}: {why.format(target=target.__name__, mixin=name)}"
        )


_NOT_WRITTEN: Final = frozenset(
    {"__bast__", "__bast_abstract__", "__dict__", "__weakref__", "__annotate__", "__annotate_func__"}
)
"""What Bast writes on every abstract model, and the descriptors and functions Python puts on a class by itself."""


def _written(extension: type[Model]) -> Iterator[tuple[str, str, object]]:
    """`(where, name, value)` for everything the app wrote on `extension` and the classes it inherits, where naming the
    class it comes from. The defaults of its fields are not there: they left the class when it was declared. Nor is what
    `typing` writes on a class that inherits a `Protocol`."""
    for klass in extension.__mro__:
        if klass in (Model, object) or klass.__module__ == "typing":  # Generic, Protocol
            continue
        came = "" if klass is extension else f" (from {klass.__name__})"
        for name, value in vars(klass).items():
            if name not in _NOT_WRITTEN and getattr(value, "__module__", None) != "typing":
                yield f"{extension.__name__}.{name}{came}", name, value


def _refuse_dropped(target: type[Model], extension: type[Model], found: list[Entry], taken: set[str]) -> None:
    """Refuse what an extension holds that would never reach `target`:

    - a name of Bast's own (a hook, a private setting);
    - a `field(...)` that is no column;
    - a method, a property or any other descriptor, unless it is the default of one of `found`, the extension's fields and
      relations;
    - a value that reads as an override: under a name `target` has (`taken`, or an attribute of the class), or a new
      default for one of `found`.

    Any other constant, and a nested class, is read where it is written."""
    defaults = [
        _function(entry.value.default if isinstance(entry.value, FieldOptions) else entry.value) for entry in found
    ]
    declared = {entry.attr: entry.owner for entry in found}
    for where, name, value in _written(extension):
        if name.startswith(("_bast_", "__bast_")):
            raise ConfigurationError(
                f"{where}: names that start with _bast_ or __bast_ belong to Bast, and an extension's never reach "
                f"{target.__name__}; remove it"
            )
        if isinstance(value, FieldOptions):
            raise ConfigurationError(
                f"{where}: this field(...) would not become a column of {target.__name__}: give it a type annotation, "
                "such as `nickname: str | None = field(...)`, and a name with no leading underscore"
            )
        if _is_behaviour(name, value) and not any(_function(value) is default for default in defaults):
            raise ConfigurationError(
                f"{where}: an extension adds fields to {target.__name__} and nothing else, so this {_kind(value)} would "
                f"never run for a {target.__name__}; write a function that takes the {target.__name__} instead"
            )
        if name in declared:
            raise ConfigurationError(
                f"{where}: this would not change the default of {name}; set the default where "
                f"{declared[name].__name__} declares the field"
            )
        if name != "Meta" and not name.startswith("__") and (name in taken or hasattr(target, name)):
            raise ConfigurationError(
                f"{where}: {target.__name__} already has {name}, and an extension cannot change it; use another name"
            )


def _is_behaviour(name: str, value: object) -> bool:
    """Whether `value` is a method, a property or another descriptor. A function of Python's own, such as `str.lower`, is
    a constant under any name but a special one."""
    if isinstance(value, MethodDescriptorType | WrapperDescriptorType) and not name.startswith("__"):
        return False
    return any(hasattr(type(value), special) for special in ("__get__", "__set__", "__delete__"))


def _function(value: Any) -> object:
    """The function behind a default or what a class holds: `Base.make` and the static or class method `make` in the
    body of `Base` are one function, and so is a `partial` of it."""
    while isinstance(value, partial | classmethod | staticmethod | MethodType):
        value = cast(Any, value).func if isinstance(value, partial) else cast(Any, value).__func__
    return value


def _kind(value: object) -> str:
    """What to call the descriptor `value` in an error."""
    if isinstance(value, property | cached_property):
        return "property"
    known = isinstance(value, FunctionType | classmethod | staticmethod | partialmethod)
    return "method" if known else "descriptor"


_QUOTED: Final = (
    re.compile(r"'(?:[^']|'')*'"),  # standard SQL: a backslash is a character, '' is a quote
    re.compile(r"(?:\b[Ee])?'(?:[^'\\]|\\.|'')*'"),  # MySQL, MariaDB and Postgres E'...': \' is a quote too
)
"""Quoted strings, read both ways: the database's way is not known here, so a name outside a string in either
reading counts."""
_IDENTIFIER: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _refuse_builtin_columns(target: type[Model], extension: type[Model], check: Check, builtin: dict[str, str]) -> None:
    """Refuse an extension check that names a column the target itself has: Bast writes those columns, and
    a condition on them would refuse rows Bast's own actions insert or update. Best effort: every identifier
    in the SQL outside a quoted string (read with and without backslash escapes) is compared with the target's
    own column names and its public id column, case ignored."""
    texts = [check.sql] if isinstance(check.sql, str) else list(check.sql.values())  # one per dialect
    unquoted = [quoted.sub(" ", text) for text in texts for quoted in _QUOTED]
    for token in (token for text in unquoted for token in _IDENTIFIER.findall(text)):
        column = builtin.get(token.lower())
        if column is not None:
            raise ConfigurationError(
                f"{extension.__name__}.Meta.checks: the check {check.name} names {column}, a column of "
                f"{target.__name__} that Bast writes; an extension check may name only extension fields"
            )


def _extension_options(target: type[Model], extension: type[Model]) -> dict[str, Any]:
    """The `Meta` of `extension` and its abstract bases, merged; any option but indexes and checks is refused."""
    options = _inherited_options(extension, vars(extension)["__bast_abstract__"].meta)
    for option in sorted(options):
        if option not in ALLOWED_META:
            raise ConfigurationError(
                f"{extension.__name__}.Meta.{option}: an extension can set only indexes and checks; "
                f"{target.__name__} owns {option}"
            )
    return options


def server_default(spec: FieldSpec) -> str | None:
    """The database default of an extension column: for a NOT NULL field whose default is a constant
    `bool` ("1"/"0"), `int`, `str` or an enum member whose value is one, that value as text; else None
    (a factory, a Decimal, a float, a date, JSON keep only their Python default).

    A `str` field with no max_length is a TEXT column, and MySQL and MariaDB refuse a literal DEFAULT on TEXT
    (error 1101): it gets none, whatever its default (a str-enum member included). A `Literal` is a bounded
    string (as long as its longest value), so it keeps its default. Adding such a NOT NULL TEXT column to a
    table with rows needs a data step in the migration."""
    if spec.nullable or spec.relation is not None or not spec.has_default or spec.default_is_factory:
        return None
    if spec.python_type is str and spec.max_length is None:  # TEXT: no literal DEFAULT on MySQL / MariaDB
        return None
    value = spec.default.value if isinstance(spec.default, enum.Enum) else spec.default
    if type(value) is bool:  # exact types only: a subclass's str() could be anything
        return "1" if value else "0"
    if type(value) in (int, str):
        return str(value)
    return None


def constant_default(spec: FieldSpec) -> tuple[bool, object]:
    """`(True, value)` when the field's Python default is a constant a migration can write as it is: a
    `bool`, `int`, finite `float`, `str` or None, or an enum member whose value is one (its value); else
    `(False, None)` (a factory, a Decimal, a date, JSON, no default)."""
    if not spec.has_default or spec.default_is_factory:
        return False, None
    value = spec.default.value if isinstance(spec.default, enum.Enum) else spec.default
    if value is None or type(value) in (bool, int, str) or (type(value) is float and math.isfinite(value)):
        return True, value  # exact types only: a subclass's repr, written into the migration, could be anything
    return False, None


def check_extension_targets(model: type[Model], parsed: ParsedExtension) -> None:
    """Refuse an extension belongs-to of `model` (what `parsed` adds to it) whose target belongs to one
    organization: a tenant model, or a global model that declares an `organization_id` or a belongs-to
    `Organization` (Membership, ApiKey, Invitation, an app's own). `model` is shared by every organization,
    so nothing would keep the link inside one. Called once relations resolve."""
    for name, relation in parsed.relations.items():
        if relation.kind != "belongs_to":
            continue
        target = registry.models.get(relation.target_name)
        if target is None:
            continue
        if target.__bast__.tenant:
            how = ""
        elif organization_column(target) is not None:
            how = " (through its organization_id)"
        else:
            continue
        owner = parsed.owners.get(name, "an extension")
        raise ConfigurationError(
            f"{model.__name__}.{name} (from {owner}): {target.__name__} belongs to one organization{how}, and "
            f"{model.__name__} is shared by all of them, so nothing would keep this link inside one organization. "
            f"Link them the other way: a tenant model with {snake_case(model.__name__)}: {model.__name__} and "
            f"{name}: {target.__name__} (see \"Linking to an organization's records\" in docs/models.md)"
        )


def organization_column(target: type[Model]) -> str | None:
    """The column that ties each row of a global model to one organization, from the model's own declaration:
    `organization_id`, or the column of a belongs-to `Organization` (the first one declared, if there are
    several: a model whose rows belong to two organizations is not one this check understands); None when it
    declares neither. Its
    declaration only: an extension cannot add `organization_id`, and a belongs-to Organization an app adds to
    User does not make users belong to one organization. Also read by the same-organization check
    (`bast.models.persistence`)."""
    info = target.__bast__
    if "organization_id" in info.declared_fields:
        return "organization_id"
    for relation in info.declared_relations.values():
        if relation.kind == "belongs_to" and relation.target_name == "Organization":
            return relation.column
    return None
