"""Realtime events of a soft-delete model (17tnw2bu95x): a soft delete is `deleted` and a restore is `created`, never
`updated`, so live lists drop the row and later regain it. A change to a row that stays deleted, and the hard delete
of a row already soft-deleted, publish nothing: nobody can see the row, and its `deleted` went out already."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast._context import context, system
from bast.hooks import get_hooks
from bast.settings import get_settings
from bast.organizations import Organization
from bast.errors import InvalidInput
from bast.testing import TestClient, captured_events
from tests.subscriptions.conftest import FEATURES, RecordingBroker
from tests.testing.conftest import built_app

APP = "tests.apps.soft_delete_events"


@pytest.fixture
async def capture(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[RecordingBroker]:
    configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory"})
    async with built_app(APP, FEATURES, tmp_path, configured) as app, TestClient(app):
        runtime = get_hooks().realtime
        assert runtime is not None
        broker = RecordingBroker()
        runtime.broker = broker
        yield broker


def _memo() -> Any:
    from tests.apps.soft_delete_events import Memo

    return Memo


async def _org(slug: str) -> int:
    async with context(actor=system("setup"), org=None, label="setup"):
        org = Organization(name=slug, slug=slug)
        await org.save()
        return org.id


async def _saved(org: int) -> int:
    async with context(actor=system("t"), org=org, label="t"):
        memo = _memo()(text="a")
        await memo.save()
        return memo.id


def _change(org: int, event: str, memo_id: int) -> dict[str, Any]:
    return {"kind": "graphql", "organization": org, "key": f"model/memos/{event}", "model": "memos", "id": memo_id}


async def test_soft_delete_emits_deleted_and_restore_emits_created(capture: RecordingBroker) -> None:
    org = await _org("acme")
    memo_id = await _saved(org)
    capture.messages.clear()
    async with context(actor=system("t"), org=org, label="t"):
        await (await _memo().find_or_fail(memo_id)).soft_delete()
    assert capture.changes == [_change(org, "deleted", memo_id)]
    async with context(actor=system("t"), org=org, label="t"):
        await (await _memo().with_deleted().where(id=memo_id).first()).restore()
    assert capture.changes == [_change(org, "deleted", memo_id), _change(org, "created", memo_id)]


async def test_plain_delete_under_soft_mode_emits_deleted(capture: RecordingBroker, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "delete_mode", "soft")
    org = await _org("acme")
    memo_id = await _saved(org)
    capture.messages.clear()
    async with context(actor=system("t"), org=org, label="t"):
        await (await _memo().find_or_fail(memo_id)).delete()
    assert capture.changes == [_change(org, "deleted", memo_id)]


async def test_a_change_to_a_soft_deleted_row_publishes_nothing(capture: RecordingBroker) -> None:
    org = await _org("acme")
    memo_id = await _saved(org)
    async with context(actor=system("t"), org=org, label="t"):
        await (await _memo().find_or_fail(memo_id)).soft_delete()
    capture.messages.clear()
    async with context(actor=system("t"), org=org, label="t"):
        found = await _memo().only_deleted().where(id=memo_id).first()
        found.text = "b"
        await found.save()
    async with context(actor=system("t"), org=org, label="t"):
        await (await _memo().only_deleted().where(id=memo_id).first()).force_delete()
    assert capture.changes == []


async def test_force_delete_of_a_live_row_emits_deleted(capture: RecordingBroker) -> None:
    org = await _org("acme")
    memo_id = await _saved(org)
    capture.messages.clear()
    async with context(actor=system("t"), org=org, label="t"):
        await (await _memo().find_or_fail(memo_id)).force_delete()
    assert capture.changes == [_change(org, "deleted", memo_id)]


async def test_a_repeated_soft_delete_and_a_restore_of_a_live_row_publish_nothing_more(capture: RecordingBroker) -> None:
    org = await _org("acme")
    memo_id = await _saved(org)
    capture.messages.clear()
    async with context(actor=system("t"), org=org, label="t"):
        live = await _memo().find_or_fail(memo_id)
        await live.restore()  # live already
    assert capture.changes == []
    async with context(actor=system("t"), org=org, label="t"):
        memo = await _memo().find_or_fail(memo_id)
        await memo.soft_delete()
        await memo.soft_delete()
    async with context(actor=system("t"), org=org, label="t"):
        await (await _memo().only_deleted().where(id=memo_id).first()).soft_delete()
    assert capture.changes == [_change(org, "deleted", memo_id)]


async def test_force_delete_after_an_unsaved_flag_emits_deleted(capture: RecordingBroker) -> None:
    """The row was never announced deleted: only its saved flag counts, not one app code set and never saved."""
    org = await _org("acme")
    memo_id = await _saved(org)
    capture.messages.clear()
    async with context(actor=system("t"), org=org, label="t"):
        memo = await _memo().find_or_fail(memo_id)
        memo.is_deleted = True
        await memo.force_delete()
    assert capture.changes == [_change(org, "deleted", memo_id)]


async def test_a_soft_deleted_row_does_not_exist_for_realtime_delivery(capture: RecordingBroker) -> None:
    """`_exists` tells a record a subscriber lost sight of from one deleted meanwhile: a soft-deleted one is deleted."""
    runtime: Any = get_hooks().realtime
    org = await _org("acme")
    kept, gone = await _saved(org), await _saved(org)
    async with context(actor=system("t"), org=org, label="t"):
        await (await _memo().find_or_fail(gone)).soft_delete()
    assert await runtime._exists(_memo(), org, kept) is True
    assert await runtime._exists(_memo(), org, gone) is False


@pytest.mark.parametrize("text", ["refuse", "allow"])
async def test_events_and_changes_of_a_failed_hook_are_not_delivered(capture: RecordingBroker, text: str) -> None:
    """What a hook emitted or changed before it failed is taken back with its savepoint: a caller that catches the
    error commits, and neither the hook's event nor its realtime changes go out. What the context did before the
    flip still does; a hook that succeeds delivers both."""
    from tests.apps.soft_delete_events import GuardedMemo

    org = await _org("acme")
    memo_id = await _saved(org)
    async with context(actor=system("t"), org=org, label="t"):
        guarded = GuardedMemo(text=text)
        await guarded.save()
        guarded_id = guarded.id
    capture.messages.clear()
    with captured_events() as events:
        async with context(actor=system("t"), org=org, label="t"):
            earlier = _memo()(text="earlier")
            await earlier.save()
            earlier_id = earlier.id
            try:
                await (await GuardedMemo.find_or_fail(guarded_id)).soft_delete()
            except InvalidInput:
                pass
    if text == "refuse":
        assert capture.changes == [_change(org, "created", earlier_id)]
        assert "memo.guarded" not in events.names
    else:
        assert capture.changes[0] == _change(org, "created", earlier_id)
        assert _change(org, "updated", memo_id) in capture.changes
        assert "memo.guarded" in events.names
