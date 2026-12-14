"""The driver registry: which factory builds the driver for a provider's `driver` name."""

import importlib.metadata

from bast.ai.driver import DriverFactory
from bast.errors import ConfigurationError

ENTRY_POINT_GROUP = "bast.ai.drivers"
_BUILT_IN = ("fake", "anthropic", "openai")


def _missing_extra(name: str) -> ConfigurationError:
    return ConfigurationError(f"The {name!r} driver needs its extra: pip install 'Bast[{name}]'")


def _extra_hint(name: str, exc: ModuleNotFoundError) -> ConfigurationError | None:
    """The install hint only when the driver module or its SDK is what is missing; anything else is the
    real error, which the caller re-raises as it was."""
    missing = exc.name or ""
    if missing in (f"bast.ai.drivers.{name}", name) or missing.startswith(f"{name}."):
        return _missing_extra(name)
    return None


def driver_for(name: str) -> DriverFactory:
    """The factory for driver `name`; ConfigurationError (naming it) when there is none.

    Built-in drivers load on first use, so an app pays only for the SDK it uses. Entry points never
    shadow a built-in.
    """
    if name == "fake":
        from bast.ai.drivers.fake import fake_factory

        return fake_factory
    if name == "anthropic":
        try:
            from bast.ai.drivers import anthropic  # pyright: ignore[reportMissingImports,reportAttributeAccessIssue,reportUnknownVariableType]
        except ModuleNotFoundError as exc:
            hint = _extra_hint(name, exc)
            if hint is None:
                raise
            raise hint from exc
        return anthropic.factory  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
    if name == "openai":
        try:
            from bast.ai.drivers import openai  # pyright: ignore[reportMissingImports,reportAttributeAccessIssue,reportUnknownVariableType]
        except ModuleNotFoundError as exc:
            hint = _extra_hint(name, exc)
            if hint is None:
                raise
            raise hint from exc
        return openai.factory  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
    entry_points = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    for entry_point in entry_points:
        if entry_point.name == name:
            return entry_point.load()
    available = sorted({*_BUILT_IN, *(e.name for e in entry_points)})
    raise ConfigurationError(f"Unknown AI driver {name!r} (available: {', '.join(available)})")
