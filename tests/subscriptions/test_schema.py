"""The Subscription root type: its fields (model changes and declared events), the build-time refusals, and a
subscription's root resolver (the subscribe check, the Hub keys it holds, and what it yields)."""

import asyncio
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from graphql import GraphQLError

from bast import Bast, Model, Settings
from bast import subscriptions as subscription_registry
from bast._context import context, system
from bast.actions import ActionSpec
from bast.errors import ConfigurationError
from bast.graphql import _Caller, _Row, build_schema  # pyright: ignore[reportPrivateUsage]
from bast.organizations import Organization
from bast.subscriptions import subscription
from bast.testing import TestClient
from tests.subscriptions.conftest import CAPTURE
from tests.testing.conftest import built_app

FEATURES = ("database", "auth", "organizations", "audit", "realtime")


@pytest.fixture
async def app(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory"})
    async with built_app(CAPTURE, FEATURES, tmp_path, configured) as built, TestClient(built):
        yield built


def _note() -> type[Model]:  # the app's models exist only once it is built
    from tests.apps.subscriptioncapture import Note

    return Note


def _plain() -> type[Model]:
    from tests.apps.subscriptioncapture import Plain

    return Plain


def _without(specs: tuple[ActionSpec, ...], name: str) -> tuple[ActionSpec, ...]:
    return tuple(spec for spec in specs if spec.name != name)


# --- the schema -----------------------------------------------------------------------------------


async def test_a_subscribed_model_gets_three_fields(app: Bast) -> None:
    sdl = app.graphql_schema.as_str()
    assert "type Subscription {" in sdl
    assert "  noteCreated: Note\n" in sdl
    assert "  noteUpdated(id: Int): Note\n" in sdl
    assert "  noteDeleted(id: Int!): Int\n" in sdl
    # Shared opted into `created` only.
    assert "  sharedCreated: Shared\n" in sdl
    assert "sharedUpdated" not in sdl and "sharedDeleted" not in sdl
    # Plain opted into nothing (and is not served).
    assert "plain" not in sdl.lower()


async def test_no_subscription_type_without_the_flag(app: Bast) -> None:
    assert "Subscription" not in build_schema(app.specs).as_str()
    assert "Subscription" in build_schema(app.specs, subscriptions=True).as_str()


async def test_declared_events_get_fields(app: Bast) -> None:
    sdl = app.graphql_schema.as_str()
    assert "  notePinned: Note\n" in sdl
    assert "  noteStarred: Note\n" in sdl
    assert "  alertRaised: JSON\n" in sdl
    assert "  secretLeaked: JSON\n" in sdl


async def test_a_clashing_field_is_refused(app: Bast) -> None:
    subscription("note.created", policy="alerts.read")  # noteCreated: Note's own field
    with pytest.raises(ConfigurationError) as caught:
        build_schema(app.specs, subscriptions=True)
    message = str(caught.value)
    assert "Subscription.noteCreated" in message
    assert "note.created" in message and "Note" in message


async def test_two_events_with_the_same_field_name_are_refused(app: Bast) -> None:
    subscription("a.b", policy="alerts.read")
    subscription("a-b", policy="alerts.read")
    with pytest.raises(ConfigurationError) as caught:
        build_schema(app.specs, subscriptions=True)
    message = str(caught.value)
    assert "Subscription.aB" in message and "'a.b'" in message and "'a-b'" in message


async def test_a_reserved_field_name_is_refused(app: Bast) -> None:
    subscription("x.y", policy="alerts.read", field="__typenamed")
    with pytest.raises(ConfigurationError, match="__typenamed"):
        build_schema(app.specs, subscriptions=True)


async def test_an_event_of_a_model_not_served_is_refused(app: Bast) -> None:
    subscription("plain.done", model=_plain())
    with pytest.raises(ConfigurationError, match=r"plain\.done.*Plain"):
        build_schema(app.specs, subscriptions=True)


async def test_an_event_of_a_model_without_list_is_refused(app: Bast) -> None:
    with pytest.raises(ConfigurationError, match=r"note\.pinned.*Note"):
        build_schema(_without(app.specs, "list_notes"), subscriptions=True)


async def test_a_model_whose_get_or_list_is_not_served_gets_no_fields(app: Bast) -> None:
    subscription_registry._declared.clear()  # pyright: ignore[reportPrivateUsage]  # restored after the test
    for missing in ("get_note", "list_notes"):
        sdl = build_schema(_without(app.specs, missing), subscriptions=True).as_str()
        assert "noteCreated" not in sdl and "noteUpdated" not in sdl and "noteDeleted" not in sdl
        assert "sharedCreated: Shared" in sdl


async def test_no_subscription_type_when_nothing_can_be_subscribed(app: Bast) -> None:
    subscription_registry._declared.clear()  # pyright: ignore[reportPrivateUsage]  # restored after the test
    specs = _without(_without(app.specs, "get_note"), "get_shared")
    assert "Subscription" not in build_schema(specs, subscriptions=True).as_str()


async def test_depth_and_root_field_limits_apply_to_subscriptions(app: Bast) -> None:
    async def errors(schema: Any, document: str) -> list[str]:
        stream = await schema.subscribe(document)
        result = await anext(cast(AsyncIterator[Any], stream))
        assert result.data is None and result.errors
        assert all(error.path is None for error in result.errors)  # refused before anything ran
        return [error.message for error in result.errors]

    shallow = build_schema(app.specs, subscriptions=True, max_depth=0)
    assert "exceeds maximum operation depth of 0" in (await errors(shallow, "subscription { noteCreated { id } }"))[0]
    narrow = build_schema(app.specs, subscriptions=True, max_root_fields=1)
    document = "subscription { a: noteCreated { id } b: noteCreated { id } }"
    assert "This operation selects 2 root fields; at most 1 are allowed" in await errors(narrow, document)


# --- the root resolver ----------------------------------------------------------------------------


async def _org(slug: str) -> int:
    async with context(actor=system("setup"), org=None, label="setup"):
        org = Organization(name=slug, slug=slug)
        await org.save()
        return org.id


async def _saved_note(org: int, text: str = "a") -> Model:
    async with context(actor=system("setup"), org=org, label="setup"):
        note = _note()(text=text)  # pyright: ignore[reportCallIssue]
        await note.save()
        return note


def _subscribe_context(app: Bast, caller: _Caller, maxsize: int = 4) -> Any:
    from bast._graphql_subscriptions import SubscriptionContext, SubscriptionStream

    return SubscriptionContext(caller, SubscriptionStream(maxsize), app.settings, asyncio.Semaphore(8))


async def _start(app: Bast, ctx: Any, document: str, variables: dict[str, Any] | None = None) -> AsyncIterator[Any]:
    return cast(
        AsyncIterator[Any], await app.graphql_schema.subscribe(document, variable_values=variables, context_value=ctx)
    )


async def test_a_subscription_yields_what_is_put_into_its_stream(app: Bast) -> None:
    org = await _org("acme")
    note = await _saved_note(org)
    caller = _Caller(system("t"), org)
    ctx = _subscribe_context(app, caller)
    results = await _start(app, ctx, "subscription { noteCreated { id text } }")
    first = asyncio.ensure_future(anext(results))
    await asyncio.wait_for(ctx.stream.ready.wait(), 5)
    assert ctx.stream.keys == {"gql/model/notes/created"}
    assert ctx.stream.field.key == "model/notes/created"
    assert ctx.stream.field.name == "noteCreated"
    ctx.relation_loads = 7
    assert ctx.stream.put(_Row(note, caller)) is True
    result = await asyncio.wait_for(first, 5)
    assert result.errors is None
    assert result.data == {"noteCreated": {"id": note.id, "text": "a"}}
    assert ctx.relation_loads == 0  # reset before each event
    ctx.stream.close()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(results), 5)


