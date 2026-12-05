import httpx

from bast import Action, Context

from models.notes import Note


def quotes_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="https://quotes.example.com", timeout=5)


class QuoteNote(Action):
    """Look up a quote to go with a note."""

    policy = "notes.get"
    mutates = False

    async def handle(self, ctx: Context, note: Note) -> dict[str, str]:
        async with quotes_client() as client:
            response = await client.get("/random", params={"topic": note.title})
        response.raise_for_status()
        return {"quote": response.json()["text"]}
