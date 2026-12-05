from bast.testing import TestClient


# --8<-- [start:api-key]
async def test_an_api_key_calls_as_itself(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    key = await client.api_keys.create(org=acme, role="member")

    memo = (await client.as_api_key(key).call("write_memo", {"text": "From a key"}, via="tool")).ok()

    assert memo["author_id"] == str(key.model.id)
# --8<-- [end:api-key]


# --8<-- [start:roles]
async def test_only_owners_and_admins_approve(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    owner = client.as_user(await client.users.create(email="ada@example.com", org=acme, role="owner"), acme)
    member = client.as_user(await client.users.create(email="bob@example.com", org=acme, role="member"), acme)
    memo = (await member.call("write_memo", {"text": "Order paper"})).ok()

    assert (await member.call("approve_memo", {"memo_id": memo["id"]})).failed_with("forbidden")
    assert (await owner.call("approve_memo", {"memo_id": memo["id"]})).ok()["approved"] is True
# --8<-- [end:roles]


# --8<-- [start:anonymous]
async def test_nobody_signed_out_writes(client: TestClient) -> None:
    for via in ("rest", "graphql", "tool", "internal"):
        refused = await client.anonymous().call("write_memo", {"text": "Hello"}, via=via)
        assert refused.failed_with("forbidden")
# --8<-- [end:anonymous]


# --8<-- [start:with-headers]
async def test_a_forged_token_is_refused(client: TestClient) -> None:
    forged = client.with_headers({"Authorization": "Bearer not-a-token"})

    refused = await forged.call("write_memo", {"text": "Hello"}, via="rest")

    assert refused.failed_with("unauthenticated")
# --8<-- [end:with-headers]


# --8<-- [start:other-org]
async def test_a_user_cannot_name_an_organization_they_are_not_in(client: TestClient) -> None:
    ada = await client.users.create(email="ada@example.com", org="Acme")
    beta = await client.orgs.create("Beta")

    refused = await client.as_user(ada).in_org(beta).call("list_memos")

    assert refused.failed_with("forbidden")
# --8<-- [end:other-org]


# --8<-- [start:per-call-headers]
async def test_a_header_on_one_request_wins(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))

    response = await ada.rest.get("/api/memos", headers={"Authorization": "Bearer not-a-token"})

    assert response.status_code == 401
# --8<-- [end:per-call-headers]
