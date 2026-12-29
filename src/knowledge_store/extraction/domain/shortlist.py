"""Which entities already in the graph a document names, for the extractor to reuse.

The extractor sees one document, so a thing another document already holds is declared again under whatever
name this one uses, and the two nodes split its facts. The shortlist gives the extractor the existing entities
whose names this document's words contain, so it can refer to one instead.

Matching is on whole words, with the identity rules of names.py, so a plural or "&" still finds the entity. A
longer name ranks before a shorter one (it is the more specific), then the entity held by more documents, and
the list is capped: the cap is the prompt's cost.
"""

from __future__ import annotations

from collections import defaultdict

from knowledge_store.kernel.names import identity_words

MIN_CHARS = 3  # a shorter name is too often an ordinary word


class EntityIndex:
    def __init__(self, entities: list[dict]):
        """entities: {"id", "names", "docs": how many documents hold it, ...}; pick returns these rows."""
        self._by_first: dict[str, list[tuple[str, dict]]] = defaultdict(list)
        for e in entities:
            for name in dict.fromkeys(e["names"]):
                words = identity_words(name)
                key = " ".join(words)
                if words and len(key) >= MIN_CHARS:
                    self._by_first[words[0]].append((key, e))

    def pick(self, text: str, cap: int) -> list[dict]:
        words = identity_words(text)
        hay = f" {' '.join(words)} "
        found: dict[str, tuple[int, int, dict]] = {}
        for first in set(words):
            for key, e in self._by_first.get(first, ()):
                if f" {key} " in hay:
                    n = len(key.split())
                    best = found.get(e["id"])
                    if best is None or n > best[0]:
                        found[e["id"]] = (n, e["docs"], e)
        ranked = sorted(found.values(), key=lambda t: (-t[0], -t[1], t[2]["id"]))
        return [e for *_, e in ranked[:cap]]
