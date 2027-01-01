"""Capturing changes and events: model saves and deletes and declared events reach the broker once, after the
commit, in the right organization."""

import pytest

from bast import Model
from bast._context import context, system
from bast.errors import ConfigurationError, InvalidInput
from bast.organizations import Organization
from tests.subscriptions.conftest import RecordingBroker


async def _org(slug: str) -> int:
    async with context(actor=system("setup"), org=None, label="setup"):
        org = Organization(name=slug, slug=slug)
        await org.save()
        return org.id


def _models() -> tuple[type[Model], type[Model], type[Model]]:  # the app's models exist only once it is built
    from tests.apps.subscriptioncapture import Note, Plain, Shared

    return Note, Plain, Shared


async def test_saving_a_subscribed_model_publishes_after_commit(capture: RecordingBroker) -> None:
    note_cls, _, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t"):
        note = note_cls(text="a")
        await note.save()
        assert capture.changes == []  # not before the commit
        note_id = note.id
    assert capture.changes == [
        {"kind": "graphql", "organization": org, "key": "model/notes/created", "model": "notes", "id": note_id}
    ]


async def test_a_rolled_back_save_publishes_nothing(capture: RecordingBroker) -> None:
    note_cls, _, _ = _models()
    org = await _org("acme")
    with pytest.raises(RuntimeError):
        async with context(actor=system("t"), org=org, label="t"):
            await note_cls(text="a").save()
            raise RuntimeError("fail")
    assert capture.changes == []


async def test_five_saves_in_one_action_publish_one_update(capture: RecordingBroker) -> None:
    note_cls, _, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t"):
        note = note_cls(text="a")
        await note.save()
    capture.messages.clear()
    async with context(actor=system("t"), org=org, label="t"):
        found = await note_cls.find(note.id)
        for index in range(5):
            found.text = f"b{index}"
            await found.save()
    assert [m["key"] for m in capture.changes] == ["model/notes/updated"]


async def test_create_then_update_publishes_both(capture: RecordingBroker) -> None:
    note_cls, _, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t"):
        note = note_cls(text="a")
        await note.save()
        note.text = "b"
        await note.save()
    assert [m["key"] for m in capture.changes] == ["model/notes/created", "model/notes/updated"]


async def test_delete_publishes_deleted(capture: RecordingBroker) -> None:
    note_cls, _, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t"):
        note = note_cls(text="a")
        await note.save()
        note_id = note.id
    capture.messages.clear()
    async with context(actor=system("t"), org=org, label="t"):
        await (await note_cls.find(note_id)).delete()
    assert capture.changes == [
        {"kind": "graphql", "organization": org, "key": "model/notes/deleted", "model": "notes", "id": note_id}
    ]


async def test_a_delete_refused_because_a_row_points_at_the_record_publishes_nothing(capture: RecordingBroker) -> None:
    from tests.apps.subscriptioncapture import NoteHold

    note_cls, _, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t"):
        note = note_cls(text="a")
        await note.save()
        await NoteHold(note_id=note.id).save()
    capture.messages.clear()
    with pytest.raises(InvalidInput, match="still referenced"):
        async with context(actor=system("t"), org=org, label="t"):
            await note_cls(text="also undone").save()
            await (await note_cls.find(note.id)).delete()
    assert capture.changes == []


async def test_a_model_without_subscriptions_publishes_nothing(capture: RecordingBroker) -> None:
    _, plain_cls, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t") as ctx:
        await plain_cls(text="a").save()
    assert capture.changes == []
    assert ctx.published_changes == set()


async def test_only_the_subscribed_events_publish(capture: RecordingBroker) -> None:
    _, _, shared_cls = _models()
    async with context(actor=system("t"), org=None, label="t"):
        shared = shared_cls(text="a")
        await shared.save()
        shared.text = "b"
        await shared.save()
    assert [(m["key"], m["organization"]) for m in capture.changes] == [("model/shareds/created", None)]


