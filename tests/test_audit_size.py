"""What one entry of the audit log and the change log keeps of large values (17tnw2bwkqn): an input of up to 10,000
characters whole; of a larger one 10,000 characters, its texts and keys cut to their first 1,000; and 20 levels of
nesting of any. Each cut leaves a mark that says so. Run on every database: MySQL and MariaDB refuse JSON nested past 100
levels."""

import json
import random
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Settings, record_event
from bast._context import context, system
from bast._redaction import AuditPrivacy, kept, kept_each, redact_personal, storable
from bast.audit import AuditEntry
from bast.audit import record as record_entry
from bast.change_log import ChangeEntry
from bast.hooks import audit_record, get_hooks
from bast.jobs import run_pending
from bast.testing import ALL_DOORS, TestClient, Via
from tests.testing.conftest import built_app

APP = "tests.apps.audit_size"
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
SYSTEM = system("test")
N = 100_000
CUT = "x" * 1_000 + "... [100,000 characters]"
KEPT = 10_000
"""The most characters an entry keeps of one input, its marks included."""


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    limited = settings.model_copy(update={"rate_limit_store": "memory", "queue_driver": "memory", "realtime_max_message_bytes": 2**20})
    features = ("database", "audit", "mcp", "realtime", "rate_limits", "jobs")
    async with built_app(APP, features, tmp_path, limited) as built, TestClient(built) as c:
        yield c


async def _inputs() -> list[Any]:
    """The inputs of each entry the actions left (the limiter's own entry is "denied")."""
    async with context(actor=SYSTEM, org=None):
        return [entry.inputs for entry in await AuditEntry.query().order_by("id").get() if entry.outcome == "succeeded"]


async def _changes() -> list[ChangeEntry]:
    async with context(actor=SYSTEM, org=None):
        return list(await ChangeEntry.query().order_by("id").get())


async def _kept(client: TestClient, data: dict[str, Any], via: Via = "rest") -> Any:
    assert (await client.call("keep_data", {"data": data}, via=via)).ok() is True
    [inputs] = await _inputs()
    return inputs["data"]


def _size(value: Any) -> int:
    """The characters of `value` as JSON; one JSON writes with a backslash of its own counts once."""
    return len(json.dumps(value, ensure_ascii=False).replace("\\\\", "\\"))


# --- on every door ------------------------------------------------------------------------------------------------


@EVERY_DOOR
async def test_a_long_text_keeps_its_start_and_says_its_length(client: TestClient, via: Via) -> None:
    assert (await client.call("keep_text", {"text": "x" * N}, via=via)).ok() is True
    assert await _inputs() == [{"text": CUT}]


@EVERY_DOOR
async def test_every_call_over_a_pass_limit_is_cut(client: TestClient, via: Via) -> None:
    for _ in range(3):
        assert (await client.call("keep_limited", {"text": "x" * N}, via=via)).ok() is True
    assert await _inputs() == [{"text": CUT}] * 3


