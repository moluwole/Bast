"""Actions for the HTTP and action observability tests (tests/observability/test_http.py, test_actions.py): one that
logs, one that echoes, one for each way an action can end, none with a record of why the telemetry may carry."""

import logging
from typing import Final

from pydantic import BaseModel

from bast import Action, Context, InvalidInput, NotFound, PolicyDenied

logger = logging.getLogger("tests.obshttp")

FAILURE_MESSAGE: Final = "needle-in-the-http-failure-message"


class Said(BaseModel):
    ok: bool


class ObsSay(Action):
    """Log a line and answer."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> Said:
        logger.warning("inside the action")
        return Said(ok=True)


class ObsBreak(Action):
    """Fail with a message the telemetry must never carry."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> Said:
        raise RuntimeError(FAILURE_MESSAGE)


class ObsEcho(Action):
    """Answer true, whatever the text is (the text must never reach the telemetry)."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, text: str) -> Said:
        return Said(ok=True)


class ObsDeny(Action):
    """Refuse the caller, with a message the telemetry must never carry."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> Said:
        raise PolicyDenied(FAILURE_MESSAGE)


class ObsInvalid(Action):
    """Refuse the input, with a message the telemetry must never carry."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> Said:
        raise InvalidInput(FAILURE_MESSAGE)


class ObsMissing(Action):
    """Find nothing, with a message the telemetry must never carry."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> Said:
        raise NotFound(FAILURE_MESSAGE)