async def test_an_id_scoped_subscription_holds_the_record_key(app: Bast) -> None:
    org = await _org("acme")
    note = await _saved_note(org)
    ctx = _subscribe_context(app, _Caller(system("t"), org))
    results = await _start(app, ctx, "subscription S($id: Int!) { noteDeleted(id: $id) }", {"id": note.id})
    first = asyncio.ensure_future(anext(results))
    await asyncio.wait_for(ctx.stream.ready.wait(), 5)
    # It also watches the record's updates (re-read only, never sent) to end when the caller loses sight of it.
    assert ctx.stream.keys == {f"gql/model/notes/deleted/{note.id}", f"gql/model/notes/updated/{note.id}"}
    assert ctx.stream.arguments == {"id": note.id}
    ctx.stream.put(note.id)
    assert (await asyncio.wait_for(first, 5)).data == {"noteDeleted": note.id}
    ctx.stream.close()


async def test_updated_with_and_without_an_id(app: Bast) -> None:
    org = await _org("acme")
    note = await _saved_note(org)
    for document, keys in (
        ("subscription { noteUpdated { id } }", {"gql/model/notes/updated"}),
        (f"subscription {{ noteUpdated(id: {note.id}) {{ id }} }}", {f"gql/model/notes/updated/{note.id}"}),
    ):
        ctx = _subscribe_context(app, _Caller(system("t"), org))
        results = await _start(app, ctx, document)
        first = asyncio.ensure_future(anext(results))
        await asyncio.wait_for(ctx.stream.ready.wait(), 5)
        assert ctx.stream.keys == keys
        ctx.stream.close()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(first, 5)


async def test_a_json_event_yields_its_data(app: Bast) -> None:
    org = await _org("acme")
    ctx = _subscribe_context(app, _Caller(system("t"), org))
    results = await _start(app, ctx, "subscription { alertRaised }")
    first = asyncio.ensure_future(anext(results))
    await asyncio.wait_for(ctx.stream.ready.wait(), 5)
    assert ctx.stream.keys == {"gql/event/alert.raised"}
    ctx.stream.put({"level": "high"})
    assert (await asyncio.wait_for(first, 5)).data == {"alertRaised": {"level": "high"}}
    ctx.stream.close()


