"""The driver registry: which factory builds the driver for a provider's `driver` name."""

import importlib.metadata

from bast.ai.driver import DriverFactory
from bast.errors import ConfigurationError

ENTRY_POINT_GROUP = "bast.ai.drivers"
_BUILT_IN = ("fake", "anthropic", "openai")


def _not_shipped(name: str) -> ConfigurationError:
    return ConfigurationError(
        f"The {name!r} driver is not shipped yet; install a package that provides it under the bast.ai.drivers "
        "entry point."
    )


def _shipping_hint(name: str, exc: ImportError) -> ConfigurationError | None:
    """The hint only when the driver module itself or its SDK is what is missing; anything else is the real
    error, which the caller re-raises as it was."""
    missing = exc.name or ""
    if (
        missing in (ENTRY_POINT_GROUP, f"{ENTRY_POINT_GROUP}.{name}", name)
        or missing.startswith(f"{name}.")
        or getattr(exc, "name_from", None) == name
    ):
        return _not_shipped(name)
    return None


def driver_for(name: str) -> DriverFactory:
    """The factory for driver `name`; ConfigurationError (naming it) when there is none, or when it fails to load.

    Built-in drivers load on first use, so an app pays only for the SDK it uses. Entry points never
    shadow a built-in.
    """
    if name == "fake":
        from bast.ai.drivers.fake import fake_factory

        return fake_factory
    if name == "anthropic":
        try:
            from bast.ai.drivers import anthropic  # pyright: ignore[reportMissingImports,reportAttributeAccessIssue,reportUnknownVariableType]
        except ImportError as exc:
            hint = _shipping_hint(name, exc)
            if hint is None:
                raise
            raise hint from exc
        return anthropic.factory  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
    if name == "openai":
        try:
            from bast.ai.drivers import openai  # pyright: ignore[reportMissingImports,reportAttributeAccessIssue,reportUnknownVariableType]
        except ImportError as exc:
            hint = _shipping_hint(name, exc)
            if hint is None:
                raise
            raise hint from exc
        return openai.factory  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
    entry_points = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    for entry_point in entry_points:
        if entry_point.name == name:
            try:
                return entry_point.load()
            except Exception as exc:
                raise ConfigurationError(
                    f"The {name!r} driver failed to load ({type(exc).__name__}): check the package that provides it"
                ) from exc
    available = sorted({*_BUILT_IN, *(e.name for e in entry_points)})
    raise ConfigurationError(f"Unknown AI driver {name!r} (available: {', '.join(available)})")
