"""Bast's one JSON codec: every module decodes and encodes JSON values through `loads` and `dumps` here, so the
library underneath is named in this file only (tests/architecture/test_json_library.py). Records and pages are
the exception: their output models write them with Pydantic's own `dump_json` (`bast.serialization`).

The library is pydantic_core (`from_json`, `to_json`): Rust, maintained by Pydantic, and already what Bast's
models are validated and written with. It replaced orjson, which had four advisories with no fixed release
(ticket 17tnw2bu3tw). What clients see did not change (tests/test_json.py pins it), and the few places where
the two libraries differ are closed here:

- **Numbers past 64 bits.** An integer outside `[-2**63, 2**64 - 1]` is read as a float, and a number too
  large for a float (`1e400`, an integer of 309 digits) is refused, as before; pydantic_core alone keeps a
  large integer exact and reads `1e400` as infinity. A text that may hold such a number (a run of 19 digits, or
  an exponent of 3 digits) is found by a substring search in C. Then each such number is looked at in the text,
  not the value, so one refused under a repeated key (`{"a": 1e400, "a": 1}`) is still refused; an integer past
  64 bits is given `.0` in the text, and the text is decoded once. The cost is for each such number, not each
  value of the body. A text dense with them (past one for each 128 bytes) has all its numbers checked at once in
  Rust, and `.0` put after each integer past 64 bits in one pass over the text outside its strings, then is
  decoded once too. No 1 MiB body costs much more than the costliest ordinary one (tests/test_json_cost.py).
- **Not-a-number.** `NaN` and `Infinity` are refused on the way in and written as `null` on the way out.
- **Text with a lone surrogate** is refused as not JSON (pydantic_core raises a `TypeError` for it).
- **Exact fractions** (`loads(data, exact_fractions=True)`, for an action whose input holds a `Decimal`:
  `ActionSpec.takes_decimal`): each number with a fraction or an exponent, and each integer past 64 bits, is read
  as a `JsonNumber`, the float `loads` reads that keeps its text, so a `Decimal` reads it exactly (decision D1).
  The decoder is the standard library's (pydantic_core keeps no number's text), with `loads`'s rules: `NaN` and
  `Infinity` refused, a number past a float's range refused (looked for only in a text that may hold one, as
  `loads` looks), strict UTF-8. A text with an escaped surrogate, or nested past 200 levels, is also read by
  `loads`, so it is refused as `loads` refuses it. A text with no such number is read by `loads` alone, and one
  with more containers and such numbers than the standard library reads within the cost bound is refused
  (`JSONTooCostly`), never read through a float. Every other request keeps `loads` (tests/test_json_cost.py bounds
  both).
- **No shared string cache.** Strings decoded for one request are never kept for the next
  (`cache_strings=False`).
- **Sorted keys** (`dumps(value, sort_keys=True)`): dict keys are sorted at every level before encoding, for the
  canonical spellings that name stored state (a cached action's input digest, a rate-limit counter, a GraphQL
  subscription's share key). Callers pass plain JSON values with string keys there.
- **Canonical values** (`canonical`): the spellings that name stored state were written by orjson from Python
  values (a datetime, a UUID, an enum, a dataclass), and pydantic_core spells some of them otherwise (an aware
  UTC datetime as `Z`, not `+00:00`) or masks them (a `SecretStr` inside a model). `canonical` turns a value
  into plain JSON values spelled as orjson spelled them, handing anything else to the caller's `default`, so
  a cached result or a rate-limit counter keeps its key across the switch.

`dumps` writes what pydantic_core writes for the types it knows: callers hand it plain JSON values (`dict` with
string keys, `list`, `tuple`, `str`, `int`, `float`, `bool`, `None`). A value it cannot write, one nested past
255 levels, or a string with a lone surrogate raises `JSONEncodeError`, a `TypeError`.

How deeply JSON may nest on the way in is the doors' check (`bast.json_depth`), made before `loads`; pydantic_core
itself decodes to about 200 levels, the most `REQUEST_MAX_JSON_DEPTH` allows.
"""

import dataclasses
import json
import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from enum import Enum
from typing import Any, Final, NoReturn, cast
from uuid import UUID

from pydantic_core import PydanticSerializationError, SchemaValidator, core_schema, from_json, to_json

__all__ = [
    "TOO_COSTLY_MESSAGE",
    "JSONDecodeError",
    "JSONEncodeError",
    "JSONTooCostly",
    "JsonNumber",
    "canonical",
    "dumps",
    "loads",
    "loads_exact",
]


