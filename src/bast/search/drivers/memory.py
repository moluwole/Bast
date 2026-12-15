"""The `memory` search backend: an index in this process only (tests, development), lost when it stops.

Entries are kept per (model, organization). An entry matches when every word and every phrase of the query is in
its text, read the way snippets read it (`bast.search.snippets`): casefolded words, a word matching a term it equals
or, for a term of 4 or more characters, one it starts with; a phrase's words next to each other, in order, within
one weight class. The score is the matched words counted in each weight class, weighted 4, 3, 2 and 1 from class 1
down. It is an external driver: Bast applies a context's changes once it commits, and re-loads every hit through
the model's scoped query."""

from collections.abc import Mapping, Sequence
from typing import ClassVar, Final, Literal

from bast.search.drivers import Candidate, Entry, EntryKey
from bast.search.snippets import MIN_PREFIX_TERM
from bast.search.terms import Terms, word_spans

CLASS_WEIGHTS: Final = (4.0, 3.0, 2.0, 1.0)
"""What a matched word in weight class 1 to 4 adds to an entry's score."""
MAX_FACET_VALUES: Final = 50


def _matches(word: str, term: str) -> bool:
    return word == term or (len(term) >= MIN_PREFIX_TERM and word.startswith(term))


def _has_phrase(words: Sequence[str], phrase: Sequence[str]) -> bool:
    size = len(phrase)
    return any(
        all(_matches(words[start + n], phrase[n]) for n in range(size)) for start in range(len(words) - size + 1)
    )


def _score(entry: Entry, terms: Terms) -> float | None:
    """`entry`'s score for `terms`, or None when a word or phrase is missing from it."""
    classes = [[word for _, _, word in word_spans(text)] if text else [] for text in entry.texts]
    score = 0.0
    for term in terms.words:
        found = False
        for weight, words in zip(CLASS_WEIGHTS, classes):
            count = sum(1 for word in words if _matches(word, term))
            if count:
                found = True
                score += weight * count
        if not found:
            return None
    for phrase in terms.phrases:
        if not any(_has_phrase(words, phrase) for words in classes):
            return None
        score += sum(weight for weight, words in zip(CLASS_WEIGHTS, classes) if _has_phrase(words, phrase))
    return score


def _facet_key(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class MemoryDriver:
    """The `memory` backend's index: in-process dicts, one per (model, organization)."""

    kind: ClassVar[Literal["external"]] = "external"

    def __init__(self) -> None:
        self._entries: dict[tuple[str, int | None], dict[EntryKey, Entry]] = {}
        self._organization: dict[EntryKey, int | None] = {}

    def _discard(self, key: EntryKey) -> None:
        if key in self._organization:
            organization = self._organization.pop(key)
            self._entries[(key.model, organization)].pop(key, None)

    async def index(self, entries: Sequence[Entry]) -> None:
        for entry in entries:
            self._discard(entry.key)
            self._entries.setdefault((entry.model, entry.organization_id), {})[entry.key] = entry
            self._organization[entry.key] = entry.organization_id

    async def remove(self, keys: Sequence[EntryKey]) -> None:
        for key in keys:
            self._discard(key)

    async def highest_id(self, model: str, organization_id: int | None) -> int | None:
        return max((key.record_id for key in self._entries.get((model, organization_id), {})), default=None)

    async def clear(self, model: str, organization_id: int | None, *, through_id: int | None = None) -> None:
        partition = self._entries.get((model, organization_id), {})
        for key in [key for key in partition if through_id is None or key.record_id <= through_id]:
            del partition[key]
            del self._organization[key]

    def _matched(
        self, model: str, terms: Terms, organization_id: int | None, filters: Mapping[str, object]
    ) -> list[tuple[float, Entry]]:
        """Each record's best matching entry, best first (ties by record id)."""
        best: dict[int, tuple[float, Entry]] = {}
        for entry in self._entries.get((model, organization_id), {}).values():
            if any(entry.values.get(column) != value for column, value in filters.items()):
                continue
            score = _score(entry, terms)
            if score is None:
                continue
            kept = best.get(entry.record_id)
            if kept is None or (-score, entry.source, entry.passage) < (-kept[0], kept[1].source, kept[1].passage):
                best[entry.record_id] = (score, entry)
        return sorted(best.values(), key=lambda item: (-item[0], item[1].record_id))

    async def query(
        self,
        model: str,
        terms: Terms,
        organization_id: int | None,
        filters: Mapping[str, object],
        limit: int,
        offset: int,
    ) -> list[Candidate]:
        ranked = self._matched(model, terms, organization_id, filters)[offset : offset + limit]
        return [Candidate(e.record_id, score, e.source, e.passage, e.texts) for score, e in ranked]

    async def facets(
        self,
        model: str,
        terms: Terms,
        organization_id: int | None,
        filters: Mapping[str, object],
        fields: Mapping[str, str],
    ) -> dict[str, dict[str, int]]:
        matched = [entry for _, entry in self._matched(model, terms, organization_id, filters)]
        counts: dict[str, dict[str, int]] = {}
        for name, column in fields.items():
            tally: dict[object, int] = {}
            for entry in matched:
                value = entry.values.get(column)
                if value is not None:
                    tally[value] = tally.get(value, 0) + 1
            ordered = sorted(tally.items(), key=lambda item: (-item[1], item[0]))[:MAX_FACET_VALUES]
            counts[name] = {_facet_key(value): count for value, count in ordered}
        return counts
