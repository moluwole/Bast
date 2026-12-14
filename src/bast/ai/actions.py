"""`set_ai_limit`: the one door-facing piece of the `ai` feature's usage (with `database` on).

The app says who may set a limit by registering the policy `ai_limits.set`; until it does, the default denies
everyone, so the action is refused on every door.
"""

from decimal import Decimal
from typing import Any, Final

from bast._context import Actor, Context
from bast.actions import Action
from bast.ai.usage_store import MICROS, from_micros, to_micros
from bast.errors import InvalidInput
from bast.policies import register_default

POLICY: Final = "ai_limits.set"


def _nobody(actor: Actor, record: Any | None) -> bool:
    return False


register_default(POLICY, _nobody)


def _checked(limit: Decimal | None) -> int | None:
    if limit is None:
        return None
    if not limit.is_finite() or limit < 0:
        raise InvalidInput("The limit must be zero or more", details={"limit": "Must be zero or more"})
    if limit != limit.quantize(Decimal(1).scaleb(-MICROS)):
        raise InvalidInput(
            f"The limit may have at most {MICROS} decimal places",
            details={"limit": f"At most {MICROS} decimal places"},
        )
    return to_micros(limit)


class SetAiLimit(Action):
    """Set the current organization's monthly AI usage limit (0: no limit; null: the app's default)."""

    policy = POLICY
    mutates = True
    requires = ("ai", "database")

    async def handle(self, ctx: Context, limit: Decimal | None) -> dict[str, Any]:
        from bast.ai.models import AiLimit

        micros = _checked(limit)
        row = await AiLimit.where(organization_id=ctx.organization_id).first()
        if row is None:
            row = AiLimit(organization_id=ctx.organization_id, limit_micros=micros)
        else:
            row.limit_micros = micros
        await row.save()
        return {"limit": None if micros is None else format(from_micros(micros).normalize(), "f")}
