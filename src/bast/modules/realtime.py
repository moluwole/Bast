"""The `realtime` feature: the WebSocket door (`bast.realtime`) and push to channels, fanned out through Redis
(every process) or memory (this process only)."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast


class RealtimeModule(Module):
    @override
    def drivers(self, settings: Settings) -> tuple[tuple[str, str], ...]:
        return (("redis", "realtime"),) if settings.realtime_broker == "redis" else ()

    @override
    def check(self, settings: Settings) -> None:
        if settings.realtime_broker == "redis" and settings.redis_url is None:
            raise ConfigurationError(
                "'realtime' needs REDIS_URL (or REALTIME_BROKER=memory, one process only): set it in the "
                "environment or .env"
            )

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        pass


MODULE: Final = RealtimeModule(name="realtime", imports=("bast.realtime",), driven_by="REALTIME_BROKER=redis")