async def _refusal(app: Bast, ctx: Any, document: str) -> GraphQLError:
    results = await _start(app, ctx, document)
    result = await asyncio.wait_for(anext(results), 5)
    assert result.data is None
    assert result.errors is not None and len(result.errors) == 1
    error = result.errors[0]
    assert error.path is not None
    assert not ctx.stream.ready.is_set()
    return error


async def test_a_record_the_caller_cannot_see_is_not_found(app: Bast) -> None:
    acme = await _org("acme")
    other = await _org("other")
    note = await _saved_note(acme)
    for document in (
        f"subscription {{ noteDeleted(id: {note.id}) }}",
        f"subscription {{ noteUpdated(id: {note.id}) {{ id }} }}",
        "subscription { noteDeleted(id: 999999) }",
    ):
        ctx = _subscribe_context(app, _Caller(system("t"), other))
        error = await _refusal(app, ctx, document)
        assert error.extensions == {"code": "not_found"}


async def test_a_refusing_policy_is_forbidden(app: Bast) -> None:
    org = await _org("acme")
    error = await _refusal(app, _subscribe_context(app, _Caller(system("t"), org)), "subscription { secretLeaked }")
    assert error.extensions == {"code": "forbidden"}


async def test_check_subscribe_can_be_run_again(app: Bast) -> None:
    from bast._graphql_subscriptions import check_subscribe

    acme = await _org("acme")
    other = await _org("other")
    note = await _saved_note(acme)
    ctx = _subscribe_context(app, _Caller(system("t"), acme))
    results = await _start(app, ctx, f"subscription {{ noteDeleted(id: {note.id}) }}")
    first = asyncio.ensure_future(anext(results))
    await asyncio.wait_for(ctx.stream.ready.wait(), 5)
    field = ctx.stream.field
    await check_subscribe(field, ctx.stream.arguments, _Caller(system("t"), acme))  # still allowed
    with pytest.raises(GraphQLError) as caught:
        await check_subscribe(field, ctx.stream.arguments, _Caller(system("t"), other))
    assert caught.value.extensions == {"code": "not_found"}
    ctx.stream.close()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(first, 5)


async def test_a_full_stream_refuses_more(app: Bast) -> None:
    from bast._graphql_subscriptions import SubscriptionStream

    stream = SubscriptionStream(2)
    assert stream.put(1) is True
    assert stream.put(2) is True
    assert stream.put(3) is False
    stream.close()
    assert stream.closed
    assert stream.put(4) is True  # dropped: a closed stream has nobody to slow down
    assert stream.events.qsize() == 1  # only the close marker


async def test_only_updated_rows_of_one_record_coalesce(app: Bast) -> None:
    from bast._graphql_subscriptions import SubscriptionStream

    org = await _org("acme")
    first, second = await _saved_note(org, "a"), await _saved_note(org, "b")
    caller = _Caller(system("t"), org)
    fields: dict[str, Any] = {}
    for document in (
        "subscription { noteUpdated { id } }", "subscription { noteCreated { id } }", "subscription { notePinned { id } }",
    ):
        ctx = _subscribe_context(app, caller, maxsize=3)
        results = await _start(app, ctx, document)
        pending = asyncio.ensure_future(anext(results))
        await asyncio.wait_for(ctx.stream.ready.wait(), 5)
        fields[document.split()[2]] = ctx.stream.field
        ctx.stream.close()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 5)

    stream = SubscriptionStream(3)
    stream.field = fields["noteUpdated"]
    rows = [_Row(first, caller), _Row(second, caller), _Row(first, caller), _Row(first, caller)]
    assert all(stream.put(row) for row in rows)  # the later rows of `first` replace the one waiting
    assert stream.events.qsize() == 2
    assert await stream.events.get() is rows[3]  # in the first one's place, as the newest
    assert await stream.events.get() is rows[1]
    assert stream.put(rows[0]) and stream.events.qsize() == 1  # taken: a new one waits again

    for name in ("noteCreated", "notePinned"):
        stream = SubscriptionStream(3)
        stream.field = fields[name]
        assert all(stream.put(_Row(first, caller)) for _ in range(3))
        assert stream.put(_Row(first, caller)) is False  # never coalesced: full, so the 1013 still applies


def test_the_graphql_door_does_not_import_subscriptions() -> None:
    code = "import sys, bast.graphql; assert 'bast._graphql_subscriptions' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)


async def test_model_and_event_keys_cannot_collide(app: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast._graphql_subscriptions import subscription_fields
    from bast.graphql import _Builder, served  # pyright: ignore[reportPrivateUsage]

    # A model whose plural is "event", opted into `created`, beside a declared event named "created".
    monkeypatch.setattr(_note().__bast__, "plural", "event")
    subscription("created", policy="alerts.read", field="somethingCreated")
    exposed = served(app.specs)
    fields = subscription_fields(_Builder(exposed), exposed)
    model_key, event_key = fields["noteCreated"][0].key, fields["somethingCreated"][0].key
    assert model_key != event_key
    assert (model_key, event_key) == ("model/event/created", "event/created")
