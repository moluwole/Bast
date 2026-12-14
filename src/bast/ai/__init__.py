"""Bast AI: models behind one interface. Nothing here imports the data layer, a door, or a provider SDK outside its driver."""

from bast.ai.calling import embed, extract, generate
from bast.ai.state import AiRuntime
from bast.ai.usage_store import UsageSummary, summary
from bast.errors import ConfigurationError
from bast.hooks import get_hooks

__all__ = ["AiRuntime", "UsageSummary", "embed", "extract", "generate", "runtime", "usage"]


def runtime() -> AiRuntime:
    """The installed AI runtime; ConfigurationError when the `ai` feature is off."""
    ai = get_hooks().ai
    if ai is None:
        raise ConfigurationError("the ai feature is off: add it to features in config/app.py")
    return ai


async def usage(month: str | None = None) -> UsageSummary:
    """The current organization's AI spending for `month` (`"YYYY-MM"`, UTC; default: this month) and its monthly
    limit (None: no limit), for an app's own billing page. Bast serves no endpoint for it.

    With no organization in the context, the total and limit are those of the calls made with no organization,
    not of the whole app: each organization has its own month and limit (`AI_USAGE_LIMIT` is every one's
    default)."""
    return await summary(runtime().usage, month)
