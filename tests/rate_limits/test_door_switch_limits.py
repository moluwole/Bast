"""A rate limit that counts only on doors the app turned off (`Bast(doors=...)`) could never count: refused at start-up."""

from collections.abc import Sequence

import pytest

from bast import Action, Bast, Context, RateLimit, Settings
from bast.errors import ConfigurationError

SETTINGS = {"rate_limit_store": "memory"}


def _define_quote(*limits: RateLimit) -> None:
    class Quote(Action):
        """Answer."""

        policy = "public"
        mutates = False
        rate_limits = limits

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    del Quote


def _app(doors: Sequence[str] | None = None, features: tuple[str, ...] = ("rate_limits",)) -> Bast:
    return Bast(features=features, settings=Settings(rate_limit_store="memory"), doors=doors)


def test_limit_on_a_turned_off_door_is_refused(fresh_process: None) -> None:
    _define_quote(RateLimit("2/minute", by="ip", doors=("rest",)))
    with pytest.raises(
        ConfigurationError,
        match=(
            r"Rate limit on 'quote' counts on doors \('rest',\), none of which this app serves \(doors=\('graphql',\)\): "
            r"add one of the doors it serves \('graphql'\) to the limit, or leave doors out"
        ),
    ):
        _app(["graphql"])


def test_same_limit_with_default_doors_builds(fresh_process: None) -> None:
    _define_quote(RateLimit("2/minute", by="ip", doors=("rest",)))
    _app()


def test_limit_on_both_action_doors_builds_with_one_off(fresh_process: None) -> None:
    _define_quote(RateLimit("2/minute", by="ip", doors=("rest", "graphql")))
    _app(["graphql"])


def test_websocket_limit_without_realtime_builds_with_default_doors(fresh_process: None) -> None:
    _define_quote(RateLimit("2/minute", by="ip", doors=("websocket",)))
    _app()


def test_no_rate_limit_door_served_builds_with_the_built_in_limits(settings: Settings, fresh_process: None) -> None:
    configured = settings.model_copy(update=SETTINGS)
    Bast(features=("database", "auth", "rate_limits"), settings=configured, doors=[])


def test_graphql_limit_with_graphql_off_is_refused(fresh_process: None) -> None:
    _define_quote(RateLimit("2/minute", by="ip", doors=("graphql",)))
    with pytest.raises(ConfigurationError, match=r"counts on doors \('graphql',\), none of which this app serves \(doors=\('rest',\)\)"):
        _app(["rest"])


def test_rest_and_tool_limit_builds_with_mcp_on_and_rest_off(fresh_process: None) -> None:
    _define_quote(RateLimit("2/minute", by="ip", doors=("rest", "tool")))
    _app(["graphql"], features=("mcp", "rate_limits"))


def test_rest_and_tool_limit_without_mcp_and_rest_off_is_refused(fresh_process: None) -> None:
    _define_quote(RateLimit("2/minute", by="ip", doors=("rest", "tool")))
    with pytest.raises(ConfigurationError, match=r"counts on doors \('rest', 'tool'\), none of which this app serves"):
        _app(["graphql"])
