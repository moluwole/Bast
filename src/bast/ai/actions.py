"""`set_ai_limit`: the one door-facing piece of the `ai` feature's usage (with `database` on).

The app says who may set a limit by registering the policy `ai_limits.set`; until it does, the default denies
everyone, so the action is refused on every door.
"""

from decimal import Decimal
from typing import Any, Final, TypedDict

from bast._context import Actor, Context
from bast.actions import Action
from bast.ai.usage_store import MICROS, from_micros, to_micros, total_key
from bast.errors import FieldError, InvalidInput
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
        raise InvalidInput("The limit must be zero or more", details={"limit": FieldError(code="must_be_non_negative", message="Must be zero or more")})
    if limit > MAX_LIMIT:  # before `quantize`, which a huge value would overflow
        raise InvalidInput(f"The limit may be at most {MAX_LIMIT}", details={"limit": FieldError(code="above_maximum", message=f"At most {MAX_LIMIT}")})
    if limit != limit.quantize(Decimal(1).scaleb(-MICROS)):
        raise InvalidInput(
            f"The limit may have at most {MICROS} decimal places",
            details={"limit": FieldError(code="too_many_decimal_places", message=f"At most {MICROS} decimal places")},
        )
    return to_micros(limit)


class SetAiLimitResult(TypedDict):
    """The limit as it is now, a decimal as text; null when the app's default holds."""

    limit: str | None


class SetAiLimit(Action):
    """Set the current organization's monthly AI usage limit (0: no limit; null: the app's default).

    Run with no organization, it sets the limit of the calls made with no organization only: it is not a cap over
    every organization together (`AI_USAGE_LIMIT` is the default limit of each organization)."""

    policy = POLICY
    mutates = True
    requires = ("ai", "database")

    async def handle(self, ctx: Context, limit: Decimal | None) -> SetAiLimitResult:
        from bast.ai.models import AiLimit

        micros = _checked(limit)
        if micros:  # a positive limit counts cost, which an unpriced model never has
            from bast.ai import runtime

            ai = runtime()
            if any(model.price is None for model in ai.config.models.values()):
                raise InvalidInput(
                    "AI limits need a price on every model", details={"limit": FieldError(code="prices_missing", message="Every model needs a price first")}
                )
            if any(ai.unpriced(model) is not None for model in ai.config.models.values()):
                raise InvalidInput(
                    "AI limits need cache_read and cache_write prices on every model whose driver reports cache tokens",
                    details={"limit": FieldError(code="cache_prices_missing", message="Every model whose driver reports cache tokens needs cache prices first")},
                )
        key = total_key(ctx.organization_id)  # `NO_ORGANIZATION` with none: one row, kept by the unique key
        row = await AiLimit.where(organization_id=key).first()
        if row is not None:
            row.limit_micros = micros
            await row.save()
        else:
            try:
                await AiLimit(organization_id=key, limit_micros=micros).save()
            except InvalidInput as refused:
                if refused.database is None:
                    raise  # not the database's refusal
                # The table's only key that can refuse this row is the unique one: another first limit for this
                # organization committed since the read. It is not retried here, since on MySQL and MariaDB this
                # transaction's reads would still not see that row; the action fails (rolled back) and a second
                # try updates the row.
                raise InvalidInput(
                    "Another limit was set for this organization at the same time: try again",
                    details={"limit": FieldError(code="concurrent_change", message="Set at the same time as another: try again")},
                ) from None
        return {"limit": None if micros is None else format(from_micros(micros).normalize(), "f")}
