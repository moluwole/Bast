from bast.testing import CapturedEvents, TestClient, captured_events


# --8<-- [start:events]
async def test_approving_a_memo_emits_an_event(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))
    memo = (await ada.call("write_memo", {"text": "Order paper"})).ok()

    with captured_events() as events:
        await ada.call("approve_memo", {"memo_id": memo["id"]})

    approved = events.assert_emitted("memo.approved", where=lambda payload: payload.id == memo["id"])
    assert approved.approved is True
    events.assert_not_emitted("memo.rejected")
# --8<-- [end:events]


# --8<-- [start:fixture]
async def test_the_events_fixture(client: TestClient, events: CapturedEvents) -> None:  # `events` is recorded for the whole test
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))
    memo = (await ada.call("write_memo", {"text": "Order paper"})).ok()

    await ada.call("approve_memo", {"memo_id": memo["id"]})

    assert "memo.approved" in events.names
# --8<-- [end:fixture]
