"""What the `ai` feature installs: the named models, the drivers behind them and the usage store."""

from collections.abc import Mapping
from dataclasses import dataclass, field

from bast.ai.config import AiConfig, NamedModel, under_counts
from bast.ai.driver import Capabilities, Driver
from bast.ai.usage_store import UsageStore


@dataclass(frozen=True)
class AiRuntime:
    """What the `ai` feature installed at startup, from `bast.ai.runtime()`: the checked `config/ai.py` (its
    providers and named models), one driver per provider, and the usage store the features chose."""

    config: AiConfig
    drivers: Mapping[str, Driver]
    """Keyed by provider name."""
    usage: UsageStore
    model_capabilities: Mapping[str, Capabilities | None] = field(default_factory=lambda: dict[str, Capabilities | None]())
    """Each named model's capabilities, as its driver's `check_model` answered at startup (None or absent: the
    driver's own), keyed by model name."""
    backoff: bool = True
    """Wait the backoff between a failed attempt and its retry; False (`fake_ai(app, no_backoff=True)`, for tests)
    retries at once. A provider's own `retry_after` is waited either way."""

    def capabilities(self, named: NamedModel) -> Capabilities:
        """What `named`'s driver can do for it: the model's own capabilities, else the driver's."""
        return self.model_capabilities.get(named.name) or self.drivers[named.provider].capabilities

    def unpriced(self, named: NamedModel) -> str | None:
        """Why `named`'s calls would under-count against a limit (no price, or no cache price while its driver
        reports cache tokens); None when it is fully priced for what its driver reports."""
        return under_counts(named, self.capabilities(named))
