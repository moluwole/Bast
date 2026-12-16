"""Every log line written while a block runs, through both of Bast's formatters, for tests that check what an
exception's log lines hold (`LOG_EXCEPTION_MESSAGES`)."""

import json
import logging
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from io import StringIO

from bast.logging import ContextFilter, JsonFormatter, TextFormatter


@dataclass
class LogOutput:
    json: StringIO = field(default_factory=StringIO)
    text: StringIO = field(default_factory=StringIO)

    def tracebacks(self) -> list[str]:
        """The `traceback` of each JSON line logged with an exception."""
        lines = [json.loads(line) for line in self.json.getvalue().splitlines()]
        return [line["traceback"] for line in lines if "traceback" in line]

    def assert_withheld(self, marker: str, cls: str, frame: str) -> None:
        """`marker` (from the exception's message) is in no line of either format, while the qualified class
        and the raising frame (a file name and function, as `File "...<frame>"`) are in both."""
        everything = self.json.getvalue() + self.text.getvalue()
        assert self.tracebacks(), self.json.getvalue()  # an exception was logged at all
        assert marker not in everything, everything
        for output in ("".join(self.tracebacks()), self.text.getvalue()):
            assert cls in output, output
            assert frame in output, output


@contextmanager
def log_output() -> Generator[LogOutput]:
    """Both formatters on the root logger, following `LOG_EXCEPTION_MESSAGES` (the settings the app was built
    with), for the length of the block."""
    out = LogOutput()
    root = logging.getLogger()
    handlers = [logging.StreamHandler(out.json), logging.StreamHandler(out.text)]
    handlers[0].setFormatter(JsonFormatter())
    handlers[1].setFormatter(TextFormatter("%(levelname)s %(name)s %(message)s"))
    level = root.level
    for handler in handlers:
        handler.addFilter(ContextFilter())
        root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield out
    finally:
        for handler in handlers:
            root.removeHandler(handler)
        root.setLevel(level)