class JSONDecodeError(ValueError):
    """The text is not one JSON value. The message never quotes the text."""


TOO_COSTLY_MESSAGE: Final = "The request body holds too many values to read its decimals exactly"
"""What REST (a JSON body or a multipart field), MCP and the realtime WebSocket's `call` answer a body `JSONTooCostly`
refuses: it names no value."""


class JSONTooCostly(JSONDecodeError):
    """The text is JSON, but holds more containers and numbers than `loads(..., exact_fractions=True)` reads exactly
    (`_EXACT_MOST`). It is refused rather than read through a float."""


class JSONEncodeError(TypeError):
    """The value cannot be written as JSON."""


class JsonNumber(float):
    """A JSON number read by `loads(..., exact_fractions=True)`: the float `loads` reads, keeping the number's text,
    which `str()` gives. Pydantic reads a float into a `Decimal` by `str()`, so a `Decimal` gets the number exactly;
    a `float` field gets a plain float, and the pipeline makes one of any left where the input takes anything
    (`bast.pipeline`)."""

    __slots__ = ("text",)

    def __init__(self, text: str) -> None:  # pyright: ignore[reportInconsistentConstructor]  (`float.__new__` reads `text`)
        self.text = text

    def __str__(self) -> str:
        return self.text


_INT_MIN: Final = -(2**63)
_INT_MAX: Final = 2**64 - 1
_MOST: Final = str(_INT_MAX).encode()  # 20 digits
_LEAST: Final = str(-_INT_MIN).encode()  # 19 digits, after the minus
_DIGITS_AS_ZERO: Final = bytes.maketrans(b"123456789E+", b"000000000ee")
"""Every digit made `0`, and `E` and `+` made `e`. A number that may be past 64 bits has a run of 19 digits; one that
may be past a float's range has a 3-digit exponent that is not negative (`e000`, or `e+000` made `ee000`). In the
translated body each is a substring, found by a search in C (a fraction of a nanosecond a byte)."""
_MAY_OVERFLOW: Final = (b"0" * 19, b"e000")
_BOUNDS: Final = bytes(i if chr(i) in "0123456789.-+eE" else 32 for i in range(256))
"""A character of a number kept, every other byte made a space: a number is then a run between spaces."""
_PAST_A_FLOAT: Final = (b"e000", b"0" * 210)
"""In the digit-zeroed text: a 3-digit exponent that is not negative, or 210 digits in a row: the only numbers that
can be past a float's range. With an exponent of two figures or fewer a number is past it only with 210 digits or
more before the point (`1` and 220 zeros `e99`: review round 5, Cody H1); 209 digits and `e99` come to under 1e308."""
_PAST_64_BITS: Final = (b"0" * 20, b"-" + b"0" * 19)
"""In the digit-zeroed text: 20 digits in a row, or a minus and 19: the only integers that can be outside
`[-2**63, 2**64 - 1]` (`0` * 20 also finds every run of 309)."""
_LONG_RUN: Final = re.compile(b"0" * 19 + b"+")
"""In the digit-zeroed text, a run of 19 digits or more: the only integers that may be past 64 bits. The search is
for a fixed prefix, in C; a run is found from its first digit."""
_FRACTION_OR_EXPONENT: Final = (b".", b"e")
_JOIN: Final = b"\x03"
"""What the parts of a text outside its strings are joined with while `_past_64_bits` reads them: no quote, and,
like the two marks below, never part of a text that is JSON."""
_ESCAPED_BACKSLASH: Final = b"\x01\x01"
_ESCAPED_QUOTE: Final = b"\x02\x02"
"""What an escaped backslash and an escaped quote are made while the quotes of a text are counted or split at: the
same length, and no quote. JSON holds no raw control character, so neither is part of a text that is decoded."""
_FEW: Final = 256
_BYTES_A_NUMBER: Final = 128
"""Up to `_FEW` numbers that may overflow (or strings that look like them), or one for each `_BYTES_A_NUMBER` bytes of
the text if that is more, are looked at one by one, at under a microsecond each; past it, all the numbers of the text
at once (`_many`). Tuned so that no 1 MiB body costs more than about 1.5 times what the costliest ordinary 1 MiB body
(many small, nested containers) costs to decode: up to about 1.1 times measured below the switch and 0.9 past it, both
decoded by pydantic_core (review round 7; tests/test_json_cost.py)."""
_AS_LIST: Final = bytes.maketrans(b"{}:", b"[],")
_FINITE: Final = SchemaValidator(core_schema.list_schema(core_schema.float_schema(allow_inf_nan=False)))
"""Every number of a text, as a list of floats: refused when one is past a float's range."""
_INFINITY: Final = float("inf")
_TOO_DEEP: Final = object()
_UNREAD: Final = object()


