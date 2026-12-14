"""What the `ai` feature installs: the named models, the drivers behind them and the usage store."""

from collections.abc import Mapping
from dataclasses import dataclass

from bast.ai.config import AiConfig
from bast.ai.driver import Driver
from bast.ai.usage_store import UsageStore


@dataclass(frozen=True)
class AiRuntime:
    """What the `ai` feature installed at startup, from `bast.ai.runtime()`: the checked `config/ai.py` (its
    providers and named models), one driver per provider, and the usage store the features chose."""

    config: AiConfig
    drivers: Mapping[str, Driver]
    """Keyed by provider name."""
    usage: UsageStore
