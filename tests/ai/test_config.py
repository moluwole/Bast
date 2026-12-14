"""`env()`, the settings the ai feature reads, and `build_config`: named models and every startup refusal."""

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from bast import Settings
from bast.ai.config import build_config, build_drivers
from bast.errors import ConfigurationError
from bast.settings import env


def provider(**options: Any) -> dict[str, Any]:
    return {"driver": "fake", **options}


def raw(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "providers": {"main": provider()},
        "models": {"default": {"provider": "main", "model": "m-1", "price": {"input": "4.00", "output": "20.00"}}},
    }
    base.update(overrides)
    return base


def test_env_reads_environment_then_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("AI_TEST_ONLY_DOTENV=from-file\nAI_TEST_BOTH=from-file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AI_TEST_BOTH", "from-environment")
    monkeypatch.delenv("AI_TEST_ONLY_DOTENV", raising=False)
    only_dotenv = env("AI_TEST_ONLY_DOTENV")
    assert isinstance(only_dotenv, SecretStr)
    assert only_dotenv.get_secret_value() == "from-file"
    both = env("AI_TEST_BOTH")
    assert both is not None
    assert both.get_secret_value() == "from-environment"


def test_env_empty_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("AI_TEST_EMPTY_FILE=\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AI_TEST_EMPTY_ENV", "")
    monkeypatch.delenv("AI_TEST_EMPTY_FILE", raising=False)
    monkeypatch.delenv("AI_TEST_UNSET", raising=False)
    assert env("AI_TEST_EMPTY_ENV") is None
    assert env("AI_TEST_EMPTY_FILE") is None
    assert env("AI_TEST_UNSET") is None


def test_settings_fields() -> None:
    settings = Settings(ai_model="fast", ai_usage_limit=Decimal("10"))
    assert settings.ai_model == "fast"
    assert settings.ai_usage_limit == Decimal("10")
    assert Settings().ai_model is None
    assert Settings().ai_usage_limit is None


def test_unknown_driver() -> None:
    with pytest.raises(ConfigurationError, match=r"(?i)unknown AI driver 'nope'.*fake"):
        build_drivers(build_config(raw(providers={"main": {"driver": "nope"}}), Settings()))


def test_unset_key() -> None:
    providers = {"anthropic": provider(api_key=env("BAST_TEST_SURELY_UNSET_VARIABLE"), api_key_required=True)}
    models = {"default": {"provider": "anthropic", "model": "m"}}
    with pytest.raises(ConfigurationError, match="provider 'anthropic': api_key is not set"):
        build_drivers(build_config({"providers": providers, "models": models}, Settings()))


def test_a_literal_none_key_is_accepted() -> None:
    drivers, _ = build_drivers(build_config(raw(providers={"main": provider(api_key=None)}), Settings()))
    assert set(drivers) == {"main"}


def test_embeddings_need_a_driver_that_does_them() -> None:
    providers = {"main": provider(capabilities={"embeddings": False})}
    models = {"embed": {"provider": "main", "model": "e", "kind": "embeddings", "dimensions": 8}}
    with pytest.raises(ConfigurationError, match="model 'embed'.*embeddings"):
        build_drivers(build_config(raw(providers=providers, models=models), Settings()))


def test_model_unknown_provider() -> None:
    models = {"default": {"provider": "ghost", "model": "m"}}
    with pytest.raises(ConfigurationError, match="model 'default'.*provider 'ghost'"):
        build_config(raw(models=models), Settings())


def test_embeddings_need_dimensions() -> None:
    models = {"embed": {"provider": "main", "model": "e", "kind": "embeddings"}}
    with pytest.raises(ConfigurationError, match="model 'embed': embeddings models need dimensions"):
        build_config(raw(models=models), Settings())


def test_limit_needs_every_price() -> None:
    models = {"cheap": {"provider": "main", "model": "m"}}
    with pytest.raises(ConfigurationError, match="model 'cheap' needs a price because AI_USAGE_LIMIT is set"):
        build_config(raw(models=models), Settings(ai_usage_limit=Decimal("10")))


def test_a_zero_limit_means_no_limit() -> None:
    models = {"cheap": {"provider": "main", "model": "m"}}
    assert build_config(raw(models=models), Settings(ai_usage_limit=Decimal(0))).models["cheap"].price is None


@pytest.mark.parametrize("price", [{"input": "-1", "output": "1"}, {"input": "abc", "output": "1"}, {"input": "1"}])
def test_bad_price(price: dict[str, Any]) -> None:
    models = {"default": {"provider": "main", "model": "m", "price": price}}
    with pytest.raises(ConfigurationError, match="model 'default'.*price"):
        build_config(raw(models=models), Settings())


def test_prices_are_decimals() -> None:
    models = {
        "default": {
            "provider": "main",
            "model": "m",
            "price": {"input": 0.1, "output": "0.50", "cache_read": "0.01"},
        }
    }
    price = build_config(raw(models=models), Settings()).models["default"].price
    assert price is not None
    assert (price.input, price.output, price.cache_read, price.cache_write) == (
        Decimal("0.1"),
        Decimal("0.50"),
        Decimal("0.01"),
        None,
    )


def test_default_model_from_setting() -> None:
    models = {
        "default": {"provider": "main", "model": "a"},
        "fast": {"provider": "main", "model": "b"},
    }
    assert build_config(raw(models=models), Settings(ai_model="fast")).model(None).name == "fast"
    assert build_config(raw(models=models), Settings()).model(None).name == "default"


def test_no_default_model() -> None:
    models = {"fast": {"provider": "main", "model": "b"}}
    config = build_config(raw(models=models), Settings())
    with pytest.raises(ConfigurationError, match="no default AI model: set AI_MODEL or name one 'default'"):
        config.model(None)


def test_ai_model_naming_no_model_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="AI_MODEL.*'ghost'"):
        build_config(raw(), Settings(ai_model="ghost"))


def test_unknown_named_model() -> None:
    with pytest.raises(ConfigurationError, match="no AI model named 'ghost'"):
        build_config(raw(), Settings()).model("ghost")


def test_per_model_overrides() -> None:
    models = {
        "default": {"provider": "main", "model": "a"},
        "slow": {
            "provider": "main",
            "model": "b",
            "timeout": 5,
            "deadline": 9,
            "retries": 0,
            "max_output": 100,
            "options": {"effort": "low"},
        },
    }
    config = build_config(raw(models=models), Settings())
    default = config.models["default"]
    assert (default.timeout, default.deadline, default.retries, default.max_output) == (60, 180, 2, 16000)
    slow = config.models["slow"]
    assert (slow.timeout, slow.deadline, slow.retries, slow.max_output) == (5, 9, 0, 100)
    assert dict(slow.options) == {"effort": "low"}
    assert slow.kind == "chat"


def test_file_level_defaults() -> None:
    config = build_config(raw(timeout=10, deadline=20, retries=1), Settings())
    model = config.models["default"]
    assert (model.timeout, model.deadline, model.retries) == (10, 20, 1)
