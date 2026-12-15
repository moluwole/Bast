"""Planted: the one module allowed to import the provider SDK."""

import anthropic  # pyright: ignore[reportMissingImports]  # planted: the SDK is not installed

CLIENT = anthropic.__name__
