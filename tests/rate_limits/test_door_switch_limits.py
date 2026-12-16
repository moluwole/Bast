"""A rate limit that counts only on doors the app turned off (`Bast(doors=...)`) could never count: refused at start-up."""

from collections.abc import Iterable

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


def _app(doors: Iterable[str] | None = None, features: tuple[str, ...] = ("rate_limits",)) -> Bast:
    return Bast(features=features, settings=Settings(**SETTINGS), doors=doors)


def test_limit_on_a_turned_off_door_is_refused(fresh_process: None) -> None:
    _define_quote(RateLimit("2/minute", by="ip", doors=("rest",)))
    with pytest.raises(ConfigurationError, match=r"Rate limit on 'quote' counts only on doors \('rest',\), and this app serves none"):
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