async def test_tenant_record_publishes_in_its_own_organization(capture: RecordingBroker) -> None:
    note_cls, _, _ = _models()
    org = await _org("acme")
    other = await _org("other")
    async with context(actor=system("t"), org=org, label="t"):
        await note_cls(text="a").save()
    async with context(actor=system("t"), org=other, label="t"):
        await note_cls(text="b").save()
    assert [m["organization"] for m in capture.changes] == [org, other]


async def test_a_declared_event_with_a_model_payload_publishes_its_id(capture: RecordingBroker) -> None:
    note_cls, _, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t") as ctx:
        note = note_cls(text="a")
        await note.save()
        ctx.emit("note.pinned", note)
    assert capture.changes[-1] == {
        "kind": "graphql", "organization": org, "key": "event/note.pinned", "model": "notes", "id": note.id,
    }


async def test_a_declared_event_with_the_wrong_payload_is_refused(capture: RecordingBroker) -> None:
    note_cls, plain_cls, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t") as ctx:
        plain = plain_cls(text="a")
        await plain.save()
        with pytest.raises(ConfigurationError, match=r"note\.pinned.*Note"):
            ctx.emit("note.pinned", plain)
        with pytest.raises(ConfigurationError, match=r"note\.pinned.*Note"):
            ctx.emit("note.pinned", {"id": 1})
        with pytest.raises(ConfigurationError, match=r"note\.pinned.*Note"):
            ctx.emit("note.pinned", note_cls(text="unsaved"))


async def test_a_json_event_publishes_its_data(capture: RecordingBroker) -> None:
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t") as ctx:
        ctx.emit("alert.raised", {"level": 3, "tags": ["a"]})
    assert capture.changes == [
        {"kind": "graphql", "organization": org, "key": "event/alert.raised", "data": {"level": 3, "tags": ["a"]}}
    ]


async def test_a_json_event_that_is_not_json_is_refused(capture: RecordingBroker) -> None:
    async with context(actor=system("t"), org=None, label="t") as ctx:
        with pytest.raises(ConfigurationError, match=r"alert\.raised"):
            ctx.emit("alert.raised", {1, 2})


async def test_a_queued_handler_event_also_publishes(capture: RecordingBroker) -> None:
    note_cls, _, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t") as ctx:
        note = note_cls(text="a")
        await note.save()
        ctx.emit("note.starred", note)
    assert [m["key"] for m in capture.changes if m["key"].startswith("event/")] == ["event/note.starred"]


async def test_a_refused_declared_event_is_not_dispatched_to_anyone(capture: RecordingBroker) -> None:
    from bast import on

    seen: list[object] = []

    @on("note.pinned")
    async def _pinned(payload: object) -> None:
        seen.append(payload)

    _, plain_cls, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t") as ctx:
        plain = plain_cls(text="a")
        await plain.save()
        with pytest.raises(ConfigurationError):
            ctx.emit("note.pinned", plain)
        assert ctx.pending_events == []
    assert seen == []
    assert capture.changes == []


async def test_a_rolled_back_declared_event_publishes_nothing(capture: RecordingBroker) -> None:
    with pytest.raises(RuntimeError):
        async with context(actor=system("t"), org=None, label="t") as ctx:
            ctx.emit("alert.raised", {"level": 1})
            raise RuntimeError("fail")
    assert capture.changes == []


async def test_a_save_after_an_autoflush_still_publishes_updated(capture: RecordingBroker) -> None:
    note_cls, _, _ = _models()
    org = await _org("acme")
    async with context(actor=system("t"), org=org, label="t"):
        await note_cls(text="a").save()
    capture.messages.clear()
    async with context(actor=system("t"), org=org, label="t"):
        found = await note_cls.find(1)
        found.text = "b"
        await note_cls.query().get()  # the query autoflushes the edit before save() sees it
        await found.save()
    assert [m["key"] for m in capture.changes] == ["model/notes/updated"]
