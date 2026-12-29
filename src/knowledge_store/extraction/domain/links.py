"""Which passages to link to which entities by name: the choice behind the link step.

An entity is linked to the passages whose text names it that no fact of its own cites. The matching rule is
kernel/mentions.py. An entity named in more passages than max_passages is too common to
say anything ("Customer") and gets none. Of the rest, a passage no fact cites comes first, then the one that names
the entity most often. A public caller sees only passages of public documents, so up to per_entity of those are
kept beside the best overall.

Pure: no I/O and no environment. The limits are arguments.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from knowledge_store.kernel.mentions import Names, named_in, tokens


def plan_links(entities: Iterable[dict], passages: Iterable[dict], cited_anywhere: set[str], *,
               max_passages: int, per_entity: int) -> dict:
    """entities: {"id", "links", "names": [(name, public)], "cited": passage ids it already cites}.
    passages: {"id", "doc", "seq", "scope", "text"}, read once. cited_anywhere: passages some fact cites.
    Returns {"links": entity id -> [{"id", "doc", "scope"}] best first, "generic": entities left out as too common,
    "passages": passages linked, "uncited": of those, passages no fact cites}."""
    rows, cited = [], {}
    for e in entities:
        rows.append((e["id"], e["links"], e["names"]))
        cited[e["id"]] = set(e["cited"])
    names = Names(rows)
    hits: dict[str, list[tuple]] = defaultdict(list)
    for p in passages:
        for eid, count in named_in(names, tokens(p["text"]), public_only=p["scope"] == "public"):
            hits[eid].append((p["id"] in cited_anywhere, -count, p["doc"], p["seq"], p["id"], p["scope"]))
    links, generic, reached = {}, 0, set()
    for eid, found in hits.items():
        if len(found) > max_passages:
            generic += 1
            continue
        others = sorted(h for h in found if h[4] not in cited[eid])
        if not others or per_entity <= 0:
            continue
        public = [h for h in others if h[5] == "public"]
        keep = sorted(dict.fromkeys(others[:per_entity] + public[:per_entity]))
        links[eid] = [{"id": h[4], "doc": h[2], "scope": h[5]} for h in keep]
        reached.update(h[4] for h in keep)
    return {"links": links, "generic": generic, "passages": len(reached), "uncited": len(reached - cited_anywhere)}
