"""Bast's own ERROR calls: each one that names an exception's class gives error reporting the exception."""

import ast
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bast import system
from bast._context import context
from bast.auth import actions
from bast.errors import logged
from bast.logging import JsonFormatter
from tests.support.error_reports import reported, reporting_app, reporting_settings

pytestmark = pytest.mark.usefixtures("fresh_process")  # only Bast's own models, as in an app of its own

SOURCE = Path(__file__).resolve().parents[2] / "src" / "bast"
MARK = "s3cret-mark"


def _error_calls() -> Iterator[tuple[str, ast.Call, set[str]]]:
    """Each `logger.error(...)`-like call in Bast, with where it is and the names its file binds to exceptions."""
    for path in sorted(SOURCE.rglob("*.py")):
        tree = ast.parse(path.read_text())
        names = {node.name for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler) and node.name}
        for node in ast.walk(tree):
            if isinstance(node, ast.arg) and node.annotation is not None:
                annotation = ast.unparse(node.annotation).replace('"', "").replace("'", "")
                if any(part.strip().endswith(("Exception", "Error")) for part in annotation.split("|")):
                    names.add(node.arg)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"error", "exception", "critical"}
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"logger", "_logger", "log", "_log"}
            ):
                yield f"{path.relative_to(SOURCE)}:{node.lineno}", node, names


def _named_exceptions(call: ast.Call, names: set[str]) -> set[str]:
    """The exceptions `call` writes as `type(<name>).__name__`."""
    return {
        node.value.args[0].id
        for argument in call.args
        for node in ast.walk(argument)
        if isinstance(node, ast.Attribute)
        and node.attr in {"__name__", "__qualname__"}
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value.func) == "type"
        and isinstance(node.value.args[0], ast.Name)
        and node.value.args[0].id in names
    }


def test_every_error_that_names_a_class_hands_over_its_exception() -> None:
    missing: list[str] = []
    seen = 0
    for where, call, names in _error_calls():
        for name in _named_exceptions(call, names):
            seen += 1
            given = {keyword.arg: keyword.value for keyword in call.keywords}
            handed = given.get("extra")
            handed_over = (
                isinstance(handed, ast.Call)
                and ast.unparse(handed.func) in {"logged", "_logged"}
                and ast.unparse(handed.args[0]) == name
            )
            if not handed_over and "exc_info" not in given and call.func.attr != "exception":
                missing.append(where)
    assert missing == []
    assert seen > 20  # the search still finds the calls


def test_every_error_template_in_bast_is_a_constant() -> None:
    """The template of a Bast logger is in every event: an f-string would put a value there."""
    assert [
        where
        for where, call, _ in _error_calls()
        if not (isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str))
    ] == []


class _Flow:
    async def credentials(self, ctx: Any, user: Any, password: str, password_ok: bool) -> Any:
        return int(password)  # Python's message quotes the password


async def _swallowed() -> None:
    async with context(actor=system("auth"), org=None, label="login") as ctx:
        checked: Any = actions._hook_credential  # pyright: ignore[reportPrivateUsage]
        assert await checked(_Flow(), ctx, None, MARK, True) is None


async def test_a_swallowed_password_error_sends_frames_and_no_message() -> None:
    with reported() as events:
        reporting_app(settings=reporting_settings(error_reports_include=["exception_messages", "log_arguments"]))
        await _swallowed()
        [event] = events.sent()
    assert (event.type, event.action) == ("ValueError", "login")
    assert event.exceptions[0].frames[-1].function == "credentials" and event.exceptions[0].message is None
    assert MARK not in repr(event)


async def test_the_log_line_does_not_show_the_message() -> None:
    lines: list[str] = []

    class Lines(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            plain = logging.Formatter("%(levelname)s %(message)s %(bast_error)s", defaults={"bast_error": "-"})
            lines.extend([plain.format(record), JsonFormatter().format(record)])

    handler = Lines()
    logging.getLogger("bast.auth").addHandler(handler)
    try:
        await _swallowed()
    finally:
        logging.getLogger("bast.auth").removeHandler(handler)
    assert len(lines) == 2 and MARK not in "".join(lines) and "bast_error" not in lines[1]


async def test_a_mail_that_is_too_old_is_one_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mail logs why, and the job runner logs that the job failed for good: the second is the event."""
    from types import SimpleNamespace

    from bast.mail import job

    monkeypatch.setattr(job, "runtime", lambda: SimpleNamespace(clock=lambda: 1e9))
    with reported() as events:
        reporting_app()
        check: Any = job._check_age  # pyright: ignore[reportPrivateUsage]
        try:
            check(0)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("bast.jobs").error("Job failed: %s", type(exc).__name__, extra=logged(exc, via="job"))
        assert [event.logger for event in events.sent()] == ["bast.jobs"]


async def test_a_usage_check_that_fails_is_one_event_that_names_the_action() -> None:
    from bast.ai.usage_store import DatabaseUsage
    from bast.errors import BastError

    class Broken(DatabaseUsage):
        def __init__(self) -> None: ...

        async def _limit_for(self, organization_id: int | None) -> Any:
            async with context(actor=system("ai"), org=None, label="ai.usage"):
                raise KeyError(MARK)

    with reported() as events:
        reporting_app()
        with pytest.raises(BastError) as caught:
            async with context(actor=system("test"), org=None, label="summarise"):
                await Broken().check(None)
        logging.getLogger("bast.rest").error("Server error in action %s", "x", exc_info=caught.value)
        [event] = events.sent()
    assert (event.logger, event.action) == ("bast.rest", "summarise")
    assert [each.type for each in event.exceptions] == ["BastError", "KeyError"]
    assert event.exceptions[1].frames[-1].function == "_limit_for" and MARK not in repr(event)
