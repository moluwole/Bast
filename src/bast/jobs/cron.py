"""Cron expressions: when a schedule entry is due.

    Cron.parse("*/15 6-18 * * mon-fri")     # every 15 minutes, 06:00-18:45, Monday to Friday
    weekly("mon", "07:00")                  # "0 7 * * 1"

Five fields: minute (0-59), hour (0-23), day of month (1-31), month (1-12 or jan-dec) and day of
week (0-7 or sun-sat; 0 and 7 are both Sunday). Each field is `*`, a number, a range `a-b`, a step
`*/s` or `a-b/s`, or a comma list of those. When both day of month and day of week are restricted
(neither starts with `*`), a day matches if either does, as in classic cron.

Fire times are worked out minute by minute in the local time of a zone. A local minute that does not
exist (the hour clocks skip forward over) never fires. A local minute that happens twice (clocks going
back) fires once, at its first occurrence, when the hour field is fixed ("30 1 * * *": a daily job
must not run twice); when the hour field starts with `*` ("0 * * * *", "*/5 * * * *") both occurrences
fire, so an hourly or every-few-minutes schedule has no gap. Only the standard library is used.
"""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final
from zoneinfo import ZoneInfo

_MINUTE: Final = timedelta(minutes=1)
_SEARCH_DAYS: Final = 366
_MONTHS: Final = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_WEEKDAYS: Final = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_TIME: Final = re.compile(r"(\d{2}):(\d{2})")
_LONGEST: Final = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
"""The most days each month has (February 29, in a leap year)."""


def _value(text: str, names: tuple[str, ...], offset: int) -> int:
    if text in names:
        return names.index(text) + offset
    if text.isascii() and text.isdigit():
        return int(text)
    raise ValueError(f"{text!r} is not a number or name")


def _parse_field(
    text: str, field: str, low: int, high: int, names: tuple[str, ...] = (), offset: int = 0
) -> frozenset[int]:
    values: set[int] = set()
    try:
        for part in text.lower().split(","):
            span, _, step_text = part.partition("/")
            if "/" in part:
                step = _value(step_text, (), 0)
                if step < 1:
                    raise ValueError("a step must be at least 1")
            else:
                step = 1
            if span == "*":
                first, last = low, high
            elif "-" in span:
                start_text, _, end_text = span.partition("-")
                first, last = _value(start_text, names, offset), _value(end_text, names, offset)
                if first > last:
                    raise ValueError(f"the range {span!r} runs backwards")
            else:
                if "/" in part and not span.startswith("*"):
                    raise ValueError(f"a step needs a range or '*', not {span!r}")
                first = _value(span, names, offset)
                last = first
            if first < low or last > high:
                raise ValueError(f"{span!r} is outside {low}-{high}")
            values.update(range(first, last + 1, step))
    except ValueError as error:
        raise ValueError(f"invalid {field} field {text!r}: {error}") from None
    return frozenset(values)