def loads_exact(data: bytes) -> Any:
    """JSON that Bast wrote itself (`dumps`), read with an integer past 64 bits kept exact: the MCP door's structured
    content is the same JSON as its text item. Not for text a client sent, which `loads` reads with orjson's rules."""
    try:
        return from_json(data, allow_inf_nan=False, cache_strings=False)  # `NaN` refused: Bast never writes it
    except ValueError:
        pass
    raise JSONDecodeError("The text is not valid JSON")  # outside the handler: the error holding the text is not kept


def loads(data: bytes | bytearray | memoryview | str, *, exact_fractions: bool = False) -> Any:
    """The JSON value `data` holds (UTF-8 bytes, or text); `JSONDecodeError` for anything that is not one. With
    `exact_fractions`, each number with a fraction or an exponent, and each integer past 64 bits, is a `JsonNumber`
    (`_exact`)."""
    if exact_fractions:
        return _exact(data)
    # On every request: no isinstance checks and no extra calls on the way through. Text, bytes, a bytearray and a
    # memoryview are told apart by the error each raises.
    raw: Any = data
    zeroed: Any = None
    try:
        b"" in raw  # pyright: ignore[reportUnusedExpression]: a TypeError for text
        zeroed = raw.translate(_DIGITS_AS_ZERO)  # an AttributeError for a memoryview
    except (TypeError, AttributeError):
        pass
    if zeroed is None:  # outside the handler: a refusal below keeps no error behind it
        return loads(_other(raw))
    if _MAY_OVERFLOW[0] in zeroed or _MAY_OVERFLOW[1] in zeroed:
        return _careful(bytes(raw), zeroed)
    try:  # `_decoded`, inline: one call less on every request
        value = from_json(raw, allow_inf_nan=False, cache_strings=False)
    except ValueError as exc:
        if not str(exc).startswith("recursion limit exceeded"):
            raise JSONDecodeError("The text is not valid JSON") from None
        value = _TOO_DEEP  # read below, outside the handler: a refusal there keeps no error behind it
    return _deep(data) if value is _TOO_DEEP else value


_EXACT_MOST: Final = 1 << 17
"""The most containers and numbers with a fraction or an exponent (all numbers, in a text that may hold an integer
past 64 bits), outside its strings, a text read exactly may hold: the standard library reads it, at up to about
half what the costliest ordinary 1 MiB body costs `loads` here, so that a CPU where it is twice as slow (#180) stays
under the bound (tests/test_json_cost.py). Counted in C before the read; past it the text is refused (`JSONTooCostly`)."""
_CHECKED_DEPTH: Final = 200
"""Past this many levels a text read exactly is first read by `loads`, which refuses it as it refuses any text
nested too deeply for it (about 255 levels)."""
_NUMBER_STARTS: Final = tuple(bytes((sep,)) + b"0" for sep in b",:[ \t\n\r-")
"""In the digit-zeroed text, where a number starts (some strings too: the count is only a bound)."""


