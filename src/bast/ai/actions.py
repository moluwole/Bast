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

MAX_LIMIT: Final = Decimal(9_000_000_000_000)
"""The largest limit: in millionths it still fits a BIGINT (9e18 < 2^63)."""


def _nobody(actor: Actor, record: Any | None) -> bool:
    return False


register_default(POLICY, _nobody)


def _checked(limit: Decimal | None) -> int | None:
    if limit is None:
        return None
    if not limit.is_finite() or limit < 0:
        raise InvalidInput("The limit must be zero or more", details={"limit": "Must be zero or more"})
    if limit > MAX_LIMIT:  # before `quantize`, which a huge value would overflow
        raise InvalidInput(f"The limit may be at most {MAX_LIMIT}", details={"limit": f"At most {MAX_LIMIT}"})
    if limit != limit.quantize(Decimal(1).scaleb(-MICROS)):
        raise InvalidInput(
            f"The limit may have at most {MICROS} decimal places",
            details={"limit": f"At most {MICROS} decimal places"},
        )
    return to_micros(limit)


class SetAiLimit(Action):
    """Set the current organization's monthly AI usage limit (0: no limit; null: the app's default).

    Run with no organization, it sets the limit of the calls made with no organization only: it is not a cap over
    every organization together (`AI_USAGE_LIMIT` is the default limit of each organization)."""

    policy = POLICY
    mutates = True
    requires = ("ai", "database")

    async def handle(self, ctx: Context, limit: Decimal | None) -> dict[str, Any]:
        from bast.ai.models import AiLimit

        micros = _checked(limit)
        if micros:  # a positive limit counts cost, which an unpriced model never has
            from bast.ai import runtime

            ai = runtime()
            if any(model.price is None for model in ai.config.models.values()):
                raise InvalidInput(
                    "AI limits need a price on every model", details={"limit": "Every model needs a price first"}
                )
            if any(ai.unpriced(model) is not None for model in ai.config.models.values()):
                raise InvalidInput(
                    "AI limits need cache_read and cache_write prices on every model whose driver reports cache tokens",
                    details={"limit": "Every model whose driver reports cache tokens needs cache prices first"},
                )
        row = await AiLimit.where(organization_id=ctx.organization_id).first()
        if row is None:
            row = AiLimit(organization_id=ctx.organization_id, limit_micros=micros)
        else:
            row.limit_micros = micros
        await row.save()
        return {"limit": None if micros is None else format(from_micros(micros).normalize(), "f")}
