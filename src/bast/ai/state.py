"""What the `ai` feature installs: the named models, the drivers behind them and the usage store."""

from collections.abc import Mapping
from dataclasses import dataclass

from bast.ai.config import AiConfig
from bast.ai.driver import Driver
from bast.ai.usage_store import UsageStore


@dataclass(frozen=True)
class AiRuntime:
    config: AiConfig
    drivers: Mapping[str, Driver]
    """Keyed by provider name."""
    usage: UsageStore
