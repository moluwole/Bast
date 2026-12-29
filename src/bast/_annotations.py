"""Reading what a class body or a function annotates, on every Python.

Until Python 3.13 a class holds its annotations in its `__dict__`. From 3.14 (PEP 649) Python builds them when they are asked
for, and a name that does not exist yet, which was a NameError, can be asked for as a `ForwardRef`.
"""

import inspect
import sys
from collections.abc import Callable, Mapping
from typing import Any, get_args


def own_annotations(cls: type) -> dict[str, Any]:
    """The annotations written on `cls` itself, never a parent's, in order and as written: a string stays a string, and
    on Python 3.14 an annotation with a name that does not exist yet holds a `ForwardRef`.

    On 3.14 each call runs the annotations' expressions, which can raise anything: call it at start-up only."""
    if sys.version_info >= (3, 14):
        import annotationlib

        return annotationlib.get_annotations(cls, format=annotationlib.Format.FORWARDREF)
    return cls.__dict__.get("__annotations__", {})


def signature(function: Callable[..., Any]) -> inspect.Signature:
    """`inspect.signature(function)` for its parameters, where a type that does not exist at run time (one imported only for
    type checking, or a class that comes later) is no error: Python 3.14 would evaluate it and raise NameError."""
    if sys.version_info >= (3, 14):
        import annotationlib

        return inspect.signature(function, annotation_format=annotationlib.Format.FORWARDREF)
    return inspect.signature(function)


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
    """`annotation` for an error message: each `ForwardRef` that Python 3.14 made, inside it too, as the text it was written
    as."""
    written = text = repr(annotation)
    if sys.version_info >= (3, 14):
        import annotationlib

        parts = [annotation]
        for part in parts:  # grows as it goes: the parts of each part
            if isinstance(part, annotationlib.ForwardRef):
                text = text.replace(repr(part), part.evaluate(format=annotationlib.Format.STRING))
            parts.extend(get_args(part))
    return written if text == written else repr(text)
