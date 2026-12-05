import pytest

from bast.testing import TestClient, assert_audited, assert_not_audited


# --8<-- [start:audited]
async def test_writing_a_memo_is_audited(client: TestClient) -> None:
    ada = await client.users.create(email="ada@example.com", org="Acme")

    await client.as_user(ada).call("write_memo", {"text": "Order paper"}, via="rest")

    await assert_audited(action="write_memo", actor=ada, via="rest")
# --8<-- [end:audited]


# --8<-- [start:filters]
async def test_audit_filters(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(email="ada@example.com", org=acme)
    key = await client.api_keys.create(org=acme, role="member")
    await client.as_user(ada).call("write_memo", {"text": "One"}, via="rest")
    await client.as_api_key(key).call("write_memo", {"text": "Two"}, via="graphql")

    await assert_audited(action="write_memo", count=2)  # exactly two entries
    await assert_audited(action="write_memo", actor=key, via="graphql", org=acme)
    entries = await assert_audited(action="write_memo", actor=ada, record_id=1)
    assert entries[0].outcome == "succeeded"  # the entries found come back
# --8<-- [end:filters]


# --8<-- [start:denied]
async def test_a_refused_call_is_audited_as_denied(client: TestClient) -> None:
    bob = await client.users.create(email="bob@example.com", org="Acme", role="member")
    memo = (await client.as_user(bob).call("write_memo", {"text": "Order paper"})).ok()

    refused = await client.as_user(bob).call("approve_memo", {"memo_id": memo["id"]})

    assert refused.failed_with("forbidden")
    await assert_audited(action="approve_memo", outcome="denied", actor=bob)
    await assert_not_audited(action="approve_memo", outcome="succeeded")
    with pytest.raises(AssertionError):
        await assert_audited(action="approve_memo")  # `succeeded` is the default outcome
# --8<-- [end:denied]


# --8<-- [start:not-audited]
async def test_reading_is_not_audited(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))

    (await ada.call("list_memos")).ok()

    await assert_not_audited(action="list_memos")  # any outcome
# --8<-- [end:not-audited]
