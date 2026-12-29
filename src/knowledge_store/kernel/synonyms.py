"""A collection's synonyms: other names a text may use, and the few that are the same entity.

Two uses with different strictness:

expansions   term -> other names for it. Shown to the extractor and used to search with: a wrong one costs a
             little relevance and does no lasting harm.
equivalences (root class, term) -> the preferred name. Used for identity: an entity of that class named
             term is the entity named prefer. A wrong one merges two things, so only pairs a person has
             checked go here, and a class is always named, since an abbreviation can mean different
             things in different classes.

Matching uses the same identity words as node identity (names.py), so case, plurals and "&" do not matter.
"""

from __future__ import annotations

import hashlib
import json
import re

from knowledge_store.kernel.names import identity_words, is_abbreviation


def _key(text: str) -> str:
    return " ".join(identity_words(text))


class Synonyms:
    def __init__(self, data: dict):
        if not isinstance(data, dict) or not all(
                isinstance(t, list) for t in (data.get("expansions") or {}).values()) or not all(
                isinstance(e, dict) and {"class", "term", "prefer"} <= e.keys() for e in data.get("equivalences") or []):
            raise ValueError('a synonyms list is {"expansions": {term: [names]}, "equivalences": [{class, term, prefer}]}')
        self.data = data
        self._expansions = {k: (term, tuple(targets)) for term, targets in (data.get("expansions") or {}).items()
                            if (k := _key(term))}
        self._equivalences = {(e["class"], _key(e["term"])): e["prefer"] for e in data.get("equivalences") or []}
        # a term that is the initials of one of its names also stands for that name written out, so a question
        # that spells it out is searched by the abbreviation the passages may use
        self._reverse: dict[str, tuple[str, list[str]]] = {}
        for term, targets in (data.get("expansions") or {}).items():
            for target in targets:
                if is_abbreviation(term, target) and (k := _key(target)):
                    self._reverse.setdefault(k, (target, []))[1].append(term)

    def __eq__(self, other) -> bool:
        return isinstance(other, Synonyms) and self.data == other.data

    def __hash__(self) -> int:
        return hash(self.fingerprint)

    @property
    def fingerprint(self) -> str:
        """A hash of the content, recorded beside what was made with it."""
        return hashlib.sha256(json.dumps(self.data, sort_keys=True).encode()).hexdigest()[:16]

    def canonical(self, root_class: str, name: str) -> str:
        """The preferred name when name is an equivalence of the class, else name itself."""
        return self._equivalences.get((root_class, _key(name)), name)

    def expand(self, text: str) -> list[str]:
        """The other names for every term that appears in text as whole words, in the list's order."""
        return [name for _, name in self.found(text)]

    def queries(self, text: str) -> list[str]:
        """text again with each matching term replaced by one of its other names (appended when the term is
        only matched by identity, as a plural is), so an extra search is by the name the passages may use."""
        return [self._swap(text, term, name) for term, name in self.found(text)]

    def precise(self, text: str) -> list[str]:
        """The abbreviation or the full name for every name in text that has one: the same thing written the
        other way, safe to add to the query beside the name already in it."""
        return [name for _, name, exact in self._pairs(text) if exact]

    def loose(self, text: str) -> list[tuple[str, str]]:
        """(other name, text with the term swapped for it) for the looser synonyms: a related name, not the same one."""
        return [(name, self._swap(text, term, name)) for term, name, exact in self._pairs(text) if not exact]

    @staticmethod
    def _swap(text: str, term: str, name: str) -> str:
        swapped, n = re.subn(rf"(?<!\w){re.escape(term)}(?!\w)", lambda _: name, text, flags=re.IGNORECASE)
        return swapped if n else f"{text} {name}"

    def found(self, text: str) -> list[tuple[str, str]]:
        return [(term, name) for term, name, _ in self._pairs(text)]

    def _pairs(self, text: str) -> list[tuple[str, str, bool]]:
        """(term in text, other name, whether the two are one name and its initials), in the list's order."""
        hay = f" {_key(text)} "
        out: list[tuple[str, str, bool]] = []
        for key, (term, targets) in self._expansions.items():
            if f" {key} " in hay:
                out += [(term, t, is_abbreviation(term, t)) for t in targets
                        if _key(t) != key and t not in (n for _, n, _ in out)]
        for key, (target, terms) in self._reverse.items():
            if f" {key} " in hay:
                out += [(target, t, True) for t in terms if t not in (n for _, n, _ in out)]
        return out
