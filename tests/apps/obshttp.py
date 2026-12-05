"""Actions for the HTTP observability tests (tests/observability/test_http.py): one that logs, one that fails
with no record of why the telemetry may carry."""

import logging
from typing import Final

from pydantic import BaseModel

from bast import Action, Context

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
