"""A model declared the ordinary way has its fields on every Python (17tnw2bwxrd).

Python 3.14 builds a class's annotations only when they are asked for, so they are no longer in the class's `__dict__`: a
model silently had no fields. Most model tests hand `__annotations__` to `type()`, which 3.14 still stores, so they did not
see it. The models here are written as an app writes them, in each spelling an app can use:

- `quoted`: a class defined later is named in quotes;
- `future`: `from __future__ import annotations`, with no quotes;
- `bare`: no quotes and no import, which Python allows from 3.14.
"""

import itertools
import subprocess
import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest

from bast.auth.models import User
from bast.errors import ConfigurationError
from bast.models import registry

_modules = itertools.count()

LAZY = sys.version_info >= (3, 14)
"""Whether Python reads annotations only when they are asked for."""

SPELLINGS = [
    "quoted",
    "future",
    pytest.param("bare", marks=pytest.mark.skipif(not LAZY, reason="a NameError before Python 3.14")),
]

HEADER = """
from datetime import date
from typing import Annotated, ClassVar, Optional

from bast import HasMany, Model, field
"""


@pytest.fixture(autouse=True)
def _models() -> Iterator[None]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        yield


def declare(monkeypatch: pytest.MonkeyPatch, spelling: str, source: str) -> Any:
    """`source`, whose names of later classes are written «Name», run as a module of its own in `spelling`."""
    quote = '"' if spelling == "quoted" else ""
    text = (HEADER + source).replace("«", quote).replace("»", quote)
    if spelling == "future":
        text = "from __future__ import annotations\n" + text
    name = f"tests._annotations_{next(_modules)}"
    module = types.ModuleType(name)
    monkeypatch.setitem(sys.modules, name, module)
    exec(compile(text, name, "exec", dont_inherit=True), module.__dict__)  # noqa: S102
    return module


def fields(model: Any) -> dict[str, tuple[type, bool]]:
    return {name: (spec.python_type, spec.nullable) for name, spec in model.__bast__.declared_fields.items()}


