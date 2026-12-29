"""What an extension's methods, properties and constants do on the built-in model it is attached to (17tnw2bwxmu).

While an app is configured, an extension is a base class of the built-in model, after the model's own bases: its members
work, and what Bast defines is found first. Two checks keep it so: by name, before anything is attached
(`_refuse_member`), and by result, after (`registry._attach`). These tests are pure: `registry.configure` only, no
database. The doors are in tests/test_model_extension_members_doors.py.
"""

import abc
import asyncio
import dataclasses
import enum
import functools
import types
import typing
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, cast

import pytest
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import reconstructor, validates

from bast import Model, field
from bast.auth.models import User
from bast.errors import ConfigurationError
from bast.models import extensions as model_extensions
from bast.models import registry
from bast.models.soft_delete import SoftDelete
from bast.organizations.models import Invitation, Membership, Organization
from tests.conftest import ALL_FEATURES

if TYPE_CHECKING:
    from bast.models.extensions import Extensions

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
TARGETS: list[type[Model]] = [User, Organization, Membership, Invitation]
OWN_BASES = {target: target.__bases__ for target in TARGETS}


def _abstract(name: str, namespace: dict[str, Any], *bases: type) -> type[Model]:
    return types.new_class(name, bases or (Model,), {"abstract": True}, lambda body: body.update(namespace))


def _attach(target: type[Model], *extensions: type[Model]) -> None:
    registry.configure(features=ALL, extensions={target: extensions})


def _refusal(target: type[Model], *extensions: type[Model], public_ids: str | None = None) -> str:
    with pytest.raises(ConfigurationError) as raised:
        registry.configure(features=ALL, extensions={target: extensions}, public_ids=public_ids)
    return str(raised.value)


# --- what works ----------------------------------------------------------------------------------


class Upper:
    """A descriptor of an app's own."""

    def __get__(self, record: Any, owner: type | None = None) -> str:
        return "descriptor"


class NoFields(Model, abstract=True):
    def label(self) -> str:
        return "shared"


class PlainMixin:
    def plain(self) -> str:
        return f"plain {cast(Any, self).given}"


class Base(Model, abstract=True):
    given: str | None = None

    def label(self) -> str:
        return f"base {self.given}"


class Members(PlainMixin, Base, abstract=True):
    MAX: ClassVar[int] = 5

    class Kind(enum.StrEnum):
        FREE = "free"

    @property
    def shout(self) -> str:
        return self._helper().upper()

    @functools.cached_property
    def once(self) -> object:
        return object()

    def _helper(self) -> str:
        return self.given or ""

    def __mangled(self) -> str:
        return "mangled"

    def private(self) -> str:
        return self.__mangled()

    def label(self) -> str:
        return f"own > {super().label()}"

    async def later(self) -> str:
        return self._helper()

    @classmethod
    def named(cls) -> str:
        return cls.__name__

    @staticmethod
    def lower(value: str) -> str:
        return value.lower()

    def join(self, left: str, right: str) -> str:
        return left + right

    joined = functools.partialmethod(join, "a")
    upper = Upper()

    def __str__(self) -> str:
        return f"<{self.given}>"

    def __repr__(self) -> str:
        return f"R<{self.given}>"


def _returns(value: Any) -> Callable[[Any], Any]:
    return lambda _: value


def _record(target: type[Model]) -> Any:
    return cast(Any, target)(given="ada")


WORKS: dict[str, tuple[Callable[[Any], Any], Any]] = {
    "property": (lambda record: record.shout, "ADA"),
    "cached property": (lambda record: record.once is record.once, True),
    "private helper": (lambda record: record._helper(), "ada"),
    "mangled helper": (lambda record: record.private(), "mangled"),
    "super": (lambda record: record.label(), "own > base ada"),
    "async method": (lambda record: asyncio.run(record.later()), "ada"),
    "class method": (lambda record: cast(Any, type(record)).named() == type(record).__name__, True),
    "static method": (lambda record: cast(Any, type(record)).lower("A"), "a"),
    "partial method": (lambda record: record.joined("b"), "ab"),
    "descriptor": (lambda record: record.upper, "descriptor"),
    "constant": (lambda record: (record.MAX, cast(Any, type(record)).MAX), (5, 5)),
    "nested class": (lambda record: record.Kind.FREE, "free"),
    "plain mixin": (lambda record: record.plain(), "plain ada"),
    "str": (str, "<ada>"),
    "repr": (repr, "R<ada>"),
    "isinstance": (lambda record: [isinstance(record, base) for base in (Members, Base)], [True, True]),
}


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("case", WORKS)
def test_a_member_works_on_the_built_in_model(target: type[Model], case: str) -> None:
    _attach(target, Members)
    read, expected = WORKS[case]
    assert read(_record(target)) == expected