@dataclass(frozen=True, slots=True)
class Cron:
    """A parsed cron expression. `matches` compares a moment's fields as given, with no time zone
    conversion; `fires_between` and `next_fire` apply a zone."""

    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 is Sunday
    any_day: bool  # the day-of-month field starts with "*"
    any_weekday: bool  # the day-of-week field starts with "*"
    fixed_hour: bool  # the hour field does not start with "*": a repeated local minute fires once

    @classmethod
    def parse(cls, expression: str) -> "Cron":
        fields = expression.split()
        if len(fields) != 5:
            raise ValueError(f"a cron expression has 5 fields, got {len(fields)}: {expression!r}")
        minute, hour, day, month, weekday = fields
        return cls(
            expression=" ".join(fields),
            minutes=_parse_field(minute, "minute", 0, 59),
            hours=_parse_field(hour, "hour", 0, 23),
            days=_parse_field(day, "day of month", 1, 31),
            months=_parse_field(month, "month", 1, 12, _MONTHS, 1),
            weekdays=frozenset(v % 7 for v in _parse_field(weekday, "day of week", 0, 7, _WEEKDAYS, 0)),
            any_day=day.startswith("*"),
            any_weekday=weekday.startswith("*"),
            fixed_hour=not hour.startswith("*"),
        )

    @property
    def can_fire(self) -> bool:
        """Whether some date matches: False for a day of month that no month it names has, such as
        "0 0 30 2 *". When day of month and day of week combine with "and" (either starts with `*`),
        a date some month has is enough, since every date falls on every weekday within 28 years; a
        leap day can fire. When both are restricted they combine with "or", and the weekday side
        always matches some date."""
        if not (self.any_day or self.any_weekday):
            return True
        return any(day <= _LONGEST[month - 1] for month in self.months for day in self.days)

    def day_matches(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        by_day = day.day in self.days
        by_weekday = (day.weekday() + 1) % 7 in self.weekdays
        if self.any_day or self.any_weekday:
            return by_day and by_weekday
        return by_day or by_weekday

    def matches(self, moment: datetime) -> bool:
        return moment.minute in self.minutes and moment.hour in self.hours and self.day_matches(moment.date())


def _fires_at(cron: Cron, zone: ZoneInfo, moment: datetime) -> bool:
    """Whether the UTC minute `moment` is a fire time in `zone`. A minute that exists locally maps
    from exactly one UTC minute; a repeated one (`fold=1` on its second pass) is skipped only when
    the cron's hour is fixed."""
    local = moment.astimezone(zone)
    return (local.fold == 0 or not cron.fixed_hour) and cron.matches(local)


def _first_minute_after(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(second=0, microsecond=0) + _MINUTE


def fires_between(cron: Cron, zone: ZoneInfo, start: datetime, end: datetime) -> list[datetime]:
    """The fire times in `(start, end]`, as UTC-aware datetimes."""
    fires: list[datetime] = []
    moment = _first_minute_after(start)
    while moment <= end:
        if _fires_at(cron, zone, moment):
            fires.append(moment)
        moment += _MINUTE
    return fires


def next_fire(cron: Cron, zone: ZoneInfo, after: datetime) -> datetime | None:
    """The first fire time strictly after `after` (UTC-aware in and out), looking at most 366 days
    ahead; None when there is none (for example "0 0 30 2 *"). Days whose day, month and weekday
    cannot match are skipped without scanning their minutes."""
    first = _first_minute_after(after)
    limit = after.astimezone(UTC) + timedelta(days=_SEARCH_DAYS)
    day = first.astimezone(zone).date()
    for _ in range(_SEARCH_DAYS + 2):
        if cron.day_matches(day):
            moment = max(first, datetime.combine(day, datetime.min.time(), tzinfo=zone).astimezone(UTC))
            day_end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=zone).astimezone(UTC)
            while moment < day_end and moment <= limit:
                if _fires_at(cron, zone, moment):
                    return moment
                moment += _MINUTE
        day += timedelta(days=1)
        if datetime.combine(day, datetime.min.time(), tzinfo=zone) > limit:
            break
    return None


def _clock(at: str) -> tuple[int, int]:
    found = _TIME.fullmatch(at)
    if found is None or int(found[1]) > 23 or int(found[2]) > 59:
        raise ValueError(f"time must be HH:MM between 00:00 and 23:59, got {at!r}")
    return int(found[1]), int(found[2])


def every_minutes(n: int) -> str:
    """A schedule that fires every `n` minutes, on the hour and after it (`n` must divide 60)."""
    if n < 1 or 60 % n:
        raise ValueError(f"n must divide 60, got {n}")
    return f"*/{n} * * * *"


def hourly(minute: int = 0) -> str:
    """A schedule that fires once an hour, at `minute` past (0-59)."""
    if not 0 <= minute <= 59:
        raise ValueError(f"minute must be 0-59, got {minute}")
    return f"{minute} * * * *"


def daily(at: str = "00:00") -> str:
    """A schedule that fires once a day, at `at` ("HH:MM", 24-hour)."""
    hour, minute = _clock(at)
    return f"{minute} {hour} * * *"


def weekly(day: str, at: str = "00:00") -> str:
    """A schedule that fires once a week, on `day` ("mon" to "sun") at `at` ("HH:MM")."""
    if day not in _WEEKDAYS:
        raise ValueError(f"day must be one of mon, tue, wed, thu, fri, sat, sun, got {day!r}")
    hour, minute = _clock(at)
    return f"{minute} {hour} * * {_WEEKDAYS.index(day)}"


def monthly(day: int = 1, at: str = "00:00") -> str:
    """A schedule that fires once a month, on day `day` (1-31) at `at` ("HH:MM")."""
    if not 1 <= day <= 31:
        raise ValueError(f"day must be 1-31, got {day}")
    hour, minute = _clock(at)
    return f"{minute} {hour} {day} * *"
