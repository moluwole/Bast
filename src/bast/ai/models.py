"""The `ai` feature's tables, with `database` on: usage records, each month's running total, and per-organization
limits.

None is served on any door (no `Meta.expose`, no tools): `set_ai_limit` is the only way in, and the totals are
read through `ai.usage()`. All are global (the usage store writes and reads them across organizations itself).
Money is integer millionths (`bast.ai.usage_store.to_micros`): Bast's `Decimal` columns keep 2 places.
"""

from typing import ClassVar, Literal

from bast.models import Model, field


class AiUsage(Model):
    """One model call attempt that reached a provider: counts, never content."""

    organization_id: int | None
    month: str = field(max_length=7)
    """The UTC calendar month the record was written in, `"YYYY-MM"`."""
    record_id: str = field(max_length=32, unique=True)
    """Made by the usage store before the first write (a uuid4, in hex): a retry of a write that in fact landed
    finds it and does not count the record twice."""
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
        # the history's reads: a month's rows (retention, `reconcile_totals`), and one organization's in it
        (("month", "organization_id"), None),
    )

    class Meta:
        table = "bast_ai_usage"
        global_model = True
        requires = ("ai", "database")


class AiLimit(Model):
    """An organization's monthly limit, overriding `AI_USAGE_LIMIT`. A None limit means the default; 0 means no
    limit."""

    organization_id: int = field(unique=True)
    """The organization's id; `NO_ORGANIZATION` (0, which no id is) for the limit of the calls made with no
    organization, as in `AiTotal`: a NULL key would let many such rows in, since NULL never equals NULL in a
    unique key (ticket 17tnw2btr1c)."""
    limit_micros: int | None

    class Meta:
        table = "bast_ai_limits"
        global_model = True
        requires = ("ai", "database")


class AiTotal(Model):
    """An organization's running total for one month, in millionths: what the limit check and `ai.usage()` read.

    Added to in the transaction that writes each priced usage record (`bast.ai.usage_store.DatabaseUsage`), so
    a record and its cost land together or not at all. One row per organization and month, kept by a unique
    key over both. Bast's model layer has no atomic `UPDATE ... SET total = total + n`, so an increment
    replaces the row instead: it deletes the row it read, then inserts the new total under the same key. Once
    a month has a row, every committed state has one, so an increment that read a row another has replaced
    since conflicts on the key at its insert (its delete found nothing), and its transaction is tried again
    with the new total: no cost is lost, through the public model API alone (optimistic concurrency). The usage
    rows are the history: `bast.ai.usage_store.reconcile_totals` recomputes a month's totals from them."""

    organization_id: int
    """The organization's id; `NO_ORGANIZATION` (0, which no id is) for the calls made with no organization: a
    NULL would not be one key on every database."""
    month: str = field(max_length=7)
    """The UTC calendar month, `"YYYY-MM"`."""
    total_micros: int

    _bast_unique_together: ClassVar[tuple[tuple[str, ...], ...]] = (("organization_id", "month"),)

    class Meta:
        table = "bast_ai_totals"
        global_model = True
        requires = ("ai", "database")
