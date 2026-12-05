from bast.testing import TestClient


async def test_a_memo_without_the_plugin(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))

    memo = (await ada.call("write_memo", {"text": "Order paper"})).ok()

    assert memo["text"] == "Order paper"
