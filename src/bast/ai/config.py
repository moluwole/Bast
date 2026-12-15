"""Reading `config/ai.py`: providers, named models, prices and the default model."""

import inspect
import math
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, Literal, cast

from bast.ai.driver import Capabilities, Driver
from bast.ai.drivers import driver_for
from bast.errors import ConfigurationError
from bast.settings import Settings

DEFAULT_TIMEOUT = 120
DEFAULT_DEADLINE = 180
DEFAULT_RETRIES = 2
DEFAULT_MAX_OUTPUT = 16000

_MODEL_KEYS = (
    "provider", "model", "kind", "price", "dimensions", "max_output", "options", "timeout", "deadline", "retries"
)
_PRICE_KEYS = ("input", "output", "cache_read", "cache_write")


@dataclass(frozen=True)
class Price:
    """Per million tokens, in the app's own currency."""

    input: Decimal
    output: Decimal
    cache_read: Decimal | None = None
    cache_write: Decimal | None = None


@dataclass(frozen=True)
class NamedModel:
    name: str
    provider: str
    model: str
    kind: Literal["chat", "embeddings"]
    price: Price | None
    dimensions: int | None
    max_output: int
    options: Mapping[str, Any]
    timeout: float
    deadline: float
    retries: int


@dataclass(frozen=True)
class Provider:
    name: str
    driver: str
    options: Mapping[str, Any]


@dataclass(frozen=True)
class AiConfig:
    providers: Mapping[str, Provider]
    models: Mapping[str, NamedModel]
    default: str | None

    def model(self, name: str | None) -> NamedModel:
        """The named model `name`, or the default one when `name` is None."""
        if name is None:
            if self.default is None:
                raise ConfigurationError("no default AI model: set AI_MODEL or name one 'default'")
            name = self.default
        found = self.models.get(name)
        if found is None:
            raise ConfigurationError(f"no AI model named {name!r} (defined: {', '.join(self.models) or 'none'})")
        return found


def _number(value: object, what: str, *, integer: bool = False, minimum: float | None = None) -> float:
    """`value` as a finite number: a whole one when `integer`, at least `minimum`, else more than zero."""
    if (
        not isinstance(value, int | float)
        or isinstance(value, bool)
        or not math.isfinite(value)
        or (integer and not isinstance(value, int))
    ):
        raise ConfigurationError(f"{what} must be {'a whole' if integer else 'a'} number, got {value!r}")
    if minimum is not None and value < minimum:
        raise ConfigurationError(f"{what} must be at least {minimum:g}, got {value!r}")
    if minimum is None and value <= 0:
        raise ConfigurationError(f"{what} must be more than 0, got {value!r}")
    return value


def _price(name: str, raw: object, kind: str) -> Price:
    where = f"model {name!r}: price"
    if not isinstance(raw, Mapping):
        raise ConfigurationError(f"{where} must be a dict of input and output per million tokens")
    values = cast("Mapping[str, Any]", raw)
    unknown = sorted(set(values) - set(_PRICE_KEYS))
    if unknown:
        raise ConfigurationError(f"{where}: unknown key {unknown[0]!r} (known: {', '.join(_PRICE_KEYS)})")
    parsed: dict[str, Decimal] = {}
    required = ("input",) if kind == "embeddings" else ("input", "output")
    for key in required:
        if key not in values:
            raise ConfigurationError(f"{where} needs {key}")
    for key, value in values.items():
        if isinstance(value, bool):
            raise ConfigurationError(f"{where} {key} must be a number, got {value!r}")
        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            raise ConfigurationError(f"{where} {key} must be a number, got {value!r}") from None
        if not amount.is_finite() or amount < 0:
            raise ConfigurationError(f"{where} {key} must be zero or more, got {value!r}")
        parsed[key] = amount
    return Price(
        input=parsed["input"],
        output=parsed.get("output", Decimal(0)),
        cache_read=parsed.get("cache_read"),
        cache_write=parsed.get("cache_write"),
    )


