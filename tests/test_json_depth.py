"""`bast.json_depth`: how deeply a JSON text nests, checked before it is decoded."""

import pytest

from bast.json_depth import too_deep


def nested(depth: int, *, opener: str = "[", closer: str = "]") -> str:
    return opener * depth + closer * depth


@pytest.mark.parametrize("kind", [str, bytes], ids=["str", "bytes"])
@pytest.mark.parametrize(
    ("text", "depth"),
    [
        ("", 0),
        ("1", 0),
        ('"x"', 0),
        ("[]", 1),
        ("{}", 1),
        ('{"a": [1, {"b": []}]}', 4),
        ("[[],[],[],[],[],[]]", 2),  # wide, not deep: more brackets than levels
        ('{"a": "[[[[[[[[[["}', 1),  # brackets inside a string do not nest
        ('{"a": "\\"[[[[[[[[[["}', 1),  # nor after an escaped quote
        ('{"a\\\\": [[[[]]]]}', 5),  # an escaped backslash ends before the quote
        ('["\\u005b[[[[[[[[[["]', 1),
        (nested(64), 64),
        (nested(30, opener='{"a":', closer="}"), 30),
    ],
)
def test_depth_is_the_deepest_opener_outside_strings(kind: type, text: str, depth: int) -> None:
    data = text if kind is str else text.encode()
    assert not too_deep(data, depth)
    if depth:
        assert too_deep(data, depth - 1)


@pytest.mark.parametrize("depth", [65, 1025, 100_000, 500_000])
def test_a_deep_text_inside_the_body_limit_is_too_deep(depth: int) -> None:
    assert too_deep(nested(depth).encode(), 64)
    assert too_deep(nested(depth), 64)


def test_non_ascii_text_is_measured() -> None:
    assert not too_deep('["é", ["日本"]]' * 40, 2)
    assert too_deep('["é", [["日本"]]]', 2)


def test_an_unterminated_string_counts_its_brackets() -> None:
    """Invalid JSON either way (the door's decode refuses it); over-counting it is safe."""
    assert too_deep('["[[[[', 2)
