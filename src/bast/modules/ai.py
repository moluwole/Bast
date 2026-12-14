"""The `ai` feature: named models from `config/ai.py`, each behind a provider's driver. It needs no other
feature, and nothing of it is imported when it is off."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class AiModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.ai.config import build_config, build_drivers
        from bast.ai.state import AiRuntime
        from bast.ai.usage import NoUsage
        from bast.config import load_ai_config

        package = app.config_package
        raw = load_ai_config(package) if package is not None else None
        if raw is None:
            where = f"{(package or 'config').replace('.', '/')}/ai.py"
            raise ConfigurationError(f"'ai' needs {where}: define providers and models there")
        config = build_config(raw, app.settings)
        drivers = build_drivers(config)  # a bad provider stops startup here
        hooks.ai = AiRuntime(config=config, drivers=drivers, usage=NoUsage())

        async def close() -> None:
            for driver in drivers.values():
                await driver.close()

        hooks.shutdown = (*hooks.shutdown, close)


MODULE: Final = AiModule(name="ai", imports=())
