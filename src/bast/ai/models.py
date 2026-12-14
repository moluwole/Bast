"""The `ai` feature's tables, with `database` on: usage records and per-organization limits.

Neither is served on any door (no `Meta.expose`, no tools): `set_ai_limit` is the only way in, and the records
are read through `ai.usage()`. Both are global (the usage store writes and reads them across organizations
itself). Money is integer millionths (`bast.ai.usage_store.to_micros`): Bast's `Decimal` columns keep 2 places.
"""

from typing import ClassVar, Literal

from bast.models import Model, field


class AiUsage(Model):
    """One model call attempt that reached a provider: counts, never content."""

    organization_id: int | None
    month: str = field(max_length=7)
    """The UTC calendar month the record was written in, `"YYYY-MM"`."""
    actor_type: str
    actor_id: str | None
    action: str
    via: str
    purpose: str
    named_model: str
    provider: str
    provider_model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    duration_ms: int
    outcome: Literal["succeeded", "failed", "refused", "cancelled"]
    cost_micros: int | None
    """The cost in millionths; None when the model has no price."""
    agent_run_id: int | None
    """Null until agent runs exist."""
    estimated: bool = False
    """The tokens are Bast's conservative estimate: the provider did not say, though it may have billed."""
    refusal_category: str | None = None
    """The provider's classification of a refusal, when it gave one: a category, never content."""

    _bast_indexes: ClassVar[tuple[tuple[tuple[str, ...], str | None], ...]] = (
        # the limit check's sum of one organization's month, read from the index alone once Postgres has vacuumed
        (("organization_id", "month", "cost_micros"), None),
    )

    class Meta:
        table = "bast_ai_usage"
        global_model = True
        requires = ("ai", "database")


class AiLimit(Model):
    """An organization's monthly limit, overriding `AI_USAGE_LIMIT` (`organization_id` None: the app-wide row,
    without `organizations`). A None limit means the default; 0 means no limit."""

    organization_id: int | None = field(unique=True)
    limit_micros: int | None

    class Meta:
        table = "bast_ai_limits"
        global_model = True
        requires = ("ai", "database")
