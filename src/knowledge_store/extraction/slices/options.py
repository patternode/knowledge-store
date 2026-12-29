"""How a collection's documents are extracted, from its `extraction` setting and its synonyms list.

Every option is off unless the collection sets it, and then extraction does what it always did.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from knowledge_store.extraction.domain.naming import Naming
from knowledge_store.platform_services import Store, get_if_present, layout, load_profile

GUIDANCE = ("standard", "detailed")


@dataclass(frozen=True)
class Options:
    naming: Naming = Naming()
    reuse_entities: int = 0        # how many entities of other documents one document may be offered; 0 is none
    link_mentions: bool = False    # tie entities to passages that name them and state no fact of theirs
    guidance: str = "standard"

    def stamp(self) -> dict:
        return self.naming.stamp() | ({"guidance": self.guidance} if self.guidance != "standard" else {})


def options_of(lake: Store) -> Options:
    raw = json.loads(get_if_present(lake, layout.CONFIG_SETTINGS) or b"{}").get("extraction") or {}
    guidance, reuse = raw.get("guidance") or "standard", int(raw.get("reuse_entities") or 0)
    if guidance not in GUIDANCE:
        raise ValueError(f"extraction.guidance is one of {', '.join(GUIDANCE)}, not {guidance!r}")
    if reuse < 0:
        raise ValueError("extraction.reuse_entities is 0 or more")
    return Options(Naming(raw.get("names") or "exact", load_profile(lake).synonyms), reuse,
                   bool(raw.get("link_mentions")), guidance)
