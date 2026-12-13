"""`bast.json_depth`: how deeply a JSON text nests, checked before it is decoded."""

import json
import random
import time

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


@pytest.mark.parametrize("escaped", [False, True], ids=["split", "regex"])
def test_an_unterminated_string_hides_what_follows_and_the_decode_refuses_it(escaped: bool) -> None:
    """Not JSON either way: whatever is counted after its quote, the door's decode refuses it."""
    text = '[["' + ("\\n" if escaped else "") + "[[[["
    assert not too_deep(text, 2)
    with pytest.raises(ValueError):
        json.loads(text)


@pytest.mark.parametrize(
    "tail",
    [b'\\"', b'"', b"\\", b'"\\', b'\\\\"', b"\\u0022"],
    ids=["escaped-quotes", "quotes", "backslashes", "quote-backslash", "escaped-backslash-quote", "unicode-escape"],
)
def test_the_scan_is_linear_in_the_text(tail: bytes) -> None:
    """Past the bracket count, 1 MiB of any shape is measured in one pass: none is retried from every quote."""
    text = b"[" * 70 + b'"' + tail * (1024 * 1024 // len(tail))
    started = time.thread_time()
    too_deep(text, 64)
    assert time.thread_time() - started < 0.5


def test_a_deep_text_stops_at_the_cap() -> None:
    text = b"[" * 500_000 + b"]" * 500_000
    started = time.thread_time()
    assert too_deep(text, 64)
    assert time.thread_time() - started < 0.5


def _value(rng: random.Random, depth: int) -> object:
    roll = rng.random()
    if depth > 0 and roll < 0.35:
        return [_value(rng, depth - 1) for _ in range(rng.randrange(4))]
    if depth > 0 and roll < 0.7:
        return {_string(rng): _value(rng, depth - 1) for _ in range(rng.randrange(4))}
    return rng.choice([_string(rng), rng.randrange(-5, 5), None, True, 1.5])


def _string(rng: random.Random) -> str:
    return "".join(rng.choice('ab[]{}"\\\n é日\x00') for _ in range(rng.randrange(6)))


def _depth(value: object) -> int:
    if isinstance(value, list):
        return 1 + max((_depth(item) for item in value), default=0)
    if isinstance(value, dict):
        return 1 + max((_depth(item) for item in value.values()), default=0)
    return 0


@pytest.mark.parametrize("seed", range(40))
def test_the_scan_agrees_with_the_decoded_depth(seed: int) -> None:
    rng = random.Random(seed)
    value = _value(rng, rng.randrange(1, 12))
    depth = _depth(value)
    for text in (json.dumps(value), json.dumps(value, ensure_ascii=False), json.dumps(value, ensure_ascii=False).encode()):
        assert not too_deep(text, max(depth, 1))
        if depth > 1:
            assert too_deep(text, depth - 1)