def _exact(data: bytes | bytearray | memoryview | str) -> Any:
    """`data` with each number with a fraction or an exponent, and each integer past 64 bits, as a `JsonNumber`;
    refused exactly where `loads` refuses it.

    A text with neither (by a substring search in C on the digit-zeroed text) is what `loads` reads: pydantic_core
    alone. Any other is read by the standard library's decoder (pydantic_core keeps no number's text), unless it
    holds more than `_EXACT_MOST` containers and such numbers: then it is refused (`JSONTooCostly`), once `loads`
    has refused it if it is not JSON. Only a text that may hold a number past a float's range has each such number
    checked (a few one by one before the read, `_few_and_finite`; past them, each of the read's numbers), and only
    one that may hold an integer past 64 bits has its integers read through Python, as `loads` looks only where it
    may have to. A text with an escaped surrogate, or nested past `_CHECKED_DEPTH`, is read by `loads` first: it
    refuses a lone surrogate (in a key, or under a key that is repeated, too) and a text nested too deeply as it
    refuses them everywhere. Past the count on the raw text, it is counted again outside its strings: a decimal sent
    as a string needs no exact read, so a text whose numbers outside strings have no fraction is what `loads` reads,
    and only one with too many containers and such numbers outside strings is refused."""
    raw: Any = data if isinstance(data, bytes | bytearray) else _other(data)
    zeroed = whole = raw.translate(_DIGITS_AS_ZERO)
    past_64_bits = _PAST_64_BITS[0] in zeroed or _PAST_64_BITS[1] in zeroed
    fractions = zeroed.count(b"0.") + zeroed.count(b"0e")  # `E` and `+` are `e` there: `1E+5` is `0ee0`
    if not fractions and not past_64_bits:
        return loads(raw)
    if raw.count(b"[") + raw.count(b"{") + _numbers(zeroed, fractions, past_64_bits) > _EXACT_MOST:
        # Counted again outside the strings: a decimal sent as a string (`"1.10"`), or a bracket in a string,
        # needs no exact read. Only a text past the count pays for cutting its strings out.
        outside = _outside_strings(raw)
        zeroed = outside.translate(_DIGITS_AS_ZERO)
        past_64_bits = _PAST_64_BITS[0] in zeroed or _PAST_64_BITS[1] in zeroed
        fractions = zeroed.count(b"0.") + zeroed.count(b"0e")
        if not fractions and not past_64_bits:
            return loads(raw)
        if outside.count(b"[") + outside.count(b"{") + _numbers(zeroed, fractions, past_64_bits) > _EXACT_MOST:
            loads(raw)  # a text that is not JSON is refused as such
            raise JSONTooCostly("The text holds too many values to read its numbers exactly")
    from bast.json_depth import too_deep  # here: the kernel loads no other module when imported (tests/architecture)

    if b"\\ud" in raw or b"\\uD" in raw or too_deep(raw, _CHECKED_DEPTH):
        loads(raw)  # refuses a lone surrogate, or a text nested too deeply, as `loads` does
    past_a_float = _PAST_A_FLOAT[0] in zeroed or _PAST_A_FLOAT[1] in zeroed
    if past_a_float and _few_and_finite(bytes(raw), whole):
        past_a_float = False  # each looked at already: none of the read's numbers is checked again
    value: Any = _UNREAD
    try:
        value = json.loads(
            raw.decode("utf-8"),
            parse_float=_finite_number if past_a_float else JsonNumber,
            parse_int=_exact_int if past_64_bits else None,
            parse_constant=_no_constant,
        )
    except (ValueError, RecursionError):
        pass
    if value is _UNREAD:  # outside the handler: the error holding the text is not kept
        _refused()
    return value


def _numbers(zeroed: bytes, fractions: int, past_64_bits: bool) -> int:
    """The numbers the exact read counts in `zeroed` (a digit-zeroed text): those with a fraction or an exponent, or
    every number when one may be an integer past 64 bits (each integer is then read through Python)."""
    return sum(zeroed.count(start) for start in _NUMBER_STARTS) if past_64_bits else fractions


def _outside_strings(text: bytes) -> bytes:
    """`text` with its strings cut out (each made a space), in C: escaped backslashes and quotes are masked first,
    so a split on the quotes finds every string. Only for counting: a text that is not JSON is refused by the read."""
    if b"\\" in text:
        text = text.replace(b"\\\\", _ESCAPED_BACKSLASH).replace(b'\\"', _ESCAPED_QUOTE)
    return b" ".join(text.split(b'"')[0::2])


