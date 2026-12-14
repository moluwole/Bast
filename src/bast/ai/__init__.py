"""Bast AI: models behind one interface. Nothing here imports the data layer, a door, or a provider SDK outside its driver."""

from bast.ai.calling import embed, extract, generate
from bast.ai.state import AiRuntime
from bast.errors import ConfigurationError
from bast.hooks import get_hooks

__all__ = ["AiRuntime", "embed", "extract", "generate", "runtime"]


def runtime() -> AiRuntime:
    """The installed AI runtime; ConfigurationError when the `ai` feature is off."""
    ai = get_hooks().ai
    if ai is None:
        raise ConfigurationError("the ai feature is off: add it to features in config/app.py")
    return ai
