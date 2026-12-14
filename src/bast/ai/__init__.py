"""Bast AI: models behind one interface. Nothing here imports the data layer, a door, or a provider SDK outside its driver."""

from bast.ai.calling import embed, extract, generate
from bast.ai.state import AiRuntime
from bast.ai.usage import UsageSummary, summary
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

    The name is this function's: `bast.ai.usage` the module (the usage store) is reached by importing from it."""
    return await summary(runtime().usage, month)