def build_config(raw: Mapping[str, Any], settings: Settings) -> AiConfig:
    """The providers and named models of `config/ai.py`'s `raw` values, checked; ConfigurationError, naming the
    provider or model, for what is wrong. Drivers are built (and their options checked) by `build_drivers`."""
    timeout = _number(raw.get("timeout", DEFAULT_TIMEOUT), "timeout")
    deadline = _number(raw.get("deadline", DEFAULT_DEADLINE), "deadline")
    retries = int(_number(raw.get("retries", DEFAULT_RETRIES), "retries", integer=True, minimum=0))

    providers: dict[str, Provider] = {}
    for name, options in cast("Mapping[str, Any]", raw.get("providers") or {}).items():
        if not isinstance(options, Mapping) or not isinstance(cast("Mapping[str, Any]", options).get("driver"), str):
            raise ConfigurationError(f"provider {name!r}: define driver, the name of the AI driver")
        rest = {k: v for k, v in cast("Mapping[str, Any]", options).items() if k != "driver"}
        providers[name] = Provider(name, cast("str", options["driver"]), MappingProxyType(rest))

    limited = settings.ai_usage_limit is not None and settings.ai_usage_limit > 0
    models: dict[str, NamedModel] = {}
    for name, spec in cast("Mapping[str, Any]", raw.get("models") or {}).items():
        if not isinstance(spec, Mapping):
            raise ConfigurationError(f"model {name!r} must be a dict")
        values = cast("Mapping[str, Any]", spec)
        unknown = sorted(set(values) - set(_MODEL_KEYS))
        if unknown:
            raise ConfigurationError(f"model {name!r}: unknown key {unknown[0]!r} (known: {', '.join(_MODEL_KEYS)})")
        provider = values.get("provider")
        if provider not in providers:
            raise ConfigurationError(
                f"model {name!r}: provider {provider!r} is not defined (providers: {', '.join(providers) or 'none'})"
            )
        if not isinstance(values.get("model"), str):
            raise ConfigurationError(f"model {name!r}: define model, the provider's model id")
        kind = values.get("kind", "chat")
        if kind not in ("chat", "embeddings"):
            raise ConfigurationError(f"model {name!r}: kind must be 'chat' or 'embeddings', got {kind!r}")
        dimensions: int | None = None
        if kind == "embeddings":
            if "dimensions" not in values:
                raise ConfigurationError(f"model {name!r}: embeddings models need dimensions")
            dimensions = int(_number(values["dimensions"], f"model {name!r}: dimensions", integer=True, minimum=1))
        elif "dimensions" in values:
            raise ConfigurationError(f"model {name!r}: dimensions is for embeddings models only")
        price = _price(name, values["price"], kind) if values.get("price") is not None else None
        if price is None and limited:
            raise ConfigurationError(f"model {name!r} needs a price because AI_USAGE_LIMIT is set")
        options: object = values.get("options") or {}
        if not isinstance(options, Mapping):
            raise ConfigurationError(f"model {name!r}: options must be a dict")
        model_timeout = _number(values.get("timeout", timeout), f"model {name!r}: timeout")
        model_deadline = _number(values.get("deadline", deadline), f"model {name!r}: deadline")
        if model_timeout > model_deadline:
            raise ConfigurationError(
                f"model {name!r}: timeout ({model_timeout:g} s) is longer than its deadline ({model_deadline:g} s), so "
                "no attempt could run to it: make the timeout at most the deadline"
            )
        models[name] = NamedModel(
            name=name,
            provider=provider,
            model=values["model"],
            kind=kind,
            price=price,
            dimensions=dimensions,
            max_output=int(
                _number(values.get("max_output", DEFAULT_MAX_OUTPUT), f"model {name!r}: max_output", integer=True, minimum=1)
            ),
            options=MappingProxyType(dict(cast("Mapping[str, Any]", options))),
            timeout=model_timeout,
            deadline=model_deadline,
            retries=int(_number(values.get("retries", retries), f"model {name!r}: retries", integer=True, minimum=0)),
        )

    default = settings.ai_model
    if default is not None:
        if default not in models:
            raise ConfigurationError(f"AI_MODEL names {default!r}, which config/ai.py does not define")
    elif "default" in models:
        default = "default"
    return AiConfig(MappingProxyType(providers), MappingProxyType(models), default)