def _few_and_finite(data: bytes, zeroed: bytes) -> bool:
    """Whether `data` (`zeroed`, digit-zeroed) holds few numbers that may be past a float's range (by
    `_PAST_A_FLOAT`), as `_careful` counts few, each looked at one by one and within it: then the read checks none of
    its numbers (`_finite_number`, a call in Python for each, as slow as the read itself on a body of fractions). One
    outside a string past it is refused, as `loads` refuses it; what looks like one in a string is passed over, by
    the count of the quotes before it. False past the few: the read then checks each."""
    few = max(_FEW, len(data) // _BYTES_A_NUMBER)
    if zeroed.count(_PAST_A_FLOAT[0]) + zeroed.count(_PAST_A_FLOAT[1]) > few:  # in C: no finding them one by one
        return False
    bounds = data.translate(_BOUNDS)
    numbers: dict[int, bytes] = {}
    for needle in _PAST_A_FLOAT:  # what both find counts once
        numbers.update(_numbers_at(data, zeroed, bounds, needle, few + 1))
    if len(numbers) > few:
        return False
    text = data.replace(b"\\\\", _ESCAPED_BACKSLASH).replace(b'\\"', _ESCAPED_QUOTE) if b"\\" in data else data
    quotes = before = 0
    for start in sorted(numbers):
        quotes += text.count(b'"', before, start)
        before = start
        if not quotes % 2 and not _finite(numbers[start]):
            return _refused()  # past a float's range, or not a number
    return True


def _finite_number(text: str) -> JsonNumber:
    number = JsonNumber(text)
    if number in (_INFINITY, -_INFINITY):
        raise ValueError("A number in the text is too large")
    return number


def _exact_int(text: str) -> int | JsonNumber:
    """An integer within 64 bits as an int; past them, the float `loads` reads, keeping its text (a `JsonNumber`)."""
    value = int(text)
    return value if _INT_MIN <= value <= _INT_MAX else _finite_number(text)


def _other(data: Any) -> bytes:
    """Text as UTF-8, or a memoryview's bytes; a `TypeError`, as pydantic_core gave, for anything else."""
    if isinstance(data, memoryview):
        return data.tobytes()
    if not isinstance(data, str):
        raise TypeError("Expected bytes, bytearray or str")
    try:
        return data.encode()
    except UnicodeEncodeError:  # a lone surrogate: the text has no UTF-8 form
        pass
    raise JSONDecodeError("The text is not valid UTF-8")


def _decoded(text: bytes | bytearray, data: Any = None) -> Any:
    """`text` decoded by pydantic_core; a text deeper than it decodes read by `_deep` from `data` (`text` itself,
    or the text `text` was written from), or, when `data` is `_TOO_DEEP`, `_TOO_DEEP` returned for the caller."""
    try:
        value = from_json(text, allow_inf_nan=False, cache_strings=False)
    except ValueError as exc:
        if not str(exc).startswith("recursion limit exceeded"):
            raise JSONDecodeError("The text is not valid JSON") from None
        value = _TOO_DEEP  # read below, outside the handler: a refusal there keeps no error behind it
    if value is not _TOO_DEEP or data is _TOO_DEEP:
        return value
    return _deep(text if data is None else data)


def _careful(data: bytes, zeroed: bytes) -> Any:
    """`data`, which may hold a number past 64 bits or past a float's range, decoded once, with orjson's rules.

    Each such number is looked at: one past a float's range is refused, wherever it is in the text (one under a key
    that is repeated too, though the value would not hold it); after each integer past 64 bits the text is given
    `.0`, which pydantic_core reads as the nearest float, as orjson did. Then the text is decoded. What looks like
    such a number in a string is passed over, by the count of the quotes before it. Past the cap, `_many`.
    Linear in the body, with no work for each of its values."""
    numbers: dict[int, bytes] = {}
    few = max(_FEW, len(data) // _BYTES_A_NUMBER)
    if zeroed.count(_MAY_OVERFLOW[0]) + zeroed.count(_MAY_OVERFLOW[1]) > few:  # in C: no finding them one by one
        return _many(data)
    bounds = data.translate(_BOUNDS)
    for needle in _MAY_OVERFLOW:  # `0` * 19 finds every integer that may be past 64 bits; what both find counts once
        numbers.update(_numbers_at(data, zeroed, bounds, needle, few + 1))
        if len(numbers) > few:
            return _many(data)
    text = data.replace(b"\\\\", _ESCAPED_BACKSLASH).replace(b'\\"', _ESCAPED_QUOTE) if b"\\" in data else data
    ends: list[int] = []
    quotes = before = 0
    for start in sorted(numbers):
        quotes += text.count(b'"', before, start)
        before = start
        if quotes % 2:
            continue  # in a string
        number = numbers[start]
        if b"e" in number or b"E" in number or b"." in number:
            if _finite(number):
                continue
            return _refused()  # past a float's range, or not a number
        digits = number[1:] if number[:1] == b"-" else number
        if not digits.isdigit() or (len(digits) > 308 and not _finite(number)):
            return _refused()  # not a number, or an integer too large for a float
        # Past 64 bits, by its digits against the bound's: digit strings of one length compare as their numbers do.
        bound = _MOST if digits is number else _LEAST
        if len(digits) > len(bound) or (len(digits) == len(bound) and digits > bound):
            ends.append(start + len(number))
    return _decoded(_as_floats(data, ends), data)


def _many(data: bytes) -> Any:
    """`_careful` for a text with many numbers that may overflow, or many strings that look like them. Where its
    numbers outside strings may be past a float's range, every one of them is checked at once by pydantic_core (a
    list of them as floats); where they may be past 64 bits, `.0` is put after each integer past 64 bits outside
    strings, in one pass over the text with its strings taken out (`_past_64_bits`); then it is decoded by
    pydantic_core, as every other text is, which refuses a lone surrogate (keys too); a text deeper than it decodes
    is read by `_deep`, once its strings are checked for one. No standard library decoder and no round trip for any
    text pydantic_core decodes: what the text costs against the costliest ordinary one does not depend on how the two
    decoders compare on a given CPU (#180, the owner's decision). Each check that refuses only refuses: a text that
    is not JSON is refused by the decode after it."""
    masked = b"\\" in data
    text = data.replace(b"\\\\", _ESCAPED_BACKSLASH).replace(b'\\"', _ESCAPED_QUOTE) if masked else data
    parts = text.split(b'"')
    outside = _JOIN.join(parts[0::2])  # each string made a mark
    zeroed = outside.translate(_DIGITS_AS_ZERO)
    if _PAST_A_FLOAT[0] in zeroed or _PAST_A_FLOAT[1] in zeroed:
        # One list of every value: strings and literals made `0`, objects made lists, no whitespace, empty lists made
        # `0`, then no brackets. In JSON no number then joins another.
        flat = outside.replace(_JOIN, b"0").replace(b"true", b"0").replace(b"false", b"0").replace(b"null", b"0")
        flat = flat.translate(_AS_LIST, b" \t\n\r").replace(b"[]", b"0").translate(None, b"[]")
        finite = True
        try:
            _FINITE.validate_json(b"[" + flat + b"]")
        except ValueError:
            finite = False
        if not finite:  # outside the handler: the refusal keeps no error behind it
            return _refused()
    if _PAST_64_BITS[0] not in zeroed and _PAST_64_BITS[1] not in zeroed:
        return _decoded(data)
    if b"\x01" in data or b"\x02" in data or b"\x03" in data:
        return _refused()  # a raw control character is never JSON; the marks below are then only the ones made here
    strings = parts[1::2]
    parts[0::2] = _past_64_bits(outside, zeroed).split(_JOIN)  # as many: no mark is left in the text, `.0` holds none
    text = b'"'.join(parts)
    if masked:
        text = text.replace(_ESCAPED_QUOTE, b'\\"').replace(_ESCAPED_BACKSLASH, b"\\\\")
    value = _decoded(text, _TOO_DEEP)
    if value is not _TOO_DEEP:
        return value
    # Past what pydantic_core decodes: `_deep` reads it, and drops the value of a key that is repeated, so a lone
    # surrogate is looked for in every string first, as pydantic_core refuses it (review round 7, Cody L1).
    if b"\\ud" in data or b"\\uD" in data:
        quoted = b'["' + b'","'.join(strings) + b'"]'
        quoted = quoted.replace(_ESCAPED_QUOTE, b'\\"').replace(_ESCAPED_BACKSLASH, b"\\\\")
        valid = True
        try:
            from_json(quoted, cache_strings=False)
        except ValueError:
            valid = False
        if not valid:  # outside the handler: the refusal keeps no error behind it
            return _refused()
    return _deep(data)


def _past_64_bits(outside: bytes, zeroed: bytes) -> bytes:
    """`outside` (what is outside the strings of a text) with `.0` after each integer past 64 bits. Each run of 19
    digits or more is found by a search in C in `zeroed` (`outside`, digit-zeroed); one that is part of a fraction or
    an exponent, or that is not past 64 bits by its digits against the bound's, is left as it is."""
    pieces: list[bytes] = []
    start = 0
    for found in _LONG_RUN.finditer(zeroed):
        at, end = found.span()
        if zeroed[end : end + 1] in _FRACTION_OR_EXPONENT:
            continue  # a float: within a float's range, as `_FINITE` found
        sign = zeroed[at - 1 : at]
        if sign in _FRACTION_OR_EXPONENT:
            continue  # the digits of a fraction or of an exponent
        if sign == b"-":
            if zeroed[at - 2 : at - 1] == b"e":
                continue  # a negative exponent
            bound = _LEAST
        else:
            bound = _MOST
        digits = end - at
        if digits < len(bound) or (digits == len(bound) and outside[at:end] <= bound):
            continue  # within 64 bits (digit strings of one length compare as their numbers do)
        pieces += (outside[start:end], b".0")
        start = end
    pieces.append(outside[start:])
    return b"".join(pieces)


def _refused() -> NoReturn:
    raise JSONDecodeError("The text is not valid JSON")


def _as_floats(text: bytes, ends: list[int]) -> bytes:
    """`text` with `.0` after each integer that ends at one of `ends`."""
    if not ends:
        return text
    pieces: list[bytes] = []
    start = 0
    for end in ends:
        pieces += (text[start:end], b".0")
        start = end
    pieces.append(text[start:])
    return b"".join(pieces)


def _finite(number: bytes) -> bool:
    """Whether `number` is within a float's range (a text that is not a number is not)."""
    try:
        return float(number) not in (_INFINITY, -_INFINITY)
    except ValueError:
        return False


def _numbers_at(data: bytes, zeroed: bytes, bounds: bytes, needle: bytes, most: int) -> dict[int, bytes]:
    """Up to `most` numbers of `data` that hold `needle` (in `zeroed`), by where each starts."""
    found: dict[int, bytes] = {}
    at = zeroed.find(needle)
    while at != -1 and len(found) < most:
        start = bounds.rfind(b" ", 0, at) + 1
        end = bounds.find(b" ", at)
        if end == -1:
            end = len(bounds)
        found[start] = data[start:end]
        at = zeroed.find(needle, end)
    return found


def _deep(data: bytes | bytearray | memoryview | str) -> Any:
    """A text nested past what pydantic_core decodes (about 200 levels) but no deeper than `dumps` writes (255),
    read by the standard library's decoder with the same rules (no `NaN` or `Infinity`, integers past 64 bits as
    floats, a number too large for a float refused, strict UTF-8, no lone surrogate). The doors refuse text this deep
    before decoding it (`REQUEST_MAX_JSON_DEPTH` is at most 200): at this depth it reads back a value Bast wrote
    itself, a cached result or a broker message. A lone surrogate under a key that is repeated, which the value does
    not keep, is not looked for at this depth (Bast never writes one)."""
    value = _reread(data)
    try:
        to_json(value)  # a lone surrogate, or deeper than `dumps` writes
    except (ValueError, PydanticSerializationError):
        pass
    else:
        return value
    raise JSONDecodeError("The text is not valid JSON")  # outside the handler: the error holding the text is not kept


def _reread(data: bytes | bytearray | memoryview | str) -> Any:
    """`data` read by the standard library's decoder with orjson's rules: no `NaN` or `Infinity`, an integer past
    64 bits as a float, a number too large for a float refused, strict UTF-8, the last of a repeated key winning.
    Faster than walking the value pydantic_core decoded, and it reads the text: a number under a repeated key is
    still read. pydantic_core refused `data` only for its depth, and the decoder's own grammar refuses what is not
    JSON."""
    try:
        text = data if isinstance(data, str) else bytes(data).decode("utf-8")
        return json.loads(text, parse_constant=_no_constant, parse_int=_int, parse_float=_float)
    except (ValueError, RecursionError):
        pass
    raise JSONDecodeError("The text is not valid JSON")  # outside the handler: the error holding the text is not kept


def _no_constant(name: str) -> Any:
    raise ValueError("NaN and Infinity are not JSON")


def _int(text: str) -> int | float:
    value = int(text)
    return value if _INT_MIN <= value <= _INT_MAX else _float(text)


def _float(text: str) -> float:
    value = float(text)
    if value in (_INFINITY, -_INFINITY):
        raise ValueError("A number in the text is too large")
    return value


def dumps(value: Any, *, sort_keys: bool = False) -> bytes:
    """`value` as compact UTF-8 JSON bytes; dict keys sorted at every level when `sort_keys`."""
    try:
        return to_json(_sorted(value) if sort_keys else value, inf_nan_mode="null")
    except (PydanticSerializationError, RecursionError) as exc:
        reason = "a string is not valid UTF-8" if "surrogates not allowed" in str(exc) else type(exc).__name__
    raise JSONEncodeError(f"Cannot write the value as JSON: {reason}")  # outside the handler: the error naming the
    # character is not kept; the reason names no value


def _sorted(value: Any) -> Any:
    if isinstance(value, dict):
        mapping = cast(dict[Any, Any], value)
        return {key: _sorted(mapping[key]) for key in sorted(mapping)}
    if isinstance(value, list | tuple):
        return [_sorted(item) for item in cast(list[Any], value)]
    return value


def canonical(value: Any, default: Callable[[Any], Any], *, non_str_keys: bool = False) -> Any:
    """`value` as plain JSON values, spelled as orjson spelled them: `None`, `bool`, `str`, `float` and `int` (within
    64 bits) as they are; an enum as its value; a `dict` (string keys), a `list` and a `tuple` (not a subclass of
    it) item by item; a `datetime`, `date` or `time` in ISO 8601 (`_iso`); a `UUID` as its text; a dataclass
    instance as a dict of the fields `__init__` takes whose names do not start with `_`; anything else (a `float`
    or `tuple` subclass included) as what `default` returns for it, made canonical in turn. Checked against
    orjson 3.13 on these and on every whole-second offset within two hours. Where it cannot match: keys orjson
    would have written twice (`1` and `"1"`) are refused.

    `JSONEncodeError` (a `TypeError`) for an integer past 64 bits, a key that is not a string (unless
    `non_str_keys`: then an int, float, bool, None, enum, date, time, datetime or UUID key is written as its JSON
    text, and keys that would then repeat are refused), or a value nested too deeply."""
    try:
        return _canonical(value, default, non_str_keys)
    except RecursionError:
        raise JSONEncodeError("Cannot write the value as JSON: nested too deeply") from None


def _canonical(value: Any, default: Callable[[Any], Any], non_str_keys: bool) -> Any:
    if isinstance(value, Enum):
        return _canonical(value.value, default, non_str_keys)
    if value is None or isinstance(value, bool) or type(value) is float:
        return value
    if type(value) is JsonNumber:  # a number read exactly is spelled as the float `loads` reads
        return float(value)
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, int):
        if not _INT_MIN <= value <= _INT_MAX:
            raise JSONEncodeError("Cannot write an integer past 64 bits")
        return int(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in cast(dict[Any, Any], value).items():
            text = _key(key, non_str_keys)
            if text in out:
                raise JSONEncodeError("Two keys are written alike")
            out[text] = _canonical(item, default, non_str_keys)
        return out
    if isinstance(value, list) or type(value) is tuple:
        return [_canonical(item, default, non_str_keys) for item in cast(list[Any], value)]
    if isinstance(value, datetime | date | time):
        return _iso(value)
    if isinstance(value, UUID):
        return str(value)
    if "__dataclass_fields__" in type(value).__dict__:  # a dataclass; a plain subclass of one goes to `default`
        return {
            f.name: _canonical(getattr(value, f.name), default, non_str_keys)
            for f in dataclasses.fields(value)
            if f.init and not f.name.startswith("_")
        }
    return _canonical(default(value), default, non_str_keys)


def _key(key: Any, non_str_keys: bool) -> str:
    if isinstance(key, str):
        return str.__str__(key)
    if not non_str_keys:
        raise JSONEncodeError("A dict key must be a string")
    if isinstance(key, Enum):
        return _key(key.value, non_str_keys)
    if key is None or isinstance(key, bool | int | float):
        return dumps(_canonical(key, _refuse, non_str_keys)).decode()
    if isinstance(key, datetime | date | time):
        return _iso(key)
    if isinstance(key, UUID):
        return str(key)
    raise JSONEncodeError(f"Cannot write a dict key of type {type(key).__name__}")


def _iso(value: datetime | date | time) -> str:
    """ISO 8601 as orjson wrote it: an offset of whole minutes as `isoformat` writes it; an offset with seconds
    (old local mean times in the tz database) rounded to the nearest minute, half up, after dropping any fraction
    of a second downwards, as `+HH:MM` with the minutes not carried into the hours (`+00:60`). A `time` with a time
    zone is refused, as orjson refused it."""
    if not isinstance(value, datetime | time):
        return value.isoformat()
    offset = value.utcoffset()
    if isinstance(value, time) and value.tzinfo is not None:
        raise JSONEncodeError("Cannot write a time with a time zone")
    if offset is None or not (offset.seconds % 60 or offset.microseconds):
        return value.isoformat()
    seconds = offset.days * 86400 + offset.seconds  # a fraction of a second dropped downwards, as orjson did
    sign = "-" if offset < timedelta(0) else "+"
    total = abs(seconds)
    return f"{value.replace(tzinfo=None).isoformat()}{sign}{total // 3600:02}:{(total % 3600 + 30) // 60:02}"


def _refuse(value: Any) -> Any:
    raise JSONEncodeError(f"Cannot write a value of type {type(value).__name__}")
