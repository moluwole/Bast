"""A small app (`mcp`) whose actions return the problems `bast.validation` finds as `UserError`s, so every door can
be compared (tests/test_validation_doors.py).

- `check_name` takes a `name` and runs `clean_text` on it;
- `check_phone` takes a `phone_number` and runs `clean_phone_number` on it.
"""

from pydantic import BaseModel

from bast import Action, Context, UserError, user_errors
from bast.validation import clean_phone_number, clean_text


class Checked(BaseModel):
    """The cleaned value, and the problems that stopped it."""

    value: str
    errors: list[UserError]


class CheckName(Action):
    """Clean a name: at most 10 characters."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, name: str) -> Checked:
        text, problems = clean_text(name, field="name", label="a name", max_length=10)
        return Checked(value=text, errors=user_errors(problems))


class CheckPhone(Action):
    """Clean a phone number."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, phone_number: str) -> Checked:
        number, problems = clean_phone_number(phone_number)
        return Checked(value=number, errors=user_errors(problems))
