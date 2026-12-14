"""What `config/search.py` may say: the backend and the text-search language."""

from dataclasses import dataclass
from typing import Final

BACKENDS: Final = ("database", "memory")
"""The backends the `SEARCH_BACKEND` setting and `config/search.py` accept (`opensearch` arrives later)."""

LANGUAGES: Final = (
    "english", "simple", "danish", "dutch", "finnish", "french", "german", "hungarian", "italian", "norwegian",
    "portuguese", "romanian", "russian", "spanish", "swedish", "turkish",
)
"""The text-search languages: `english`, `simple` (no stemming, no stopwords), and Postgres's other stock
configurations."""


@dataclass(frozen=True)
class SearchConfig:
    """The contents of `config/search.py`."""

    backend: str | None = None
    """The backend the file names; `None` when it names none (`SEARCH_BACKEND`, when set, wins over it)."""
    language: str = "english"
    """The language the search text is stemmed and stopword-filtered in."""
