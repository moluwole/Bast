"""One broker message per commit: the subscription messages a transaction captures travel together, in the
order captured, after its commit; and the changes one commit publishes are capped (`CHANGES_PER_COMMIT`), the rest
counted, logged and not published."""

import logging
from typing import TYPE_CHECKING

import pytest

from bast import subscriptions
from bast._context import context, system
from bast.organizations import Organization
from tests.subscriptions.conftest import RecordingBroker

if TYPE_CHECKING:
    from tests.apps.subscriptioncapture import Note


async def _org(slug: str) -> int:
    async with context(actor=system("setup"), org=None, label="setup"):
        org = Organization(name=slug, slug=slug)
        await org.save()
        return org.id


def _note() -> "type[Note]":  # the app's models exist only once it is built
    from tests.apps.subscriptioncapture import Note

    return Note


async def test_one_commit_is_one_broker_message_in_capture_order(capture: RecordingBroker) -> None:
    note_cls = _note()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t") as ctx:
        first = note_cls(text="a")
        await first.save()
        ctx.emit("alert.raised", {"n": 1})
        second = note_cls(text="b")
        await second.save()
        first.text = "c"
        await first.save()
        assert sum(1 for name, _ in ctx.pending_events if name == subscriptions.PUBLISH_EVENT) == 1
    assert len(capture.messages) == 1
    assert capture.messages[0]["kind"] == "graphql.batch"
    assert [(m["key"], m.get("id")) for m in capture.changes] == [
        ("model/notes/created", first.id),
        ("event/alert.raised", None),
        ("model/notes/created", second.id),
        ("model/notes/updated", first.id),
    ]


async def test_each_commit_has_its_own_message(capture: RecordingBroker) -> None:
    note_cls = _note()
    org = await _org("acme")
    for text in ("a", "b"):
        async with context(actor=system("t"), org=org, label="t"):
            await note_cls(text=text).save()
    assert [len(message["messages"]) for message in capture.messages] == [1, 1]


async def test_a_commit_with_nothing_subscribed_sends_no_message(capture: RecordingBroker) -> None:
    from tests.apps.subscriptioncapture import Plain

    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t") as ctx:
        await Plain(text="a").save()
        assert ctx.pending_events == []
    assert capture.messages == []


async def test_a_large_batch_publishes_a_bounded_number_of_messages(
    capture: RecordingBroker, caplog: pytest.LogCaptureFixture
) -> None:
    note_cls = _note()
    org = await _org("acme")
    rows = subscriptions.CHANGES_PER_COMMIT + 250
    with caplog.at_level(logging.WARNING, logger="bast.subscriptions"):
        async with context(actor=system("t"), org=org, label="t") as ctx:
            for index in range(rows):
                await note_cls(text=f"n{index}").save()
            assert len(ctx.published_changes) == subscriptions.CHANGES_PER_COMMIT  # bounded, not one per row
            assert len(ctx.pending_events) == 1
    assert len(capture.messages) == 1  # one commit, one message
    assert len(capture.changes) == subscriptions.CHANGES_PER_COMMIT  # the first ones, in order
    assert [m["id"] for m in capture.changes] == list(range(1, subscriptions.CHANGES_PER_COMMIT + 1))
    warnings = [r.getMessage() for r in caplog.records if r.name == "bast.subscriptions"]
    assert len(warnings) == 1  # one per commit, not one per dropped row
    assert "250" in warnings[0] and str(subscriptions.CHANGES_PER_COMMIT) in warnings[0]


async def test_past_the_cap_changes_are_counted_per_save_and_not_published(
    capture: RecordingBroker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(subscriptions, "CHANGES_PER_COMMIT", 2)
    note_cls = _note()
    org = await _org("acme")
    with caplog.at_level(logging.WARNING, logger="bast.subscriptions"):
        async with context(actor=system("t"), org=org, label="t"):
            a, b, c = note_cls(text="a"), note_cls(text="b"), note_cls(text="c")
            for note in (a, b, c):
                await note.save()
            a.text = "a2"
            await a.save()  # `updated` of a: a new change, past the cap
            await a.save()  # past the cap nothing is remembered: counted again (the count is bounded memory)
            b.text = "b2"
            await b.save()  # nor is a change already published: `updated` of b is new
    assert [(m["key"], m["id"]) for m in capture.changes] == [("model/notes/created", a.id), ("model/notes/created", b.id)]
    assert ["4 more changes" in r.getMessage() for r in caplog.records if r.name == "bast.subscriptions"] == [True]


async def test_declared_events_are_not_capped_and_large_batches_are_split(
    capture: RecordingBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subscriptions, "CHANGES_PER_COMMIT", 1)
    monkeypatch.setattr(subscriptions, "MESSAGES_PER_PUBLISH", 3)
    async with context(actor=system("t"), org=None, label="t") as ctx:
        for index in range(7):
            ctx.emit("alert.raised", {"n": index})
    assert [len(message["messages"]) for message in capture.messages] == [3, 3, 1]
    assert [m["data"]["n"] for m in capture.changes] == list(range(7))


async def test_a_rolled_back_batch_publishes_nothing(capture: RecordingBroker) -> None:
    note_cls = _note()
    org = await _org("acme")
    with pytest.raises(RuntimeError):
        async with context(actor=system("t"), org=org, label="t"):
            await note_cls(text="a").save()
            raise RuntimeError("fail")
    async with context(actor=system("t"), org=org, label="t") as ctx:
        await note_cls(text="b").save()
        assert len(ctx.published_changes) == 1
    assert [len(message["messages"]) for message in capture.messages] == [1]


async def test_exactly_the_cap_publishes_everything_and_warns_nothing(
    capture: RecordingBroker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(subscriptions, "CHANGES_PER_COMMIT", 3)
    note_cls = _note()
    org = await _org("acme")
    with caplog.at_level(logging.WARNING, logger="bast.subscriptions"):
        async with context(actor=system("t"), org=org, label="t"):
            for text in "abc":
                await note_cls(text=text).save()
        assert len(capture.changes) == 3 and not [r for r in caplog.records if r.name == "bast.subscriptions"]
        async with context(actor=system("t"), org=org, label="t"):
            for text in "defg":
                await note_cls(text=text).save()
    assert len(capture.changes) == 6  # the next commit counts afresh: three of its four
    assert ["1 more changes" in r.getMessage() for r in caplog.records if r.name == "bast.subscriptions"] == [True]


async def test_a_delete_past_the_cap_is_counted_and_not_published(
    capture: RecordingBroker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    note_cls = _note()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t"):
        kept, gone = note_cls(text="a"), note_cls(text="b")
        await kept.save()
        await gone.save()
    capture.messages.clear()
    monkeypatch.setattr(subscriptions, "CHANGES_PER_COMMIT", 1)
    with caplog.at_level(logging.WARNING, logger="bast.subscriptions"):
        async with context(actor=system("t"), org=org, label="t"):
            found = await note_cls.find(kept.id)
            found.text = "a2"
            await found.save()
            await (await note_cls.find(gone.id)).delete()
    assert [(m["key"], m["id"]) for m in capture.changes] == [("model/notes/updated", kept.id)]
    assert ["1 more changes" in r.getMessage() for r in caplog.records if r.name == "bast.subscriptions"] == [True]
