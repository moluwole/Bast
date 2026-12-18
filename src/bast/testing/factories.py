"""Model factories: build or save test records without spelling out every field.

    class CustomerFactory(Factory[Customer]):
        name = Sequence(lambda n: f"Customer {n}")
        email = lambda f: f"{f['name'].lower()}@example.test"   # sees the fields resolved so far
        nickname = None

    class OrderFactory(Factory[Order]):
        customer = SubFactory(CustomerFactory)
        total = Decimal("10.00")

    CustomerFactory.build(name="Ada")                    # an unsaved Customer
    customer = await CustomerFactory.create(org=org)     # saved, in `org`, as the system actor "factory"
    orders = await OrderFactory.create_batch(3, org=org) # each with its own customer

A default is a plain value (copied for each record), a `Sequence`, a `SubFactory` (a belongs-to) or a
callable taking a read-only mapping of the fields resolved so far, in declaration order: a callable
class attribute (a lambda, or a function defined elsewhere) is always a computed default. Methods
written in the factory body (`def`, `@classmethod`, `@staticmethod`, `@property`) are helpers, not
defaults, and one named like a field is a TypeError. Overrides replace the defaults and are used as
given; they may also set `id`, `created_at` and `updated_at`. A name that is no field or belongs-to
relation of the model is a TypeError, at class definition for the defaults and at the call for the
overrides; for User, Organization, Membership and Invitation, whose fields an app can extend, a default is
checked at the factory's first use instead, once the app's extensions are configured. No data library
is involved: values come from sequences and callables you write.
"""

import copy
import inspect
import sys
import weakref
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, cast, get_args

from bast._context import context, system
from bast.models.base import Model

if TYPE_CHECKING:
    from bast.organizations.models import Organization

__all__ = ["Factory", "Sequence", "SubFactory", "reset_all_sequences"]

_FACTORIES: "weakref.WeakSet[type[Factory[Any]]]" = weakref.WeakSet()


class Sequence:
    """A default computed from `n`: 1 for the first record the factory makes, then 2, 3...
    (counted per factory class; `reset_sequences()` starts over)."""

    def __init__(self, fn: Callable[[int], Any]) -> None:
        self.fn = fn


class SubFactory:
    """A belongs-to default. `create` makes the related record in the same organization and sets
    `<attr>_id`; `build` builds it unsaved and sets the relation attribute. `overrides` go to the
    related factory."""

    def __init__(self, factory: "type[Factory[Any]]", **overrides: Any) -> None:
        self.factory = factory
        self.overrides = overrides


