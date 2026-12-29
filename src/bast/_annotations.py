"""Reading what a class body annotates, on every Python.

Until Python 3.13 a class holds its annotations in its `__dict__`. From 3.14 (PEP 649) Python builds them when they are asked
for, and a name that does not exist yet, which was a NameError, can be asked for as a `ForwardRef`.
"""

import sys
from collections.abc import Mapping
from typing import Any


def own_annotations(cls: type) -> dict[str, Any]:
    """The annotations written on `cls` itself, never a parent's, in order and as written: a string stays a string, and
    on Python 3.14 an annotation with a name that does not exist yet holds a `ForwardRef`.

    On 3.14 each call runs the annotations' expressions, which can raise anything: call it at start-up only."""
    if sys.version_info >= (3, 14):
        import annotationlib

        return annotationlib.get_annotations(cls, format=annotationlib.Format.FORWARDREF)
    return cls.__dict__.get("__annotations__", {})


def evaluate_reference(reference: Any, owner: type, module: dict[str, Any], unknown: Mapping[str, Any]) -> Any:
    """What a `ForwardRef` that Python 3.14 made for an annotation of `owner` stands for, in the names of `module` and of the
    function or class body it was written in. A name that is still in none of them is looked up in `unknown`.

    `ForwardRef.evaluate` copies the names it is given into a plain dict, so a mapping that answers for a missing name would
    not be asked: each name it misses is added here, and it starts again."""
    names: dict[str, Any] = {}
    while True:
        try:
            return reference.evaluate(globals=module, locals=names, owner=owner)
        except NameError as exc:
            if exc.name is None or exc.name in names:
                raise
            names[exc.name] = unknown[exc.name]


def shown(annotation: Any) -> str:
    """`annotation` for an error message: a `ForwardRef` that Python 3.14 made as the text it was written as."""
    if sys.version_info >= (3, 14):
        import annotationlib

        if isinstance(annotation, annotationlib.ForwardRef):
            return repr(annotation.evaluate(format=annotationlib.Format.STRING))
    return repr(annotation)
