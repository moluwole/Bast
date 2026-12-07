"""Cron expressions: parsing, matching a moment, and the fire times in a window or after a moment,
in a time zone, with daylight saving handled the way cron users expect (a local minute that does
not exist never fires; a repeated one fires once, at its first occurrence, unless the hour field
starts with `*`, as in `hourly` or `*/15 * * * *`, when both occurrences fire)."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from bast.jobs.cron import Cron, daily, every_minutes, fires_between, hourly, monthly, next_fire, weekly

LONDON = ZoneInfo("Europe/London")


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def test_parse_fields() -> None:
    cron = Cron.parse("*/15 6-18 * jan,jul mon-fri")
    assert cron.expression == "*/15 6-18 * jan,jul mon-fri"
    assert cron.matches(datetime(2027, 1, 4, 6, 45))  # a Monday in January
    assert not cron.matches(datetime(2027, 1, 4, 6, 40))  # not on a quarter hour
    assert not cron.matches(datetime(2027, 1, 4, 19, 0))  # after 18:xx
    assert not cron.matches(datetime(2027, 2, 1, 6, 0))  # February
    assert not cron.matches(datetime(2027, 1, 3, 6, 0))  # a Sunday

    monday_seven = Cron.parse("0 7 * * 1")
    assert monday_seven.matches(datetime(2027, 1, 4, 7, 0))
    assert not monday_seven.matches(datetime(2027, 1, 4, 7, 1))
    assert not monday_seven.matches(datetime(2027, 1, 5, 7, 0))  # Tuesday


def test_sunday_is_0_and_7() -> None:
    sunday = datetime(2027, 1, 3, 0, 0)
    assert Cron.parse("0 0 * * 0").matches(sunday)
    assert Cron.parse("0 0 * * 7").matches(sunday)
    assert Cron.parse("0 0 * * sun").matches(sunday)
    assert not Cron.parse("0 0 * * 7").matches(datetime(2027, 1, 4, 0, 0))


def test_day_of_month_or_day_of_week() -> None:
    cron = Cron.parse("0 0 1 * mon")
    assert cron.matches(datetime(2027, 1, 1, 0, 0))  # the 1st, a Friday
    assert cron.matches(datetime(2027, 1, 11, 0, 0))  # a Monday, not the 1st
    assert not cron.matches(datetime(2027, 1, 12, 0, 0))  # neither
    assert not Cron.parse("0 0 1 * *").matches(datetime(2027, 1, 11, 0, 0))  # one restricted: plain match


@pytest.mark.parametrize(
    ("expression", "field"),
    [
        ("", "5 fields"),
        ("* * * *", "5 fields"),
        ("60 * * * *", "minute"),
        ("* 24 * * *", "hour"),
        ("*/0 * * * *", "minute"),
        ("5-1 * * * *", "minute"),
        ("x * * * *", "minute"),
        ("* * 0 * *", "day of month"),
        ("* * * 13 *", "month"),
        ("* * * * 8", "day of week"),
        ("* * * * funday", "day of week"),
    ],
)
def test_invalid_expressions(expression: str, field: str) -> None:
    with pytest.raises(ValueError, match=field):
        Cron.parse(expression)


def test_helpers() -> None:
    assert daily("06:00") == "0 6 * * *"
    assert daily() == "0 0 * * *"
    assert weekly("mon", "07:00") == "0 7 * * 1"
    assert weekly("sun") == "0 0 * * 0"
    assert hourly(15) == "15 * * * *"
    assert hourly() == "0 * * * *"
    assert every_minutes(5) == "*/5 * * * *"
    assert monthly(1, "08:30") == "30 8 1 * *"
    for expression in (daily("06:00"), weekly("fri", "17:30"), hourly(15), every_minutes(5), monthly(31)):
        Cron.parse(expression)


def test_helper_errors() -> None:
    for call in (
        lambda: daily("25:00"),
        lambda: daily("6"),
        lambda: daily("06:60"),
        lambda: weekly("funday"),
        lambda: every_minutes(7),
        lambda: every_minutes(0),
        lambda: monthly(32),
        lambda: monthly(0),
        lambda: hourly(60),
    ):
        with pytest.raises(ValueError):
            call()


def test_fires_between_utc() -> None:
    cron = Cron.parse("*/15 * * * *")
    assert fires_between(cron, ZoneInfo("UTC"), utc(2027, 1, 4, 10), utc(2027, 1, 4, 11)) == [
        utc(2027, 1, 4, 10, 15),
        utc(2027, 1, 4, 10, 30),
        utc(2027, 1, 4, 10, 45),
        utc(2027, 1, 4, 11, 0),
    ]  # the start is excluded, the end included


def test_fires_between_uses_the_local_zone() -> None:
    # 07:00 in London in July is 06:00 UTC.
    fires = fires_between(Cron.parse("0 7 * * *"), LONDON, utc(2027, 7, 1), utc(2027, 7, 3))
    assert fires == [utc(2027, 7, 1, 6), utc(2027, 7, 2, 6)]


def test_dst_skipped_hour_does_not_fire() -> None:
    # Clocks go forward at 01:00 on 2027-03-28: local 01:30 does not exist.
    assert fires_between(Cron.parse("30 1 * * *"), LONDON, utc(2027, 3, 28), utc(2027, 3, 29)) == []


def test_dst_repeated_hour_fires_once() -> None:
    # Clocks go back at 02:00 BST on 2027-10-31: local 01:30 happens twice.
    fires = fires_between(Cron.parse("30 1 * * *"), LONDON, utc(2027, 10, 31), utc(2027, 11, 1))
    assert fires == [utc(2027, 10, 31, 0, 30)]


def test_dst_repeated_hour_hourly_fires_both() -> None:
    # The hour field is `*`, so both passes through local 01:00 fire: 01:00 BST (00:00 UTC, the excluded
    # start) and 01:00 GMT (01:00 UTC) are separate hours.
    fires = fires_between(Cron.parse("0 * * * *"), LONDON, utc(2027, 10, 31, 0), utc(2027, 10, 31, 3))
    assert fires == [utc(2027, 10, 31, 1), utc(2027, 10, 31, 2), utc(2027, 10, 31, 3)]


def test_dst_repeated_hour_every_minutes_no_gap() -> None:
    fires = fires_between(Cron.parse("*/5 * * * *"), LONDON, utc(2027, 10, 31, 0, 50), utc(2027, 10, 31, 2, 5))
    assert len(fires) == 15
    assert fires == [utc(2027, 10, 31, 0, 55) + timedelta(minutes=5 * i) for i in range(15)]


def test_next_fire() -> None:
    wednesday = utc(2027, 1, 6, 12, 0)
    assert next_fire(Cron.parse("0 7 * * 1"), ZoneInfo("UTC"), wednesday) == utc(2027, 1, 11, 7)
    assert next_fire(Cron.parse("0 0 30 2 *"), ZoneInfo("UTC"), wednesday) is None
    # Strictly after: a moment that is itself a fire time is not returned.
    assert next_fire(Cron.parse("0 7 * * 1"), ZoneInfo("UTC"), utc(2027, 1, 11, 7)) == utc(2027, 1, 18, 7)
    # Seconds in `after` do not make the same minute fire again.
    assert next_fire(Cron.parse("* * * * *"), ZoneInfo("UTC"), datetime(2027, 1, 6, 12, 0, 30, tzinfo=UTC)) == utc(
        2027, 1, 6, 12, 1
    )


def test_next_fire_dst_in_london() -> None:
    cron = Cron.parse("30 1 * * *")
    # The skipped 01:30 on 2027-03-28 is passed over: the next fire is the following day (00:30 UTC, BST).
    assert next_fire(cron, LONDON, utc(2027, 3, 27, 2, 0)) == utc(2027, 3, 29, 0, 30)
    # The repeated 01:30 on 2027-10-31 fires at its first occurrence only, then the next day at 01:30 GMT.
    assert next_fire(cron, LONDON, utc(2027, 10, 30, 12, 0)) == utc(2027, 10, 31, 0, 30)
    assert next_fire(cron, LONDON, utc(2027, 10, 31, 0, 30)) == utc(2027, 11, 1, 1, 30)
    # An hour field of `*` fires on both passes through the repeated hour.
    assert next_fire(Cron.parse("0 * * * *"), LONDON, utc(2027, 10, 31, 0)) == utc(2027, 10, 31, 1)


@pytest.mark.parametrize(
    "expression",
    [
        "0 0 30 2 *",  # February 30
        "0 0 30,31 feb *",
        "0 0 31 2,4,6,9,11 *",  # the months with 30 days or fewer
        "0 0 31 4 */2",  # a weekday restricted with "*": day and weekday must both match
    ],
)
def test_a_cron_whose_day_no_month_has_can_never_fire(expression: str) -> None:
    assert not Cron.parse(expression).can_fire


@pytest.mark.parametrize(
    "expression",
    [
        "* * * * *",
        "0 0 29 2 *",  # a leap day: every four years
        "0 0 31 1-12 *",
        "0 0 */15 2 *",  # 1, 16 and 31: February has the first two
        "0 0 30 2 1",  # day and weekday both restricted: either matches, so every Monday in February
        "0 0 31 4,5 *",
    ],
)
def test_a_cron_with_a_day_some_month_has_can_fire(expression: str) -> None:
    assert Cron.parse(expression).can_fire