def under_counts(model: NamedModel, capabilities: Capabilities) -> str | None:
    """Why `model`'s calls would count too little against a limit: no price, or no cache prices while its
    driver reports cache tokens (R25). None when it is priced for everything its driver reports."""
    if model.price is None:
        return "has no price"
    if capabilities.cache_tokens and (model.price.cache_read is None or model.price.cache_write is None):
        return "has no cache_read and cache_write prices, and its driver reports cache tokens"
    return None


def build_drivers(
    config: AiConfig, *, limited: bool = False
) -> tuple[dict[str, Driver], dict[str, Capabilities | None]]:
    """One driver per provider, keyed by provider name, and each named model's capabilities as its driver's
    `check_model` answered them (None: the driver's own), keyed by model name. A factory's refusal is raised
    naming the provider, a model option the driver refuses naming the model; a model needing embeddings on a
    driver without them is refused. With `limited` (`AI_USAGE_LIMIT` is set), a model whose driver reports
    cache tokens needs its cache prices."""
    drivers: dict[str, Driver] = {}
    for name, provider in config.providers.items():
        try:
            driver = driver_for(provider.driver)(name, provider.options)
        except ConfigurationError as exc:
            raise ConfigurationError(f"provider '{name}': {exc}") from exc
        if not _has_check_model(driver):
            raise ConfigurationError(
                f"provider '{name}': its driver {provider.driver!r} has no check_model: every driver implements "
                "check_model(model, kind, options), which refuses at startup a model or option the provider does not "
                "know (see Writing a driver in the AI docs)"
            )
        drivers[name] = driver
    capabilities: dict[str, Capabilities | None] = {}
    for model in config.models.values():
        driver = drivers[model.provider]
        try:
            answer = cast(object, driver.check_model(model.model, model.kind, model.options))  # may be anything
        except ConfigurationError as exc:
            raise ConfigurationError(f"model {model.name!r}: {exc}") from exc
        except Exception as exc:  # a package driver's bug: named by type only, as the driver contract asks
            raise ConfigurationError(
                f"model {model.name!r}: provider {model.provider!r}'s driver check_model failed "
                f"({type(exc).__name__}): it raises ConfigurationError for a model it refuses"
            ) from None  # its text may carry the provider's, so not even in the traceback's chain
        if inspect.iscoroutine(answer):
            answer.close()
            raise ConfigurationError(
                f"model {model.name!r}: provider {model.provider!r}'s driver defines check_model with async def: "
                "check_model is synchronous, and answers Capabilities or None"
            )
        if answer is not None and not isinstance(answer, Capabilities):
            raise ConfigurationError(
                f"model {model.name!r}: provider {model.provider!r}'s driver answered check_model with "
                f"{type(answer).__name__}: it answers Capabilities or None"
            )
        capabilities[model.name] = answer
        if model.kind == "embeddings" and not (capabilities[model.name] or driver.capabilities).embeddings:
            raise ConfigurationError(
                f"model {model.name!r}: provider {model.provider!r}'s driver does not do embeddings"
            )
        reason = under_counts(model, capabilities[model.name] or driver.capabilities) if limited else None
        if reason is not None:
            raise ConfigurationError(f"model {model.name!r} {reason}: AI_USAGE_LIMIT is set, so give it those prices")
    return drivers, capabilities


def _has_check_model(driver: Driver) -> bool:
    """Whether `driver` has a `check_model` of its own: present, callable, and not the protocol's `...` body that a
    class subclassing `Driver` inherits (which would check nothing and answer None)."""
    method = getattr(driver, "check_model", None)
    if not callable(method):
        return False
    return getattr(method, "__func__", method) is not Driver.check_model