@EVERY_DOOR
async def test_an_input_keeps_ten_thousand_characters_whatever_its_shape(client: TestClient, via: Via) -> None:
    shapes: list[dict[str, Any]] = [
        {"v": ["x"] * (N // 4)},
        {"v": {"w": [{"y": "x" * N}] * 5}},
        {f"k{number:05}": "x" for number in range(N // 13)},
        {"v": [{"sku": f"s{number}", "qty": number} for number in range(5_000)]},
        {"v": [[[]]] * 20_000},
        {"k" * N: 1},
    ]
    for shape in shapes:
        assert (await client.call("keep_data", {"data": shape}, via=via)).ok() is True
    sizes = [_size(inputs["data"]) for inputs in await _inputs()]
    assert len(sizes) == len(shapes) and max(sizes) <= KEPT, sizes


async def test_a_job_leaves_a_cut_entry_too(client: TestClient) -> None:
    async with context(actor=SYSTEM, org=None):
        await sys.modules[APP].ImportText.dispatch(text="x" * N)
    assert await run_pending() == 1
    assert await _inputs() == [{"text": CUT}]


@pytest.mark.parametrize(("action", "outcome"), [("deny_text", "denied"), ("fail_text", "failed")])
async def test_a_call_that_does_not_succeed_leaves_a_cut_entry_too(client: TestClient, action: str, outcome: str) -> None:
    response = await client.rest.post(f"/api/{action.replace('_', '-')}", json={"text": "x" * N})
    assert response.status_code == (403 if outcome == "denied" else 500), response.text
    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action=action).get()
    assert (entry.outcome, entry.inputs) == (outcome, {"text": CUT})


# --- what is kept, and the marks ----------------------------------------------------------------------------------


async def test_an_input_that_fits_is_kept_whole(client: TestClient) -> None:
    data = {"text": "x" * 5_000, "k" * 2_000: [1, 1.5, None, True, "é" * 1_000], "lines": [{"sku": f"s{n}", "qty": n} for n in range(20)]}
    assert await _kept(client, data) == data


@EVERY_DOOR
async def test_ten_thousand_characters_are_whole_and_one_more_is_cut(client: TestClient, via: Via) -> None:
    for length in (10_000, 10_001):
        assert (await client.call("keep_text", {"text": "x" * length}, via=via)).ok() is True
    assert await _inputs() == [{"text": "x" * 10_000}, {"text": "x" * 1_000 + "... [10,001 characters]"}]


async def test_a_text_of_a_large_input_is_cut_though_it_would_fit_alone(client: TestClient) -> None:
    kept = await _kept(client, {"text": "y" * 2_000, "padding": "x" * N, "short": "y" * 1_000})
    assert kept == {"text": "y" * 1_000 + "... [2,000 characters]", "padding": CUT, "short": "y" * 1_000}


async def test_long_keys_are_cut_and_none_is_lost(client: TestClient) -> None:
    data = {"k" * 6_000 + end: end for end in "ab"}
    cut = "k" * 1_000 + "... [6,001 characters]"
    assert await _kept(client, data) == {cut: "a", f"{cut} (2)": "b"}


async def test_a_long_list_says_how_many_items_are_left_out(client: TestClient) -> None:
    kept = (await _kept(client, {"v": list(range(10_000, 30_000))}))["v"]
    *items, mark = kept
    assert items == list(range(10_000, 10_000 + len(items))) and len(items) > 1_000
    assert mark == f"[{20_000 - len(items):,} more items]"


async def test_a_long_mapping_says_how_many_keys_are_left_out(client: TestClient) -> None:
    sent = {f"k{number}": number for number in range(20_000)}
    kept = await _kept(client, sent)
    mark = kept.pop("[more]")
    assert mark == f"{20_000 - len(kept):,} more keys"
    assert list(kept.items()) == list(sent.items())[: len(kept)] and len(kept) > 500


async def test_the_mark_takes_no_real_keys_place(client: TestClient) -> None:
    sent = {"[more]": "sent", **{f"k{number}": number for number in range(20_000)}}
    kept = await _kept(client, sent)
    assert kept["[more]"] == "sent"
    assert kept["[more] (2)"].endswith(" more keys")


async def test_one_left_out_is_not_plural(client: TestClient) -> None:
    kept = await _kept(client, {"v": [*("x" * 1_000 for _ in range(9)), 1.5, "x" * 1_000]})
    assert kept["v"][-1] == "[1 more item]"


async def test_a_long_text_hides_no_short_value_beside_it(client: TestClient) -> None:
    assert await _kept(client, {"padding": "x" * N, "amount": 5}) == {"padding": CUT, "amount": 5}


async def test_each_input_has_its_own_limit(client: TestClient) -> None:
    sent = {"first": {"v": ["x" * 900] * 50}, "second": {"v": ["y" * 900] * 5}}
    assert (await client.call("keep_two", sent, via="rest")).ok() is True
    [inputs] = await _inputs()
    assert inputs["second"] == sent["second"]
    assert _size(inputs["first"]) <= KEPT


def _nested(levels: int) -> Any:
    value: Any = "deepest"
    for _ in range(levels):
        value = {"v": value}
    return value


async def test_nesting_stops_at_twenty_levels(client: TestClient) -> None:
    whole, deep = _nested(20), _nested(21)
    for data in (whole, deep):
        assert (await client.call("keep_data", {"data": data}, via="rest")).ok() is True
    kept, cut = [inputs["data"] for inputs in await _inputs()]
    assert kept == whole
    for _ in range(20):
        cut = cut["v"]
    assert cut == "[nested too deep]"


async def test_nesting_the_database_refuses_still_leaves_both_entries(client: TestClient) -> None:
    assert (await client.call("note_data", {"data": _nested(150)}, via="internal")).ok() is True
    assert "[nested too deep]" in json.dumps(await _inputs())
    [entry] = await _changes()
    assert "[nested too deep]" in json.dumps(entry.metadata)


# --- never splitting what stands for something else ---------------------------------------------------------------


@pytest.mark.parametrize("before", [994, 995, 998, 999])
async def test_an_escape_is_never_split(client: TestClient, before: int) -> None:
    """2,000 NULs are 12,000 characters as they are stored, which is what counts."""
    sent = "x" * before + "\x00" * 2_000
    assert (await client.call("keep_text", {"text": sent}, via="rest")).ok() is True
    [inputs] = await _inputs()
    kept = "x" * before + "\\u0000" * (1_000 - before)
    assert inputs == {"text": f"{kept}... [{before + 2_000:,} characters]"}


async def test_a_masked_value_is_masked_before_the_cut_and_never_split(client: TestClient) -> None:
    data = {
        "email": "a" * 2_000 + "@example.com",
        "password": "p" * 2_000,
        "deep": {"email": "b@" + "d" * 2_000},
        "padding": "x" * N,
    }
    kept = await _kept(client, data)
    assert (kept["email"], kept["password"]) == ("a***@example.com", "[redacted]")
    assert kept["deep"]["email"] == "***dd"  # no domain is that long, so it is masked as text


async def test_a_digest_is_of_the_whole_value_in_both_logs(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The digest the docs tell an app to search for."""
    policy = AuditPrivacy(keys={"tax_id": "hash", "nick": "mask"}, hash_key=b"k" * 32)
    monkeypatch.setattr(get_hooks(), "audit_privacy", policy)
    sent = {"tax_id": "t" * 5_000 + "!", "nick": "n" * 5_000 + "zz", "padding": "x" * N}
    searched = audit_record(actor=SYSTEM, organization_id=None, action="a", via="internal", outcome="succeeded", inputs=sent)
    stored = {"tax_id": searched.inputs["tax_id"], "nick": "***zz", "padding": CUT}
    assert stored["tax_id"].startswith("hmac:")
    await record_entry(
        ctx_actor=SYSTEM, organization_id=None, action="import", via="internal", record_id=None, inputs=sent, outcome="succeeded"
    )
    async with context(actor=SYSTEM, org=None):
        await record_event("data.noted", after=sent, metadata=sent)
        await sys.modules[APP].Sheet(data=sent).save()
    assert (await _inputs())[0] == stored
    event, row = await _changes()
    assert (event.changes["after"], event.metadata, row.changes["after"]["data"]) == (stored, stored, stored)


def test_a_domain_is_at_most_253_characters() -> None:
    policy = AuditPrivacy(keys={"email": "mask"})
    for length, masked in ((253, "a***@" + "d" * 253), (254, "***dd")):
        assert redact_personal({"email": "ada@" + "d" * length}, policy) == {"email": masked}


# --- the change log, and entries of the app's own code ------------------------------------------------------------


async def test_an_event_keeps_as_much_of_each_mapping(client: TestClient) -> None:
    many = {f"k{number}": number for number in range(20_000)}
    async with context(actor=SYSTEM, org=None):
        await record_event("data.noted", after=many, metadata={"k" * N: 1, "v": "x" * N})
    [entry] = await _changes()
    assert entry.changes["after"]["[more]"].endswith(" more keys")
    assert entry.metadata == {"k" * 1_000 + "... [100,000 characters]": 1, "v": CUT}
    assert max(_size(part) for part in (*entry.changes.values(), entry.metadata)) <= KEPT


async def test_a_change_past_the_cut_is_still_a_change(client: TestClient) -> None:
    async with context(actor=SYSTEM, org=None):
        await record_event("data.noted", before={"v": "x" * N}, after={"v": "x" * N + "y"})
    [entry] = await _changes()
    assert entry.changes == {"before": {"v": CUT}, "after": {"v": "x" * 1_000 + "... [100,001 characters]"}}


async def test_a_json_column_is_cut_and_a_change_past_the_cut_recorded(client: TestClient) -> None:
    many = {f"k{number}": number for number in range(5_000)}
    async with context(actor=SYSTEM, org=None):
        sheet = sys.modules[APP].Sheet(data=many)
        await sheet.save()
        sheet.data = {**many, "k4999": -1}
        await sheet.save()
    created, updated = await _changes()
    kept_data = created.changes["after"]["data"]
    assert kept_data["[more]"].endswith(" more keys") and 9_000 < _size(kept_data) <= KEPT
    assert updated.changes == {"before": {"data": kept_data}, "after": {"data": kept_data}}


async def test_an_entry_the_app_records_is_cut(client: TestClient) -> None:
    many = {f"k{number}": "x" * 900 for number in range(100)}
    await record_entry(
        ctx_actor=SYSTEM, organization_id=None, action="import", via="internal", record_id=None, inputs=many, outcome="succeeded"
    )
    [inputs] = await _inputs()
    assert inputs["[more]"].endswith(" more keys") and _size(inputs) <= KEPT


async def test_a_callers_keys_under_one_name_share_one_limit(client: TestClient) -> None:
    """What the docs tell an app that builds an entry of its own to do."""
    sink = get_hooks().audit
    assert sink is not None
    many = {f"k{number}": number for number in range(20_000)} | {"k" * N: 1}
    await sink.record(
        audit_record(actor=SYSTEM, organization_id=None, action="a", via="internal", outcome="succeeded", inputs={"payload": many})
    )
    [inputs] = await _inputs()
    assert inputs["payload"]["[more]"].endswith(" more keys") and _size(inputs["payload"]) <= KEPT


async def test_an_audit_sink_of_the_apps_own_gets_the_whole_input(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    sink = get_hooks().audit
    assert sink is not None
    record = type(sink).record

    async def spy(self: Any, entry: Any) -> None:
        seen.append(entry.inputs)
        await record(self, entry)

    monkeypatch.setattr(type(sink), "record", spy)
    assert (await client.call("keep_text", {"text": "x" * N}, via="rest")).ok() is True
    assert seen == [{"text": "x" * N}]
    assert await _inputs() == [{"text": CUT}]


# --- the work stops at the limit ----------------------------------------------------------------------------------


def test_the_cut_reads_no_more_than_it_keeps() -> None:
    read = 0

    class Counted(list[Any]):
        def __iter__(self) -> Any:
            nonlocal read
            for item in super().__iter__():
                read += 1
                yield item

    kept = kept_each({"v": Counted(range(1_000_000))})
    assert read < 10_000
    assert kept["v"][-1].endswith(" more items]")


# --- the count ----------------------------------------------------------------------------------------------------


def _levels(value: Any) -> int:
    inner = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return isinstance(value, dict | list) + max(map(_levels, inner), default=0)


@pytest.mark.parametrize(
    "around",
    [lambda text: [text], lambda text: {"k": text}, lambda text: [1.5, None, True, {"a": [], "b": [{}, -7]}, text]],
    ids=["list", "mapping", "mixed"],
)
def test_the_limit_is_exact_for_a_list_and_a_mapping(around: Any) -> None:
    fits = around("x" * (KEPT - _size(around(""))))
    assert _size(fits) == KEPT
    assert kept(fits) == fits
    over = around("x" * (KEPT + 1 - _size(around(""))))
    assert "characters]" in json.dumps(kept(over))


def test_a_nested_list_or_mapping_keeps_what_fits() -> None:
    inner = kept({"v": {f"k{number}": number for number in range(20_000)}, "after": 1})
    assert inner["[more]"] == "1 more key" and inner["v"]["[more]"].endswith(" more keys")
    assert 9_800 < _size(inner) <= KEPT


def test_the_room_held_for_marks_is_given_back() -> None:
    for small in ({"a": 1}, [1], {}, []):
        assert 9_800 < _size(kept([small] * 5_000)) <= KEPT, small


def test_a_key_that_does_not_fit_is_counted_as_left_out() -> None:
    assert kept({"\0" * 1_000: "\0" * 1_000, "a": 1}) == {"[more]": "2 more keys"}


def test_a_number_kept_as_text_is_cut_as_a_text() -> None:
    digits = kept([10**4_000] * 3)
    assert digits == ["1" + "0" * 999 + "... [4,001 characters]"] * 3


def _shape(choose: random.Random, level: int = 0) -> Any:
    kind = choose.choice(["text", "number", "list", "mapping"] if level < 25 else ["number"])
    if kind == "text":
        return choose.choice(["x", "\0", "\ud800", "é"]) * choose.choice([0, 1, 40, 999, 1_000, 1_001, 12_000])
    if kind == "number":
        return choose.choice([0, 1.5, None, True, float("nan"), 10**400])
    many = choose.choice([0, 1, 1, 2, 5, 60])
    inner = [_shape(choose, level + 1 if many < 5 else 25) for _ in range(many)]
    if kind == "list":
        return inner
    return {choose.choice(["k", "[more]", "\0", "k" * 1_200]) + str(number): item for number, item in enumerate(inner)}


def test_no_shape_passes_the_limit_and_what_fits_is_untouched() -> None:
    cut = whole = 0
    for seed in range(3_000):
        value = _shape(random.Random(seed))
        left, plain = kept(value), storable(value)
        assert _size(left) <= KEPT + 2 and _levels(left) <= 20, seed
        if _size(plain) <= KEPT and _levels(plain) <= 20:
            whole += 1
            assert left == plain, seed
        elif _size(plain) > KEPT + 2:
            cut += 1
            assert left != plain, seed
    assert cut > 100 and whole > 100, (cut, whole)
