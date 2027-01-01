"""The example in docs/features/rate-limiting.md, "Handling a limit in the action": its action, run as written, answers
the fourth call within the hour exactly as the page shows, on REST and GraphQL."""

import json
import re
import sys
import types
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from bast import Bast, Settings
from bast.rate_limits import store
from bast.rate_limits.store import MemoryStore
from bast.testing import TestClient

PAGE = Path(__file__).resolve().parents[2] / "docs" / "features" / "rate-limiting.md"
HEADING = "## Handling a limit in the action"
MODULE = "rl_docs_example"


def _section() -> str:
    text = PAGE.read_text()
    assert HEADING in text, f"{PAGE.name} has no section {HEADING!r}"
    section = text.split(HEADING, 1)[1]
    return section.split("\n## ", 1)[0]


def _python() -> str:
    match = re.search(r"```python\n(.*?)```", _section(), re.S)
    assert match is not None, "the section has no python example"
    return match[1]


def _shown(after: str) -> dict[str, object]:
    """The JSON answer the page shows after the line containing `after`."""
    section = _section()
    start = section.index(after)
    match = re.search(r"(?:#\s*)?(\{\"(?:sent|data)\".*\})\s*$", section[start:], re.M)
    assert match is not None, f"no answer shown after {after!r}"
    return json.loads(match[1])


@pytest.fixture
def example(fresh_process: None) -> Iterator[None]:
    module = types.ModuleType(MODULE)
    sys.modules[MODULE] = module
    exec(compile(_python(), str(PAGE), "exec"), module.__dict__)  # noqa: S102  (the docs' own example)
    try:
        yield
    finally:
        sys.modules.pop(MODULE, None)


@pytest.fixture
def clock_stands_still(fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The app's limits read a time that never moves: the page shows the wait when the limit is reached at once, and a
    second passing between two calls on a busy host would make it 1199."""
    monkeypatch.setattr(store, "MemoryStore", lambda: MemoryStore(clock=lambda: 1000.0))


@pytest.fixture
async def client(
    example: None, clock_stands_still: None, settings: Settings, tmp_path: Path
) -> AsyncIterator[TestClient]:
    app = Bast(
        features=("database", "rate_limits"),
        settings=settings.model_copy(
            update={"rate_limit_store": "memory", "database_url": f"sqlite+aiosqlite:///{tmp_path}/docs.db"}
        ),
    )
    async with TestClient(app) as running:
        yield running


async def test_rest_answer_is_as_shown(client: TestClient) -> None:
    answers = [
        (await client.rest.post("/api/request-code", json={"email": "ada@example.com"})).json() for _ in range(4)
    ]
    assert answers[:3] == [{"sent": True, "errors": []}] * 3
    assert answers[3] == _shown("curl")


async def test_graphql_answer_is_as_shown(client: TestClient) -> None:
    mutation = 'mutation { requestCode(email: "ada@example.com") { sent errors { code field retryAfterSeconds } } }'
    bodies = [await client.graphql(mutation) for _ in range(4)]
    assert bodies[3] == _shown("mutation {")
