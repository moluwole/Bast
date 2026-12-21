"""A small app (`mcp`, `realtime`) for `validation_error.details` on every door (tests/test_validation_details.py).

- `name_tags` takes a `name` (1 to 5 characters) and a list of `tags`, each a `Tag` with a `label` of at least one
  character: Bast's input validation refuses what breaks either;
- `taken` refuses its `name` itself, with a hand-written `InvalidInput`.
"""

from typing import Annotated

from pydantic import BaseModel, Field

from bast import Action, Context
from bast.errors import InvalidInput


class Tag(BaseModel):
    """One tag."""

    label: Annotated[str, Field(min_length=1)]


class NameTags(Action):
    """Echo a name and how many tags it has."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, name: Annotated[str, Field(min_length=1, max_length=5)], tags: list[Tag]) -> int:
        return len(tags)


class Taken(Action):
    """Refuse every name as already taken."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, name: str) -> int:
        raise InvalidInput("That name is taken", details={"name": "Already taken"})
