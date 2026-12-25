"""A cached typed result gives the same answer on every call, on GraphQL and from code (17tnw2bwg0h): stored only when
its JSON reads back identical to it, else run every time, with one warning saying why."""

import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest

from bast import Settings
from bast._context import system
from bast.actions import registry
from bast.cache import actions as cached_actions
from bast.cache import exact
from bast.hooks import get_hooks
from bast.pipeline import run_action
from bast.testing import TestClient
from tests.apps import cached_rows
from tests.testing.conftest import built_app

APP = "tests.apps.cached_rows"
INEXACT = list(cached_rows.INEXACT)
EXACT = list(cached_rows.EXACT)


@pytest.fixture
async def client(
    tmp_path: Path, settings: Settings, fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[TestClient]:
    monkeypatch.setattr(cached_actions, "_uncacheable_logged", type(getattr(cached_actions, "_uncacheable_logged"))())  # noqa: B009
    with_cache = settings.model_copy(update={"cache_store": "memory"})
    async with built_app(APP, ("database", "cache"), tmp_path, with_cache) as built, TestClient(built) as c:
        yield c


@pytest.fixture
def rows(client: TestClient) -> ModuleType:
    module = sys.modules[APP]
    module.CALLS.clear()
    return module


async def from_code(name: str) -> Any:
    return await run_action(registry[f"show_{name}"], {}, actor=system("test"), organization_id=None, via="internal")


class Slow:
    """A gate that lets each call through after a moment, so identical ones are seen waiting for it."""

    async def wait(self) -> None:
        await asyncio.sleep(0.02)


def entries() -> dict[str, tuple[bytes, Any]]:
    runtime = get_hooks().cache
    assert runtime is not None
    return cast(dict[str, tuple[bytes, Any]], getattr(runtime.stores["memory"], "_entries"))  # noqa: B009


def results() -> dict[str, bytes]:
    return {key: value for key, (value, _) in entries().items() if ":r:" in key}


@pytest.mark.parametrize("name", INEXACT)
async def test_a_row_that_does_not_read_back_is_the_same_on_every_call_from_code(rows: ModuleType, name: str) -> None:
    case = rows.INEXACT[name]
    assert [case.seen(await from_code(name)) for _ in range(3)] == [case.expected] * 3
    assert rows.CALLS[name] == 3
    assert not results()


@pytest.mark.parametrize("name", [*INEXACT, *EXACT])
async def test_every_answer_over_graphql_is_the_first_one(client: TestClient, rows: ModuleType, name: str) -> None:
    first, second = [(await client.call(f"show_{name}", {}, via="graphql")).ok() for _ in range(2)]
    assert second == first
    assert rows.CALLS[name] == (2 if name in INEXACT else 1)


@pytest.mark.parametrize("name", EXACT)
async def test_a_row_that_reads_back_runs_once_from_code(
    rows: ModuleType, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    case = rows.EXACT[name]
    with caplog.at_level(logging.WARNING, logger="bast.cache"):
        assert [case.seen(await from_code(name)) for _ in range(2)] == [case.expected] * 2
    assert rows.CALLS[name] == 1
    assert not caplog.records


@pytest.mark.parametrize("name", [*INEXACT, *EXACT])
async def test_rest_still_caches_every_one(client: TestClient, rows: ModuleType, name: str) -> None:
    first, second = [(await client.call(f"show_{name}", {}, via="rest")).ok() for _ in range(2)]
    assert second == first
    assert rows.CALLS[name] == 1


@pytest.mark.parametrize("name", INEXACT)
async def test_one_warning_says_why_and_never_a_value(
    client: TestClient, rows: ModuleType, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.cache"):
        await client.call(f"show_{name}", {}, via="graphql")
        for _ in range(2):
            await from_code(name)
    (said,) = [record.getMessage() for record in caplog.records if record.name == "bast.cache"]
    assert f"show_{name}" in said and rows.INEXACT[name].names in said
    assert rows.SECRET not in said and rows.CARD not in said and "investigation" not in said


async def test_a_result_json_cannot_hold_is_answered_and_not_stored(
    rows: ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    case = rows.NO_DOOR["not_utf8"]
    with caplog.at_level(logging.WARNING, logger="bast.cache"):
        assert [case.seen(await from_code("not_utf8")) for _ in range(2)] == [case.expected] * 2
    assert rows.CALLS["not_utf8"] == 2 and not results()
    assert [case.names in record.getMessage() for record in caplog.records] == [True]


async def test_a_hidden_key_of_a_generic_typed_dict_never_reaches_the_store(rows: ModuleType) -> None:
    assert [(await from_code("hidden_keys"))["token"] for _ in range(2)] == [rows.SECRET] * 2
    assert rows.CALLS["hidden_keys"] == 2 and not results()


@pytest.mark.parametrize("name", ["tuple_secret", "root_secret", "token_box", "secret_field"])
async def test_no_secret_reaches_the_store(rows: ModuleType, name: str) -> None:
    await from_code(name)
    assert not any(rows.SECRET.encode() in value for value, _ in entries().values())


def test_a_type_that_holds_a_secret_is_not_even_tried(rows: ModuleType) -> None:
    assert cached_actions.form_for(registry["show_root_secret"], None) is None


async def test_an_oversized_result_is_not_compared_first(
    rows: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = get_hooks().cache
    assert runtime is not None
    monkeypatch.setattr(runtime, "max_value_bytes", 1)

    def compared(*_: object) -> None:
        pytest.fail("compared")

    monkeypatch.setattr(exact.ExactReader, "refusal", compared)
    assert [await from_code("card") for _ in range(2)] == [rows.EXACT["card"].expected] * 2
    assert rows.CALLS["card"] == 2 and not results()


@pytest.mark.parametrize("name", ["validator", "excluded", "masked"])
async def test_callers_waiting_on_an_oversized_result_get_the_same_one(
    rows: ModuleType, name: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    runtime = get_hooks().cache
    assert runtime is not None
    monkeypatch.setattr(runtime, "max_value_bytes", 1)
    rows.GATES[name] = Slow()
    case = rows.INEXACT[name]
    with caplog.at_level(logging.WARNING, logger="bast.cache"):
        answers = await asyncio.gather(*(from_code(name) for _ in range(3)))
    assert [case.seen(answer) for answer in answers] == [case.expected] * 3
    assert rows.CALLS[name] == 1
    assert ["CACHE_MAX_VALUE_BYTES" in record.getMessage() for record in caplog.records] == [True]


async def test_an_untyped_result_whose_own_code_fails_on_reading_back_is_answered(rows: ModuleType) -> None:
    def broken(_: object) -> Any:
        raise KeyError("no")

    adapter = cast(Any, type("Adapter", (), {"validate_json": staticmethod(broken)}))
    payload = cached_actions._untyped_payload(adapter, {"tax": Decimal("1E+3")})  # pyright: ignore[reportPrivateUsage]
    assert payload == b'{"tax":"1E+3"}'


async def test_two_identical_calls_of_an_uncacheable_untyped_action_overlap(rows: ModuleType) -> None:
    await from_code("unstorable")
    rows.GATES["unstorable"] = asyncio.Barrier(2)
    answers = await asyncio.gather(from_code("unstorable"), from_code("unstorable"))
    assert [answer["token"].get_secret_value() for answer in answers] == [rows.SECRET] * 2


async def test_two_identical_calls_of_an_uncacheable_action_overlap(rows: ModuleType) -> None:
    await from_code("excluded")
    rows.GATES["excluded"] = asyncio.Barrier(2)  # neither call ends unless both are running
    answers = await asyncio.gather(from_code("excluded"), from_code("excluded"))
    assert [answer[0].restricted for answer in answers] == [True, True]
    assert answers[0] is not answers[1]


async def test_the_doors_decimal_spelling_is_what_an_untyped_hit_gives(client: TestClient, rows: ModuleType) -> None:
    for _ in range(2):
        held = (await client.call("show_decimals", {}, via="graphql")).ok()
        assert held == {"tax": "0.00000000", "big": ["1000"], "plain": "12.50"}
    assert rows.CALLS["decimals"] == 1


async def test_an_entry_stored_before_the_check_is_never_read(rows: ModuleType) -> None:
    await from_code("card")
    ((key, value),) = [(key, value) for key, value in entries().items() if ":r:" in key]
    assert key.endswith(":exact")
    del entries()[key]
    entries()[f"{key.removesuffix('exact')}value"] = value
    await from_code("card")
    assert rows.CALLS["card"] == 2


@pytest.mark.parametrize("keeps_quiet", [False, True])
async def test_when_pydantic_changes_the_app_answers_and_stores_nothing(
    rows: ModuleType, keeps_quiet: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """`_use_prebuilt` is not a promised option: refused, or accepted and ignored, typed results run uncached."""
    real = exact.SchemaValidator

    def changed(schema: Any, config: Any = None, **options: Any) -> Any:
        if options and not keeps_quiet:
            raise TypeError("unexpected keyword argument")
        return real(schema, config)

    monkeypatch.setattr(exact, "SchemaValidator", changed)
    exact.defaults_stay_out.cache_clear()
    try:
        with caplog.at_level(logging.WARNING, logger="bast.cache"):
            assert [await from_code("card") for _ in range(2)] == [rows.EXACT["card"].expected] * 2
    finally:
        exact.defaults_stay_out.cache_clear()
    assert rows.CALLS["card"] == 2 and not results()
    assert len(caplog.records) == 1
