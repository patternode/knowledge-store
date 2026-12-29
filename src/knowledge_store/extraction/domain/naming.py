"""Which entity a name is: the last part of an entity's IRI, as the collection's rule makes it.

`exact` (the default) treats a name as its lower-case letters and digits, so "Site" and "Sites" are two entities.
`words` reduces it to the words that matter (kernel/names.py), so plurals, articles, "&" and a bracketed
abbreviation make no difference. Either way, a synonym the collection lists as the same entity counts as its
preferred name first.

The rule is part of every stored graph. After changing it, or the equivalences, regraph moves the stored graphs over;
until then new documents and old ones name the same thing differently.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from knowledge_store.kernel.names import identity_words
from knowledge_store.kernel.synonyms import Synonyms

RULES = ("exact", "words")
MAX_SLUG = 80


@dataclass(frozen=True)
class Naming:
    rule: str = "exact"
    synonyms: Synonyms | None = None

    def __post_init__(self):
        if self.rule not in RULES:
            raise ValueError(f"extraction.names is one of {', '.join(RULES)}, not {self.rule!r}")

    def slug(self, root_class: str, name: str) -> str:
        if self.synonyms:
            name = self.synonyms.canonical(root_class, name)
        text = " ".join(identity_words(name)) if self.rule == "words" else name.lower()
        s = re.sub(r"[^0-9a-z]+", "-", text).strip("-")
        return s[:MAX_SLUG] or hashlib.sha1(name.encode(), usedforsecurity=False).hexdigest()[:12]

    def stamp(self) -> dict:
        """What a run's record says about the rule, when it is not the default."""
        return ({"names": self.rule} if self.rule != "exact" else {}) | (
            {"synonyms": self.synonyms.fingerprint} if self.synonyms else {})