@pytest.mark.parametrize("target", TARGETS)
def test_an_inherited_member_works(target: type[Model]) -> None:
    _attach(target, _abstract("Child", {}, Members))
    record = _record(target)
    assert (record.shout, record.label(), str(record)) == ("ADA", "own > base ada", "<ada>")


def test_a_fields_only_extension_is_a_base_too() -> None:
    _attach(User, Base)
    assert isinstance(_record(User), Base)


def test_what_bast_defines_is_found_first() -> None:
    _attach(User, Members)
    assert [base.__name__ for base in User.__mro__] == [
        "User", "SoftDelete", "Members", "PlainMixin", "Base", "Model", "object"
    ]


def test_two_extensions_that_share_a_base() -> None:
    first, second = _abstract("First", {"one": _returns(1)}, NoFields), _abstract("Second", {"two": _returns(2)}, NoFields)
    _attach(User, first, second)
    record = cast(Any, User(email="ada@example.com"))
    assert (record.one(), record.two(), record.label()) == (1, 2, "shared")


def test_one_extension_on_two_models() -> None:
    registry.configure(features=ALL, extensions={User: (Members,), Invitation: (Members,)})
    assert (_record(User).shout, _record(Invitation).shout) == ("ADA", "ADA")


def test_a_property_is_no_field() -> None:
    _attach(User, Members)
    for model in (User.output_model(), User.input_model()):
        assert "given" in model.model_fields
        assert not {"shout", "once", "upper", "MAX"} & set(model.model_fields)
    assert not {"shout", "once"} & set(User.__table__.c.keys())  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(TypeError, match="no field.*shout"):
        cast(Any, User)(email="ada@example.com", shout="x")


@pytest.mark.parametrize("target", TARGETS)
def test_the_next_app_gets_the_plain_model_back(target: type[Model]) -> None:
    _attach(target, Members)
    registry.configure(features=ALL)
    assert target.__bases__ == OWN_BASES[target]
    assert not any(hasattr(target, name) for name in ("shout", "MAX", "label", "given"))
    _attach(target, Members)
    assert _record(target).shout == "ADA"


def test_a_registry_snapshot_takes_the_extension_out() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        _attach(User, Members)
    assert User.__bases__ == OWN_BASES[User]


# --- check 1: by name ----------------------------------------------------------------------------


def _member(self: Any) -> str:
    return "stolen"


KINDS: dict[str, Any] = {
    "method": _member,
    "property": property(_member),
    "cached property": functools.cached_property(_member),
    "class method": classmethod(_member),
    "static method": staticmethod(_member),
    "constant": 1,
}
HOW: dict[str, Callable[[str, Any], tuple[type[Model], str]]] = {
    "own": lambda name, value: (_abstract("Holder", {name: value}), f"Holder.{name}"),
    "base": lambda name, value: (
        _abstract("Child", {}, _abstract("Holder", {name: value})), f"Child.{name} (from Holder)"
    ),
    "plain": lambda name, value: (
        _abstract("Child", {}, type("Holder", (), {name: value}), Model), f"Child.{name} (from Holder)"
    ),
}


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("kind", KINDS)
def test_a_name_the_model_has_is_refused(kind: str, how: str) -> None:
    extension, said = HOW[how]("save", KINDS[kind])
    assert _refusal(User, extension) == (
        f"{said}: User already has save, and an extension cannot change it; use another name"
    )