def relations(model: Any) -> dict[str, tuple[str, str, bool]]:
    return {
        name: (relation.kind, relation.target_name, relation.nullable)
        for name, relation in model.__bast__.declared_relations.items()
    }


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_model_has_the_fields_it_declares(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    module = declare(
        monkeypatch,
        spelling,
        """
class AepTag(Model):
    title: str = field(max_length=20)
    due: date | None = None
    score: Optional[int] = 3
    limit: ClassVar[int] = 5
    _private: int
""",
    )
    from datetime import date

    assert fields(module.AepTag) == {"title": (str, False), "due": (date, True), "score": (int, True)}
    assert module.AepTag.__bast__.declared_fields["score"].default == 3


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_relation_can_name_a_class_that_comes_later(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    module = declare(
        monkeypatch,
        spelling,
        """
class AepPost(Model):
    writer: «AepWriter»
    editor: «AepWriter | None» = field(on_delete="set_null")
    parent: «AepPost | None» = field(on_delete="set_null")
    notes: HasMany[«AepNote»]
    later: ClassVar[«AepNowhere»]

class AepWriter(Model):
    name: str

class AepNote(Model):
    post: AepPost
""",
    )
    assert relations(module.AepPost) == {
        "writer": ("belongs_to", "AepWriter", False),
        "editor": ("belongs_to", "AepWriter", True),
        "parent": ("belongs_to", "AepPost", True),
        "notes": ("has_many", "AepNote", False),
    }
    registry.configure(features=frozenset({"database", "auth"}))
    assert {"writer_id", "editor_id", "parent_id"} <= set(module.AepPost.__table__.columns.keys())


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_model_inherits_the_fields_of_its_abstract_models(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    module = declare(
        monkeypatch,
        spelling,
        """
class AepStamped(Model, abstract=True):
    note: str | None = None
    maker: «AepMaker | None» = field(on_delete="set_null")

class AepSized(AepStamped, abstract=True):
    size: int

class AepBox(AepSized):
    label: str

class AepMaker(Model):
    name: str
""",
    )
    assert list(module.AepBox.__bast__.declared_fields) == ["note", "maker_id", "size", "label"]
    assert relations(module.AepBox) == {"maker": ("belongs_to", "AepMaker", True)}


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_plain_mixin_with_fields_is_still_refused(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    with pytest.raises(ConfigurationError, match=r"mixin Plain declares field\(s\) lost, owner, which would not"):
        declare(
            monkeypatch,
            spelling,
            """
class Plain:
    lost: int
    owner: «AepOwner | None»
    kept: ClassVar[int] = 1

class AepMixed(Plain, Model):
    name: str
""",
        )


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_an_extension_adds_its_fields(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    module = declare(
        monkeypatch,
        spelling,
        """
class AepExtra(Model, abstract=True):
    nickname: str | None = None
    region: «AepRegion | None» = field(on_delete="set_null")

class AepRegion(Model):
    name: str

    class Meta:
        global_model = True
""",
    )
    registry.configure(features=frozenset({"database", "auth"}), extensions={User: (module.AepExtra,)})
    assert {"nickname", "region_id"} <= set(User.__table__.columns.keys())


def test_a_model_inside_a_function_can_name_its_neighbours() -> None:
    """Names only the function knows, which a string annotation cannot see."""
    from datetime import date as day

    from bast import Model

    class AepLocalOwner(Model):
        born: day

    class AepLocalPet(Model):
        owner: AepLocalOwner | None
        seen: day | None

    assert relations(AepLocalPet) == {"owner": ("belongs_to", "AepLocalOwner", True)}
    assert fields(AepLocalPet)["seen"] == (day, True)


@pytest.mark.skipif(not LAZY, reason="a NameError before Python 3.14")
def test_a_bare_name_inside_a_function_can_come_later(monkeypatch: pytest.MonkeyPatch) -> None:
    module = declare(
        monkeypatch,
        "bare",
        """
def build():
    from datetime import date as day

    class AepFirst(Model):
        second: AepSecond | None
        own: AepFirst | None
        seen: day | None

    class AepSecond(Model):
        name: str

    return AepFirst

first = build()
""",
    )
    assert relations(module.first) == {"second": ("belongs_to", "AepSecond", True), "own": ("belongs_to", "AepFirst", True)}


@pytest.mark.skipif(not LAZY, reason="a NameError before Python 3.14")
def test_a_bare_name_no_model_has_is_refused_at_start_up(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, "bare", "\nclass AepTypo(Model):\n    owner: AepOwnr\n")
    with pytest.raises(ConfigurationError, match="AepTypo.owner: no model named 'AepOwnr' is declared"):
        registry.configure(features=frozenset({"database", "auth"}))


@pytest.mark.skipif(not LAZY, reason="raised by the class body before Python 3.14")
@pytest.mark.parametrize("annotation", ["1 / 0", "AepLater | (1 / 0)"])
def test_an_annotation_that_raises_names_the_model(monkeypatch: pytest.MonkeyPatch, annotation: str) -> None:
    with pytest.raises(ConfigurationError, match=r"AepBroken.*: cannot (read|evaluate).*division by zero"):
        declare(monkeypatch, "bare", f"\nclass AepBroken(Model):\n    a: {annotation}\n")


@pytest.mark.skipif(not LAZY, reason="a NameError before Python 3.14")
def test_an_unsupported_bare_annotation_is_shown_as_it_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ConfigurationError) as raised:
        declare(monkeypatch, "bare", "\nclass AepBad(Model):\n    a: AepLater | int\n")
    if sys.version_info >= (3, 14, 5):
        assert str(raised.value) == "AepBad.a: unsupported field type 'AepLater | int'"
    else:  # Python itself writes `int` as `__annotationlib_name_1__` there
        assert str(raised.value).startswith("AepBad.a: unsupported field type 'AepLater | ")


@pytest.mark.skipif(not LAZY, reason="a NameError before Python 3.14")
def test_a_name_inside_an_unsupported_annotation_is_shown_as_it_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ConfigurationError) as raised:
        declare(monkeypatch, "bare", "class AepBad(Model):\n    a: dict[str, list[AepLater]]\n")
    assert str(raised.value) == "AepBad.a: unsupported field type 'dict[str, list[AepLater]]'"


def test_the_built_in_models_import_in_a_new_process() -> None:
    script = (
        "import bast.auth.models, bast.organizations.models\n"
        "from bast import Model\n"
        "class Tag(Model):\n    title: str\n"
        "print(list(Tag.__bast__.declared_fields), 'user_id' in bast.auth.models.RefreshToken.__bast__.declared_fields)\n"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert (result.stdout.strip(), result.stderr) == ("['title'] True", "")
