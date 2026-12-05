import httpx
import pytest

from actions import quote
from bast.testing import TestClient

from tests.helpers import make_note, sign_up


async def test_an_external_call_is_replaced_by_a_mock(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    ada, _acme = await sign_up(client, "ada@example.com", "Acme")
    note_id = await make_note(ada, "Plan")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"text": "A plan is a guess"})

    monkeypatch.setattr(
        quote,
        "quotes_client",
        lambda: httpx.AsyncClient(base_url="https://quotes.example.com", transport=httpx.MockTransport(handler)),
    )

    result = await ada.call("quote_note", {"note_id": note_id})

    assert result.ok() == {"quote": "A plan is a guess"}
    assert str(seen[0].url) == "https://quotes.example.com/random?topic=Plan"
