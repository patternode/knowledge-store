"""Which entities a text names, by whole words.

A name is found in a text when it appears as whole words and has a word of three letters or more. The link step
(extraction/slices/link_mentions.py) applies this to every passage.

Pure: no I/O and no environment.
"""

from __future__ import annotations

import re
from typing import Iterable

MIN_WORD = 3  # a name needs a word this long: "QA" or "of" alone is not a name


def tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def keep_best(found: list[tuple]) -> list:
    """The names a text holds, longest and best connected first, leaving out a name that sits inside a longer
    one already kept unless its entity has more links ("Level 5" inside "Level 5 approval"). Each item of found is
    (word count, links, normalised name, entity id, payload); the payloads kept are returned in order."""
    found = sorted(found, key=lambda x: (-x[0], -x[1], x[2], x[3]))
    kept, names = [], []
    for _, links, name, _, payload in found:
        covering = [n for m, n in names if f" {name} " in f" {m} "]
        if covering and links <= max(covering):
            continue
        names.append((name, links))
        kept.append(payload)
    return kept


class Names:
    """The names of a set of entities, looked up by their words. rows are (entity id, links, [(name, public)]):
    public says a public caller may know the entity by that name."""

    def __init__(self, rows: Iterable[tuple[str, int, list[tuple[str, bool]]]]):
        self.by_name: dict[tuple[str, ...], dict[str, bool]] = {}
        self.links: dict[str, int] = {}
        self.first: set[str] = set()
        self.longest = 0
        for eid, links, names in rows:
            self.links[eid] = links
            for name, public in names:
                words = tuple(tokens(name))
                if not words or not any(len(w) >= MIN_WORD for w in words):
                    continue
                held = self.by_name.setdefault(words, {})
                held[eid] = public or held.get(eid, False)
                self.first.add(words[0])
                self.longest = max(self.longest, len(words))


def named_in(names: Names, words: list[str], *, public_only: bool = False) -> list[tuple[str, int]]:
    """(entity id, times named) for the entities a text of these words names, after keep_best. public_only
    counts only the names a public caller may know, for the text of a public document."""
    found: dict[str, tuple[int, tuple[str, ...]]] = {}
    for i, w in enumerate(words):
        if w not in names.first:
            continue
        for n in range(1, min(names.longest, len(words) - i) + 1):
            held = names.by_name.get(tuple(words[i:i + n]))
            if not held:
                continue
            for eid, public in held.items():
                if public_only and not public:
                    continue
                count, best = found.get(eid, (0, ()))
                found[eid] = (count + 1, best if len(best) >= n else tuple(words[i:i + n]))
    return keep_best([(len(best), names.links[eid], " ".join(best), eid, (eid, count))
                      for eid, (count, best) in found.items()])
