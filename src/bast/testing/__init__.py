"""Test your Bast app: a client that runs it and calls its actions through every door.

`TestClient` is loaded on first use, so `import bast.testing` imports no optional dependency;
building a client needs the `testing` extra (`pip install 'Bast[testing]'`).
"""

from typing import TYPE_CHECKING, Any

from bast.testing.result import ALL_DOORS, Result, Via, status_for

if TYPE_CHECKING:
    from bast.testing.acting import TestApiKey
    from bast.testing.browser import Browser, PageResult, check_templates
    from bast.testing.asserts import CapturedEvents, assert_audited, assert_not_audited, captured_events
    from bast.testing.client import TestClient
    from bast.testing.doors import doors_for
    from bast.testing.factories import Factory, Sequence, SubFactory, reset_all_sequences
    from bast.testing.fakes import JobsFake, MailFake, StorageFake, test_storage_config
    from bast.testing.uploads import TestFile, upload_reference
    from bast.testing.websocket import GraphQLSocket, GraphQLSubscription

__all__ = [
    "ALL_DOORS",
    "Browser",
    "CapturedEvents",
    "Factory",
    "GraphQLSocket",
    "GraphQLSubscription",
    "JobsFake",
    "MailFake",
    "PageResult",
    "Result",
    "Sequence",
    "StorageFake",
    "SubFactory",
    "TestApiKey",
    "TestClient",
    "TestFile",
    "Via",
    "assert_audited",
    "assert_not_audited",
    "captured_events",
    "check_templates",
    "doors_for",
    "reset_all_sequences",
    "status_for",
    "test_storage_config",
    "upload_reference",
]

_FACTORY_NAMES = ("Factory", "Sequence", "SubFactory", "reset_all_sequences")
_ASSERT_NAMES = ("CapturedEvents", "assert_audited", "assert_not_audited", "captured_events")
_FAKE_NAMES = ("JobsFake", "MailFake", "StorageFake", "test_storage_config")
_UPLOAD_NAMES = ("TestFile", "upload_reference")


def __getattr__(name: str) -> Any:
    if name == "TestClient":
        from bast.testing.client import TestClient

        return TestClient
    if name == "TestApiKey":
        from bast.testing.acting import TestApiKey

        return TestApiKey
    if name == "doors_for":
        from bast.testing.doors import doors_for

        return doors_for
    if name in ("Browser", "PageResult", "check_templates"):
        from bast.testing import browser

        return getattr(browser, name)
    if name in ("GraphQLSocket", "GraphQLSubscription"):
        from bast.testing import websocket

        return getattr(websocket, name)
    if name in _FACTORY_NAMES:
        from bast.testing import factories

        return getattr(factories, name)
    if name in _FAKE_NAMES:
        from bast.testing import fakes

        return getattr(fakes, name)
    if name in _UPLOAD_NAMES:
        from bast.testing import uploads

        return getattr(uploads, name)
    if name in _ASSERT_NAMES:
        from bast.testing import asserts

        return getattr(asserts, name)
    raise AttributeError(f"module 'bast.testing' has no attribute {name!r}")
