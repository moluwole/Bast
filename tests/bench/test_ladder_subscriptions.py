"""bench/ladder/subscriptions.py: the rung runs end to end against a local server (5 subscribers, 5 publishes,
no realtime phase) and no socket is closed under it; and its pure parts."""

import pytest

from bench.ladder import subscriptions

pytest.importorskip("granian")
pytest.importorskip("websockets")


@pytest.mark.parametrize(("selection", "callers"), [("flat", 1), ("relation", 2)])
async def test_the_rung_runs_and_loses_no_socket(selection: str, callers: int) -> None:
    async with subscriptions._server(callers) as (url, pid, tokens):  # pyright: ignore[reportPrivateUsage]
        assert len(tokens) == (callers if callers > 1 else 0)
        run = await subscriptions.measure(url, 5, 5, 5, realtime=False, pid=pid, selection=selection, tokens=tokens,
                                          open_loop=True, max_in_flight=2)
    assert run["unexpected_closes"]["graphql"] == 0
    assert run["graphql"]["delivered"] == 25
    assert run["realtime"] is None
    assert [step["in_flight"] for step in run["open_loop"]["steps"]] == [1, 2]
    assert all(step["delivered"] == 25 and "incomplete" not in step for step in run["open_loop"]["steps"])


def test_in_flight_steps_double_up_to_the_maximum() -> None:
    assert subscriptions.in_flight_steps(1) == [1]
    assert subscriptions.in_flight_steps(8) == [1, 2, 4, 8]
    assert subscriptions.in_flight_steps(12) == [1, 2, 4, 8, 12]


def test_saturated_once_two_steps_in_a_row_do_not_rise() -> None:
    assert not subscriptions.saturated([100, 200])
    assert not subscriptions.saturated([100, 200, 400])
    assert not subscriptions.saturated([100, 200, 202, 400])
    assert subscriptions.saturated([100, 200, 202, 204])
    assert subscriptions.saturated([100, 200, 150, 120])