@pytest.mark.parametrize("target", TARGETS)
def test_every_name_of_the_model_is_refused(target: type[Model]) -> None:
    """Read from the classes, so a method Bast adds later is covered."""
    info = target.__bast__
    names = {name for klass in target.__mro__ if klass is not object for name in vars(klass) if not name.startswith("_")}
    names |= {"id", "created_at", "updated_at", "is_deleted", "organization_id", *info.declared_fields, *info.declared_relations}
    assert {"save", "query", "find", "delete", "id"} <= names
    for name in sorted(names - {"Meta"}):
        for value in (_member, property(_member), 1):
            message = _refusal(target, _abstract("Holder", {name: value}))
            assert message.startswith(f"Holder.{name}: "), message
            assert message.endswith("use another name"), message


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("name", ["organization_id", "is_deleted", "_sa_instance_state", "_sa_class_manager", "_sa_anything"])
@pytest.mark.parametrize("value", [_member, 1], ids=["method", "constant"])
def test_a_name_bast_or_the_database_layer_reads_is_refused(target: type[Model], name: str, value: Any) -> None:
    """The model may not have it, and would then be taken for one that has."""
    assert _refusal(target, _abstract("Holder", {name: value})).endswith("use another name")


def test_the_apps_public_id_is_refused() -> None:
    extension = _abstract("Holder", {"uid": property(_member)})
    assert "User already has uid" in _refusal(User, extension, public_ids="uid")
    _attach(User, extension)  # with no such public id the name is free


def test_a_field_whose_feature_is_off_is_refused() -> None:
    name = next(name for name, spec in User.__bast__.declared_fields.items() if spec.relation is None)
    assert f"User already has {name}" in _refusal(User, _abstract("Holder", {name: _member}))


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("value", [_member, property(_member), 1], ids=["method", "property", "constant"])
def test_one_member_in_two_extensions_is_refused(value: Any, order: int) -> None:
    pair = [_abstract("First", {"label": value}), _abstract("Second", {"label": _returns(2)})][::order]
    names = [each.__name__ for each in pair]
    assert _refusal(User, *pair) == (
        f"{names[1]}.label: {names[0]} already gives User label, and the order of the extensions would decide which one "
        "it has; use another name"
    )


@pytest.mark.parametrize("name", ["__str__", "__repr__"])
def test_the_text_of_a_record_in_two_extensions_is_refused(name: str) -> None:
    pair = [_abstract("First", {name: _member}), _abstract("Second", {name: _returns("x")})]
    assert _refusal(User, *pair) == (
        f"Second.{name}: First already gives User {name}, and the order of the extensions would decide which one it has; "
        "keep it in one of them"
    )


@pytest.mark.parametrize("value", [_member, property(_member), classmethod(_member), functools.partialmethod(_member)])
def test_a_method_named_like_a_field_of_its_own_extension_says_rename(value: Any) -> None:
    extension = _abstract("Child", {}, type("Holder", (), {"given": value}), Base)
    assert _refusal(User, extension) == (
        "Child.given (from Holder): given is a field that Base declares; give the method or property another name"
    )


@pytest.mark.parametrize("order", [1, -1])
def test_a_member_named_like_a_field_of_another_extension_is_refused(order: int) -> None:
    pair = [_abstract("Holder", {"given": _member}), Base][::order]
    assert _refusal(User, *pair).startswith("Holder.given: ")


SPECIAL = sorted(
    {
        name
        for kind in (object, type, int, float, str, bytes, dict, list, set, property, types.FunctionType)
        for name in dir(kind)
        if name.startswith("__") and name.endswith("__")
    }
    | {
        "__bool__", "__del__", "__getattr__", "__set_name__", "__await__", "__aenter__", "__aexit__", "__enter__", "__exit__",
        "__copy__", "__deepcopy__", "__html__", "__get_pydantic_core_schema__", "__clause_element__", "__table_args__",
        "__match_args__", "__post_init__", "__instancecheck__", "__anything__",
    }
)
NOTES = {
    "__annotations__", "__doc__", "__module__", "__qualname__", "__dict__", "__slots__", "__weakref__", "__type_params__",
    "__str__", "__repr__", "__name__", "__bases__", "__mro__", "__annotate__", "__static_attributes__", "__firstlineno__",
}
"""Not methods an app writes (Python reads or sets them), and the two that are allowed."""


