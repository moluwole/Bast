"""Recurring jobs: the entries of `config/schedule.py`.

    # config/schedule.py
    from bast.jobs import Schedule, daily

    schedule = [
        Schedule("weekly-sales", SendWeeklySales, daily("06:00"), timezone="Europe/London"),
        Schedule("sweep", Sweep, "*/10 * * * *"),
    ]

`check_schedule` validates them when the app is built, so a bad entry stops startup with a message
naming it, never a failure at the first tick. That includes an entry whose inputs carry a secret
(see `bast.jobs.job`) in an app without a usable APP_KEY: it could never be queued.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Final, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ValidationError

from bast.actions import runs_with, spec_for
from bast.errors import ConfigurationError, InvalidInput
from bast.jobs.cron import Cron
from bast.jobs.job import Job, no_key_for, split_inputs
from bast.jobs.sealed import KEY_LABEL
from bast.keys import derived_key

NAME_PATTERN: Final = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")


@dataclass(frozen=True)
class Schedule:
    """One recurring job: `job` is queued with `inputs` whenever `cron` (five fields, or one of the
    helpers `every_minutes`, `hourly`, `daily`, `weekly`, `monthly`) matches in `timezone`, as the
    system actor `schedule:<name>`. `organization` queues it in that organization;
    `per_organization` queues one job in each (both need the `organizations` feature, and not both)."""

    name: str
    job: type[Job]
    cron: str
    inputs: Mapping[str, Any] = field(default_factory=lambda: {})
    timezone: str = "UTC"
    organization: int | None = None
    per_organization: bool = False

    @cached_property
    def parsed(self) -> Cron:
        return Cron.parse(self.cron)

    @cached_property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def actor_name(self) -> str:
        return f"schedule:{self.name}"


def check_schedule(entries: Sequence[Schedule], features: frozenset[str]) -> tuple[Schedule, ...]:
    """The entries, once each is known to be runnable in an app with `features`; otherwise a
    ConfigurationError naming the entry and what is wrong with it."""
    seen: set[str] = set()
    for entry in entries:
        _check_entry(entry, features)
        if entry.name in seen:
            raise _error(entry, "the name is used more than once")
        seen.add(entry.name)
    return tuple(entries)


def _error(entry: Schedule, problem: str) -> ConfigurationError:
    return ConfigurationError(f"config/schedule.py: schedule entry {entry.name!r}: {problem}")


def _check_entry(entry: Schedule, features: frozenset[str]) -> None:
    name = cast(object, entry.name)
    if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
        raise _error(
            entry,
            "name must be lowercase letters, digits, '_', '.' or '-' (at most 64, starting with a letter or digit)",
        )
    _check_types(entry)
    given = cast(object, entry.job)
    if not (isinstance(given, type) and issubclass(given, Job)):
        raise _error(entry, f"job must be a Job class, got {given!r} (which is not a Job)")
    job = given
    try:
        entry.parsed
    except ValueError as exc:
        raise _error(entry, f"cron {entry.cron!r} is not valid: {exc}") from None
    if not entry.parsed.can_fire:
        raise _error(entry, f"cron {entry.cron!r} can never fire: no month it names has that day of the month")
    try:
        entry.zone
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise _error(entry, f"unknown time zone {entry.timezone!r}") from None
    if entry.organization is not None and entry.per_organization:
        raise _error(entry, "set organization or per_organization, not both")
    if (entry.organization is not None or entry.per_organization) and "organizations" not in features:
        which = "per_organization" if entry.per_organization else "organization"
        raise _error(entry, f"{which} needs the 'organizations' feature: add it to features in config/app.py")
    try:
        spec = spec_for(job)
    except ConfigurationError:
        raise _error(entry, f"{job.__name__} is not a registered job") from None
    if not runs_with(spec, features):
        raise _error(entry, f"{spec.name} is not available in this app's features")
    validated: BaseModel | None = None
    fields = ""
    try:
        validated = spec.input_model.model_validate(dict(entry.inputs))
    except ValidationError as exc:
        fields = ", ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'inputs'} ({error['msg']})"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        )
    if validated is None:  # raised outside the `except`, so the exception has no __context__ (the input values)
        raise _error(entry, f"inputs are not accepted by {spec.name}: {fields}")
    split: tuple[dict[str, Any], dict[str, Any]] | None = None
    refused = ""
    try:
        split = split_inputs(spec, validated)
    except InvalidInput as exc:
        refused = str(exc)
    if split is None:  # raised outside the `except`, so the exception has no __context__
        raise _error(entry, refused)
    full, public = split
    if public is not full and derived_key(KEY_LABEL) is None:
        raise _error(entry, no_key_for(spec.name))


def _check_types(entry: Schedule) -> None:
    """The fields' types, before anything reads them (a helper passed uncalled, `inputs=None`)."""
    cron, zone, inputs = cast(object, entry.cron), cast(object, entry.timezone), cast(object, entry.inputs)
    organization, each = cast(object, entry.organization), cast(object, entry.per_organization)
    if not isinstance(cron, str):
        raise _error(entry, f"cron must be a string (five fields, or a helper such as daily(\"06:00\")), got {cron!r}")
    if not isinstance(zone, str):
        raise _error(entry, f"timezone must be a string such as 'Europe/London', got {zone!r}")
    if not isinstance(inputs, Mapping):
        raise _error(entry, f"inputs must be a mapping of the job's inputs, got {type(inputs).__name__}")
    if organization is not None and (
        isinstance(organization, bool) or not isinstance(organization, int) or organization < 1
    ):
        raise _error(entry, f"organization must be a positive organization id, got {organization!r}")
    if not isinstance(each, bool):
        raise _error(entry, f"per_organization must be True or False, got {each!r}")
