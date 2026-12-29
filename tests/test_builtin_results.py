"""Every built-in action declares the fields it answers, so a GraphQL client can select them.

A `dict` or `Any` in a built-in's result is the `JSON` scalar in GraphQL. `UNTYPED` holds the few places that must stay so, each
with its reason: a built-in that goes back to a bare `dict` without one fails here."""

import subprocess
import sys
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

import pytest

from tests.support.untyped_results import untyped

UNTYPED: dict[str, str] = {
    "LookupInvitation.details": "the keys an app's `details` hook answers: Bast cannot know them",
    "ListNotifications.items[].data": "what the app sent with the notification: Bast cannot know its keys",
    "MarkNotificationRead.data": "what the app sent with the notification: Bast cannot know its keys",
}
"""Where a built-in's result has no declared fields, and why."""

ROOT = Path(__file__).parent.parent


def test_every_builtin_declares_the_fields_it_answers() -> None:
    child = subprocess.run(
        [sys.executable, "-m", "tests.support.untyped_results"], cwd=ROOT, capture_output=True, text=True, timeout=120, check=False
    )
    assert child.returncode == 0, child.stderr
    rows = [line.split("\t") for line in child.stdout.splitlines()]
    assert {"Login", "InviteMember", "LookupInvitation", "CreateMcpToken", "SetAiLimit", "SignOut", "DeliverInvitationJob"} <= {
        action for action, _ in rows
    }  # the walk found the built-ins of every feature
    places = {place for _, place in rows if place}
    assert sorted(places - set(UNTYPED)) == [], "declare the fields of these results, or give the reason in UNTYPED"
    assert sorted(set(UNTYPED) - places) == [], "these are typed now: take their reasons out of UNTYPED"


type _State = Literal["on", "off"]
type _Loose = dict[str, Any]


class _Inner(TypedDict):
    fine: str
    loose: dict[str, Any]


class _Outer(TypedDict):
    inner: _Inner
    rows: NotRequired[list[_Inner]]


@pytest.mark.parametrize(
    ("declared", "places"),
    [
        (dict[str, Any], ["A"]),
        (dict, ["A"]),
        (list[dict[str, Any]], ["A[]"]),
        (list, ["A"]),
        (Any, ["A"]),
        (dict[str, bool] | None, ["A"]),
        (_Outer, ["A.inner.loose", "A.rows[].loose"]),
        (_Loose, ["A"]),
        (_State, []),
        (str | None, []),
        (None, []),
    ],
)
def test_the_walk_names_each_place_without_declared_fields(declared: Any, places: list[str]) -> None:
    assert untyped(declared, "A") == places