@pytest.mark.parametrize("name", [name for name in SPECIAL if name not in NOTES and name not in ("__init_subclass__", "__classcell__")])
def test_every_other_special_method_is_refused(name: str) -> None:
    for value in (_member, None) if name in ("__hash__", "__bool__") else (_member,):
        holder = type("Holder", (), {name: value})
        try:
            extension = _abstract("Child", {}, holder, Model)
        except Exception:  # noqa: BLE001  # Python or Bast refused it where it is declared
            continue
        message = _refusal(User, extension)
        assert message.startswith(f"Child.{name} (from Holder): "), message
        assert "write a method with a name of its own" in message


def test_an_own_special_method_says_which_two_are_allowed() -> None:
    assert _refusal(User, _abstract("Holder", {"__len__": _member})) == (
        "Holder.__len__: of the special methods, an extension may define only __str__ and __repr__, because the others "
        "change how Python treats every User; write a method with a name of its own, or leave out the base or the decorator "
        "that brings it"
    )


@pytest.mark.parametrize("base", [dataclasses.make_dataclass("Data", []), type("Problem", (Exception,), {}), type("Table", (dict,), {})])
def test_a_base_that_brings_a_special_method_says_to_leave_it_out(base: type) -> None:
    assert _refusal(User, _abstract("Child", {}, Model, base)).endswith("leave out the base or the decorator that brings it")


@pytest.mark.parametrize("how", ["own", "from a plain base"])
@pytest.mark.parametrize("name", ["__dict__", "__weakref__"])
def test_what_python_writes_itself_is_refused_when_the_app_writes_it(name: str, how: str) -> None:
    """Python's own `__dict__` is on every plain base; a property of that name would take the record's fields away."""
    holder = types.new_class("Holder", (), {}, lambda body: body.update({name: property(_member)}))
    extension = _abstract("Child", {name: property(_member)}) if how == "own" else _abstract("Child", {}, holder, Model)
    assert _refusal(User, extension).startswith(f"Child.{name}")
    assert User(email="ada@example.com").__dict__["email"] == "ada@example.com"


def test_the_marks_of_typing_on_a_class_are_fine() -> None:
    @typing.final
    class Marked(Model, abstract=True):
        def hi(self) -> int:
            return 1

    _attach(User, typing.no_type_check(Marked))
    assert cast(Any, User(email="ada@example.com")).hi() == 1


def _reads_everything() -> object:
    class Lazy:
        """A stand-in that answers every name, as lazy imports and mocks do."""

        def __call__(self) -> None: ...

        def __getattr__(self, name: str) -> object:
            return self

    return Lazy()


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("name", ["check", "__str__"])
@pytest.mark.parametrize(
    "value", [validates("id")(_returns(1)), reconstructor(_returns(1)), _reads_everything()],
    ids=["validates", "reconstructor", "answers every name"],
)
def test_a_method_the_database_layer_would_run_is_refused(target: type[Model], name: str, value: object) -> None:
    """SQLAlchemy looks for these on every base of a model. A validator decides what a field of Bast's own holds: one on
    `is_active` that answers True would let a disabled user sign in."""
    holder = type("Holder", (), {name: value})
    assert _refusal(target, _abstract("Child", {}, holder, Model)) == (
        f"Child.{name} (from Holder): SQLAlchemy would run it by itself whenever a {target.__name__} is loaded or changed "
        "(@reconstructor, @validates, or an object that answers every name); write a plain method and call it, or use "
        "Meta.checks for a rule on your own fields"
    )
    assert not sa_inspect(target).validators


def test_an_equality_method_is_refused_by_its_own_name() -> None:
    """Python sets `__hash__` to None beside it: the error names what the app wrote."""
    assert _refusal(User, _abstract("Holder", {"__eq__": _member})).startswith("Holder.__eq__: ")


class Abc(abc.ABC, Model, abstract=True):
    note: str | None = None


class Generic1[T](Model, abstract=True):
    note: str | None = None


class Shape(Protocol):
    def area(self) -> int: ...


class Shaped(Shape, Model, abstract=True):
    note: str | None = None


class Slotted:
    __slots__ = ("z",)


