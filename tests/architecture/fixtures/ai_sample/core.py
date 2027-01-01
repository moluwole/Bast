"""Planted: a core module that imports the SDK (a violation) and the data layer."""

import anthropic  # pyright: ignore[reportMissingImports]  # planted: the SDK is not installed
import sqlalchemy

NAMES = (anthropic.__name__, sqlalchemy.__name__)
