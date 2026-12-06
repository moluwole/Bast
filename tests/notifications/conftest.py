import gc
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _forget_test_notification_classes() -> Iterator[None]:
    """`Notification` subclasses are tracked weakly, so a class a test defined is gone once collected; collect
    first, so one test's mail notification never reaches the next test's startup check."""
    gc.collect()
    yield
    gc.collect()