@pytest.mark.parametrize(
    ("extension", "message"),
    [
        (Abc, "Abc: an extension cannot inherit abc.ABC or have a metaclass (ABCMeta), because User keeps its own; leave it out: "
              "the methods work without it"),
        (Generic1, "Generic1: an extension cannot be generic, because User is not; write the type itself in place of the "
                   "type parameter"),
        (Shaped, "Shaped: an extension cannot inherit a Protocol (Shape), because User would get its __init__; leave it out: "
                 "a User fits a Protocol when it has its members"),
        (_abstract("Child", {}, Slotted, Model), "Child.__slots__ (from Slotted): Python cannot add slots to User; leave "
                                                 "__slots__ out"),
    ],
    ids=["abc", "generic", "protocol", "slots"],
)
def test_a_base_that_cannot_join_says_what_to_write(extension: type[Model], message: str) -> None:
    assert _refusal(User, extension) == message
    assert _refusal(User, _abstract("Below", {}, extension)).endswith(message.split("; ", 1)[1])


def test_empty_slots_are_fine() -> None:
    _attach(User, _abstract("Child", {"hi": _member}, type("Bare", (), {"__slots__": ()}), Model))


def test_a_base_listed_before_its_child_says_what_to_write() -> None:
    child = _abstract("Child", {}, NoFields)
    message = _refusal(User, NoFields, child)
    assert message.startswith("NoFields, Child: Python cannot make this a base of User")
    assert message.endswith("list only the last one of a chain: it brings its bases")
    _attach(User, child)


# --- check 2: by result --------------------------------------------------------------------------


@pytest.fixture
def no_name_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check 1 lets everything through, so only the result check is left."""

    def nothing(*_: object) -> None: ...

    monkeypatch.setattr(model_extensions, "_refuse_member", nothing)


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("name", ["save", "query", "find_or_fail", "__init__", "__hash__"])
def test_a_replaced_name_is_caught_by_the_result(no_name_check: None, target: type[Model], name: str) -> None:
    """Also where the model's own is found first: `Membership.save` ends in `super().save()`."""
    extension = _abstract("Child", {}, type("Holder", (), {name: _member}), Model)
    message = _refusal(target, extension)
    assert message.startswith(f"Holder.{name}: ")
    assert f"it would change {name} of {target.__name__}" in message
    assert target.__bases__ == OWN_BASES[target]


def test_a_new_special_name_is_caught_by_the_result(no_name_check: None) -> None:
    assert _refusal(User, _abstract("Holder", {"__len__": _member})).startswith("Holder.__len__: ")


def test_a_method_bast_adds_later_is_caught_by_the_result(no_name_check: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Model, "brand_new", _member, raising=False)
    assert "it would change brand_new of User" in _refusal(User, _abstract("Holder", {"brand_new": _returns(1)}))


def test_a_class_below_the_model_is_compared_too(no_name_check: None) -> None:
    """Python moves the new bases into every class below the model as well."""
    below = _below()
    try:
        message = _refusal(User, _abstract("Holder", {"only_below": _member}))
        assert "it would change only_below of Below" in message
    finally:
        del below


def _below() -> type:
    """A class under User, whose `only_below` comes from a plain base found after User's own."""

    class Late:
        def only_below(self) -> str:
            return "late"

    def allowed(cls: type, **_: object) -> None: ...

    made = User.__init_subclass__  # Bast refuses a subclass of a built-in model where it is declared
    try:
        type.__setattr__(User, "__init_subclass__", classmethod(allowed))
        return type("Below", (User, Late), {})
    finally:
        type.__delattr__(User, "__init_subclass__")
        assert User.__init_subclass__ == made


# --- all or nothing ------------------------------------------------------------------------------


def _state() -> dict[str, Any]:
    """What the app sees of the built-in models."""
    return {
        target.__name__: (
            target.__bases__,
            sorted(name for klass in target.__mro__ if klass is not object for name in vars(klass) if not name.startswith("_sa_")),
            list(target.__bast__.fields),
            list(target.__bast__.relations),
            dict(target.__bast__.extension_fields),
            dict(target.__bast__.extension_relations),
            target.__bast__.mapped,
            sorted(registry.metadata.tables[target.__bast__.table_name].c.keys()) if target.__bast__.mapped else None,
            sorted(target.__bast__.schemas),
            _listeners(target) if target.__bast__.mapped else None,
        )
        for target in TARGETS
    }


