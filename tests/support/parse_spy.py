"""A record of every document graphql-core parses, whoever calls the parser (Bast, Strawberry, a test)."""

from typing import Any

import pytest
from graphql.language.parser import Parser


def spy_on_parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """From now on, the body of each document graphql-core parses, in order."""
    seen: list[str] = []
    original = Parser.parse_document

    def spy(self: Parser) -> Any:
        seen.append(self._lexer.source.body)  # pyright: ignore[reportPrivateUsage]
        return original(self)

    monkeypatch.setattr(Parser, "parse_document", spy)
    return seen
