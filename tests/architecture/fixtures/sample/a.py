"""Planted for the checker tests: a and b import each other at module level."""

from tests.architecture.fixtures.sample import b

VALUE = 1
PARTNER = b.__name__