def _listeners(target: type[Model]) -> dict[str, int]:
    """How often `watch_links` listens to each attribute of `target` (17tnw2bvq8w): once for the id and the record of a
    belongs-to, else a loaded record would not follow its id."""

    def ours(listener: Any) -> bool:  # SQLAlchemy wraps it
        inside = [cell.cell_contents for cell in listener.__closure__ or ()]
        return any(getattr(each, "__module__", None) == "bast.models.related_load" for each in (listener, *inside))

    counts = {
        name: sum(ours(listener) for listener in getattr(target, name).dispatch.set)
        for name in (*target.__bast__.fields, *target.__bast__.relations)
    }
    return {name: count for name, count in counts.items() if count}


def _links(target: type[Model]) -> dict[str, int]:
    """What `_listeners` has to give: one for each side of each belongs-to."""
    links = [relation for relation in target.__bast__.relations.values() if relation.kind == "belongs_to"]
    return {name: 1 for relation in links for name in (relation.name, cast(str, relation.column))}


def _bad_relation() -> type[Model]:
    return _abstract("BadRelation", {"__annotations__": {"nope": "NoSuchModel | None"}, "hi": _member})


def _to_membership() -> type[Model]:
    return _abstract(
        "ToMembership",
        {"__annotations__": {"seat": "Membership | None"}, "seat": field(on_delete="set_null"), "hi": _member, "Membership": Membership},
    )


REFUSED: dict[str, Callable[[], "Extensions"]] = {
    "second extension, by name": lambda: {User: (Members, _abstract("Bad", {"save": _member}))},
    "second model, by name": lambda: {User: (Members,), Invitation: (_abstract("Bad", {"save": _member}),)},
    "by Python": lambda: {Organization: (Members,), User: (NoFields, _abstract("Child", {}, NoFields))},
    "by relation": lambda: {User: (Members,), Organization: (_bad_relation(),)},
    "by the relation's target": lambda: {Organization: (Members,), User: (_to_membership(),)},
}


@pytest.mark.parametrize("earlier", [None, {User: (Base,)}], ids=["plain app", "extended app"])
@pytest.mark.parametrize("case", REFUSED)
def test_a_refusal_puts_everything_back(case: str, earlier: "Extensions | None") -> None:
    registry.configure(features=ALL, extensions=earlier)
    before = _state()
    configured = registry.configured_extensions()
    with pytest.raises(ConfigurationError):
        registry.configure(features=ALL, extensions=REFUSED[case]())
    assert _state() == before
    assert registry.configured_extensions() == configured
    assert not hasattr(User, "shout")


def test_each_link_is_listened_to_once_whatever_was_configured_before() -> None:
    class Sponsored(Model, abstract=True):
        sponsor: User | None = field(on_delete="set_null")

        def label(self) -> str:
            return "sponsored"

    def check(sponsored: bool) -> None:
        for target in TARGETS:
            assert _listeners(target) == _links(target), target
        assert ("sponsor_id" in _links(Organization)) is sponsored

    assert _links(Membership)  # `user`, a link of Bast's own
    for _ in range(2):
        _attach(Organization, Sponsored)
        check(sponsored=True)
        _attach(Organization, Sponsored)  # the same again: nothing is mapped again
        check(sponsored=True)
        _refusal(User, _abstract("Bad", {"save": _member}))
        check(sponsored=True)
        registry.configure(features=ALL)
        check(sponsored=False)


def test_a_refusal_by_result_puts_everything_back(no_name_check: None) -> None:
    before = _state()
    with pytest.raises(ConfigurationError):
        registry.configure(features=ALL, extensions={Invitation: (Members,), User: (_abstract("Bad", {"save": _member}),)})
    assert _state() == before