class Factory[M: Model]:
    """Base class: subclass it as `Factory[Customer]` and declare defaults as class attributes."""

    _model: ClassVar[type[Model]]
    _declared: ClassVar[dict[str, Any]]
    _count: ClassVar[int]
    _checked_against: ClassVar[tuple[object, object] | None]
    """The extension state (`ModelInfo.extension_fields`, `extension_relations`) the defaults were last found
    valid against (`_check_defaults`); None: not yet."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        model = _model_of(cls)
        cls._model = model
        cls._count = 0
        cls._checked_against = None
        # A factory is defined at import, before an app configures the registry with its extensions
        # (`bast.models.extensions`): for a model an app can extend, a default naming no declared field may be
        # an extension field, and `_check_defaults` checks those at first use. Any other model is checked here.
        extendable = _extendable(model)
        allowed, relations = _settable(model, extensions=False)
        declared: dict[str, Any] = {}
        for klass in reversed(cls.__mro__):
            if klass is not Factory and issubclass(klass, Factory):
                owner = cast(type, klass)
                for name, value in vars(owner).items():
                    if name.startswith("_"):
                        continue
                    if not _is_helper(owner, value):
                        declared[name] = value
                    elif name in allowed:
                        raise TypeError(
                            f"{owner.__name__}.{name}: a method named like {model.__name__}'s field is not a default: "
                            "use a lambda or a function defined outside the class"
                        )
        cls._declared = declared
        for name, value in declared.items():
            if name not in allowed and not extendable:
                raise TypeError(f"{cls.__name__}.{name}: {model.__name__} has no field or relation {name!r}")
            if name in allowed and isinstance(value, SubFactory) and name not in relations:
                raise TypeError(f"{cls.__name__}.{name}: a SubFactory needs a belongs-to relation, {name!r} is not a relation")
        if all(name in allowed for name in declared):
            cls._checked_against = _extension_state(model)  # nothing for the first use to check
        _FACTORIES.add(cls)

    @classmethod
    def _check_defaults(cls) -> None:
        """Refuse a default the model has no field or relation for, counting the app's extensions: once per
        configured extension state (a later `configure()` with other extensions checks again)."""
        state = _extension_state(cls._model)
        if cls._checked_against is not None and all(a is b for a, b in zip(cls._checked_against, state, strict=True)):
            return
        allowed, relations = _settable(cls._model)
        for name, value in cls._declared.items():
            if name not in allowed:
                raise TypeError(f"{cls.__name__}.{name}: {cls._model.__name__} has no field or relation {name!r}")
            if isinstance(value, SubFactory) and name not in relations:
                raise TypeError(f"{cls.__name__}.{name}: a SubFactory needs a belongs-to relation, {name!r} is not a relation")
        cls._checked_against = state

    @classmethod
    def reset_sequences(cls) -> None:
        """Start this factory's sequences over at 1."""
        cls._count = 0

    @classmethod
    def build(cls, **overrides: Any) -> M:
        """An unsaved record: defaults, sub-factories built unsaved, then `overrides`."""
        cls._check_overrides(overrides)
        n = cls._next()
        resolved: dict[str, Any] = {}
        for name, value in cls._plan(overrides):
            if isinstance(value, _Override):
                resolved[name] = value.value
            elif isinstance(value, SubFactory):
                resolved[name] = value.factory.build(**value.overrides)
            else:
                resolved[name] = _resolve(value, n, resolved)
        return cast(M, cls._model(**resolved))

    @classmethod
    async def create(cls, *, org: "Organization | int | None" = None, **overrides: Any) -> M:
        """A saved record, in organization `org` as the system actor "factory". An organization-scoped
        model needs `org`; sub-factories create their records in the same organization."""
        cls._check_overrides(overrides)
        info = cls._model.__bast__
        org_id = _org_id(org)
        if org_id is None and info.tenant:
            raise ValueError(f"{cls._model.__name__} belongs to an organization: pass org=")
        n = cls._next()
        resolved: dict[str, Any] = {}  # what callables see: a created parent appears under both names
        values: dict[str, Any] = {}  # what the record is made from: the parent's id, not the parent
        for name, value in cls._plan(overrides):
            relation = info.relations.get(name)
            if isinstance(value, _Override):
                given = value.value
                if relation is not None and isinstance(given, Model) and getattr(given, "id", None) is not None:
                    assert relation.column is not None
                    resolved[name], values[relation.column] = given, given.id
                else:
                    resolved[name] = values[name] = given
            elif isinstance(value, SubFactory):
                assert relation is not None and relation.column is not None
                if relation.column in overrides or relation.column in cls._declared:
                    continue  # the id is given: no parent to create
                parent = await value.factory.create(org=org_id, **value.overrides)
                resolved[name], resolved[relation.column], values[relation.column] = parent, parent.id, parent.id
            else:
                resolved[name] = values[name] = _resolve(value, n, resolved)
        record = cast(M, cls._model(**values))
        async with context(actor=system("factory"), org=org_id, label="testing.factory"):
            await record.save()
        return record

    @classmethod
    async def create_batch(cls, n: int, *, org: "Organization | int | None" = None, **overrides: Any) -> list[M]:
        """`n` records, created one after another (see `create`)."""
        return [await cls.create(org=org, **overrides) for _ in range(n)]

    @classmethod
    def _next(cls) -> int:
        cls._count += 1
        return cls._count

    @classmethod
    def _check_overrides(cls, overrides: Mapping[str, Any]) -> None:
        cls._check_defaults()
        allowed, _ = _settable(cls._model)
        unknown = sorted(set(overrides) - allowed - BASE_COLUMNS)
        if unknown:
            raise TypeError(f"{cls._model.__name__} has no field or belongs-to relation {', '.join(unknown)}")

    @classmethod
    def _plan(cls, overrides: Mapping[str, Any]) -> list[tuple[str, Any]]:
        """Every attribute to set, defaults in declaration order (an override replaces its default
        in place), then the overrides the factory does not declare."""
        plan: list[tuple[str, Any]] = []
        for name, default in cls._declared.items():
            plan.append((name, _Override(overrides[name]) if name in overrides else default))
        plan.extend((name, _Override(value)) for name, value in overrides.items() if name not in cls._declared)
        return plan


