import httpx

PASSWORD = "correct horse battery"


async def register(client: httpx.AsyncClient, email: str, organization: str) -> dict[str, str]:
    """Register a user with a new organization; return the headers that act as them in it."""
    response = await client.post(
        "/api/auth/register",
        json={"email": email, "password": PASSWORD, "name": email.split("@")[0], "organization_name": organization},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    return {"Authorization": f"Bearer {body['access_token']}", "X-Organization": str(body["organization_id"])}
