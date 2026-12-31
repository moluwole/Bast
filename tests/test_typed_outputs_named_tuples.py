"""Typed outputs: a named tuple result is written as the fixed tuple of its fields, so a `BigInt` in it is a string
(Quinn F4). One whose annotations cannot be resolved (a name imported only for type checking) is refused; one
that holds itself is written as far as it does not, and whole where it meets itself (Cody M2)."""

from decimal import Decimal
from typing import TYPE_CHECKING, NamedTuple

import pytest

from bast import BigInt
from bast.actions import spec_for
from bast.errors import ConfigurationError
from bast.serialization import renderer_for, renderer_of
from tests.test_graphql_outputs import action, sdl_for

if TYPE_CHECKING:
    from decimal import Context as Missing  # never imported at run time: the annotation cannot be resolved


class Counted(NamedTuple):
    amount: Decimal
    tally: BigInt


class Forward(NamedTuple):
    amount: Decimal
    later: "Missing | None" = None


class Chain(NamedTuple):
    tally: BigInt
    next: "Chain | None" = None


def test_a_named_tuple_holding_a_bigint_writes_it_as_a_string() -> None:
    render = renderer_for(Counted)
    assert render(Counted(Decimal("1E+3"), 2**62)) == b'["1000","4611686018427387904"]'


def test_a_named_tuple_whose_annotations_cannot_be_resolved_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="annotations of Forward cannot be read .name 'Missing' is not defined"):
        renderer_of(spec_for(action("ShowForward", Forward)))


def test_a_named_tuple_that_holds_itself_starts_and_ends() -> None:
    spec_for(action("ShowChain", Chain))
    sdl_for(action("ShowChainSdl", Chain))
    render = renderer_for(Chain)
    assert render(Chain(2**62)) == b'["4611686018427387904",null]'
    written = render(Chain(2**62, Chain(7)))  # where it meets itself: written whole, its `BigInt` a number there
    assert written == b'["4611686018427387904",[7,null]]'