class _Override:
    def __init__(self, value: Any) -> None:
        self.value = value


BASE_COLUMNS: frozenset[str] = frozenset({"id", "created_at", "updated_at"})
"""Columns every model has: an override may set them, a factory default may not."""


def _settable(model: type[Model], *, extensions: bool = True) -> tuple[set[str], set[str]]:
    """What a factory default may name (the model's declared fields, `<relation>_id` columns included,
    and its belongs-to relations, with, unless `extensions` is False, those the app's extensions add to a
    built-in model once the registry is configured: `bast.models.extensions`), and the belongs-to relations
    alone. Overrides may also name `BASE_COLUMNS`."""
    info = model.__bast__
    fields: set[str] = set(info.declared_fields) | (set(info.extension_fields) if extensions else set[str]())
    declared = info.declared_relations | (info.extension_relations if extensions else {})
    relations = {name for name, relation in declared.items() if relation.kind == "belongs_to"}
    return fields | relations, relations


def _extendable(model: type[Model]) -> bool:
    """Whether an app can add fields to `model` (`Bast(model_extensions=...)`): Bast's own User, Organization,
    Membership or Invitation. Answered from the modules already imported, never importing one: an app with `auth`
    off may declare a `User` of its own, and Bast's would clash with it."""
    extendable = (
        ("bast.auth.models", ("User",)),
        ("bast.organizations.models", ("Organization", "Membership", "Invitation")),
    )
    for module, names in extendable:
        loaded = sys.modules.get(module)
        if loaded is not None and any(getattr(loaded, name, None) is model for name in names):
            return True
    return False


def _extension_state(model: type[Model]) -> tuple[object, object]:
    """The objects `registry.configure()` sets for the model's extensions: replaced at every configure that
    changes them, so the same objects mean the same extensions."""
    info = model.__bast__
    return info.extension_fields, info.extension_relations


def _is_helper(klass: type, value: Any) -> bool:
    """A method on the factory, not a default: a classmethod, staticmethod, property, or a function
    written with `def` in the class body. A lambda, or a function defined elsewhere, is a default."""
    if isinstance(value, (classmethod, staticmethod, property)):
        return True
    return (
        inspect.isfunction(value)
        and value.__name__ != "<lambda>"
        and value.__qualname__ == f"{klass.__qualname__}.{value.__name__}"
    )


def _resolve(default: Any, n: int, resolved: Mapping[str, Any]) -> Any:
    if isinstance(default, Sequence):
        return default.fn(n)
    if callable(default):
        return default(MappingProxyType(dict(resolved)))
    return copy.deepcopy(default)


def _org_id(org: "Organization | int | None") -> int | None:
    if org is None or isinstance(org, int):
        return org
    if getattr(org, "id", None) is None:
        raise ValueError("The organization is not saved: it has no id")
    return org.id


def _model_of(cls: type) -> type[Model]:
    for klass in cls.__mro__:
        for base in vars(klass).get("__orig_bases__", ()):
            origin = getattr(base, "__origin__", None)
            if isinstance(origin, type) and origin is Factory:
                (model,) = get_args(base)
                if isinstance(model, type) and issubclass(model, Model) and model is not Model:
                    return model
                raise TypeError(f"{cls.__name__}: Factory[...] needs a model class, got {model!r}")
    raise TypeError(f"{cls.__name__} must be declared as Factory[<Model>]")


def reset_all_sequences() -> None:
    """Start every factory's sequences over at 1."""
    for factory in list(_FACTORIES):
        factory.reset_sequences()