def test_a_failure_while_the_tables_are_built_puts_everything_back(monkeypatch: pytest.MonkeyPatch) -> None:
    before = _state()
    real = registry._map  # pyright: ignore[reportPrivateUsage]
    calls: list[type[Model]] = []

    def broken(model: type[Model]) -> None:
        if not calls:
            calls.append(model)
            raise RuntimeError("the mapper broke")
        real(model)

    monkeypatch.setattr(registry, "_map", broken)
    with pytest.raises(RuntimeError, match="the mapper broke"):
        _attach(User, Members)
    assert _state() == before


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_an_error_of_any_kind_while_attaching_leaves_no_extension(
    monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
) -> None:
    def broken(*_: object) -> None:
        raise error("while attaching")

    with monkeypatch.context() as patched:
        patched.setattr(model_extensions, "_refuse_changes", broken)
        with pytest.raises(error, match="while attaching"):
            _attach(User, Members)
    registry.configure(features=ALL)
    assert User.__bases__ == OWN_BASES[User]
    assert not hasattr(User, "shout")


def test_the_first_configure_refused_leaves_plain_models() -> None:
    registry._start_over()  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ConfigurationError):
        registry.configure(features=ALL, extensions=REFUSED["by relation"]())
    for target in TARGETS:
        assert target.__bases__ == OWN_BASES[target]
        assert not target.__bast__.mapped
        assert not target.__bast__.extension_fields and not target.__bast__.extension_relations
    assert not registry.metadata.tables


def test_when_the_earlier_app_cannot_come_back_the_first_error_leads() -> None:
    _attach(User, Members)
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class XmOrphan(Model):  # declared since: refused with any configuration
            missing: "NoSuchModel | None"  # noqa: F821  # pyright: ignore[reportUndefinedVariable]

        with pytest.raises(ConfigurationError) as raised:
            _attach(User, _abstract("Bad", {"save": _member}))
        message = str(raised.value)
        assert message.startswith("Bad.save: User already has save")
        assert "The app configured before could not be put back either" in message
        assert message.index("Bad.save") < message.index("NoSuchModel")
        for target in TARGETS:  # not even the earlier app's extension is left half attached
            assert target.__bases__ == OWN_BASES[target]
            assert not target.__bast__.mapped
            assert not target.__bast__.extension_fields
        assert not registry.metadata.tables
        assert XmOrphan.__name__ == "XmOrphan"


def test_a_second_error_is_noted_on_a_first_of_another_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    _attach(User, Members)
    messages = iter(["first", "second"])

    def broken(_: object) -> None:
        raise RuntimeError(next(messages))

    with monkeypatch.context() as patched:
        patched.setattr(registry, "_map", broken)
        with pytest.raises(RuntimeError) as raised:
            registry.configure(features=ALL)
    assert str(raised.value) == "first"
    assert raised.value.__notes__ == ["The app configured before could not be put back either (RuntimeError: second)"]


def test_a_cached_schema_does_not_outlive_the_extension() -> None:
    _attach(User, Base)
    assert "given" in User.output_model().model_fields
    registry.configure(features=ALL)
    assert "given" not in User.output_model().model_fields


def test_a_model_declared_since_that_is_refused_leaves_the_app_as_it_was() -> None:
    """The same configuration again only adds what is new, as before."""
    _attach(User, Members)
    before = _state()
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        _abstract("Unused", {})

        class XmOrphan2(Model):
            missing: "NoSuchModel | None"  # noqa: F821  # pyright: ignore[reportUndefinedVariable]

        with pytest.raises(ConfigurationError):
            _attach(User, Members)
        assert XmOrphan2.__name__ == "XmOrphan2"
    assert _state() == before
    assert _record(User).shout == "ADA"


# --- Bast's own code that reads a model's bases --------------------------------------------------


@pytest.mark.parametrize("target", TARGETS)
def test_what_bast_reads_from_the_bases_is_the_same(target: type[Model]) -> None:
    from bast.models.soft_delete import is_soft_delete

    def read() -> tuple[Any, ...]:
        table = registry.metadata.tables[target.__bast__.table_name]
        defaults = {
            column.name: str(cast(Any, column.server_default).arg) for column in table.c if column.server_default and column.name != "given"
        }
        return (
            is_soft_delete(target), issubclass(target, SoftDelete), model_extensions.is_abstract(target), defaults,
            target.__bast__.stamps, sorted(str(index.name) for index in table.indexes),
        )

    plain = read()
    _attach(target, Members)
    assert read() == plain
