"""Every document Strawberry validates, on either GraphQL door, and the loop time each validation took: CPU time
of the thread running it (`time.thread_time`), so other processes on a busy machine do not count."""

import time
from typing import Any

import pytest

import bast._graphql_shape as shape


class Validations:
    """Wraps `bast._graphql_shape.validate_document` (graphql-core's `validate` with Strawberry's rules), which
    validates every document within the shape bounds, for one test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.seconds: list[float] = []
        original = shape.validate_document

        def timed(*args: Any, **kwargs: Any) -> Any:
            started = time.thread_time()
            try:
                return original(*args, **kwargs)
            finally:
                self.seconds.append(time.thread_time() - started)

        monkeypatch.setattr(shape, "validate_document", timed)
