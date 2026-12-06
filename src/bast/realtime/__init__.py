"""The `realtime` feature: a WebSocket door at `PATH` through the same pipeline as REST, and server push to
channels. See `docs/features/realtime.md`."""

from typing import Final

PATH: Final = "/realtime"
"""Where the WebSocket door is served."""

__all__ = ["PATH"]
