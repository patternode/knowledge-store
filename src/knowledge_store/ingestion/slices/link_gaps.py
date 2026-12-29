"""Link gaps: the documents that others link to and the collection does not hold.

It reads the links recorded in silver, so the collection needs a link pattern (domain/reading.py). The most linked
missing document is the next one worth adding.
"""

from __future__ import annotations

from knowledge_store.ingestion.slices.refine import load_doc, reading_of, silver_doc_ids
from knowledge_store.kernel.parallel import fan_out
from knowledge_store.platform_services import Store

SAMPLE = 5  # how many linking documents a row names


def link_gaps(lake: Store) -> list[dict]:
    """[{"id", "text", "linked_from", "links", "from"}], most linked from first. linked_from counts documents and links
    counts links. A document is held when its identifier, or its file name without the extension, is the one linked to."""
    key = reading_of(lake).id_field.lower()
    docs = fan_out(lambda d: load_doc(lake, d), silver_doc_ids(lake))

    def names(doc: dict) -> list[str]:
        own = ((doc.get("metadata") or {}).get("front_matter") or {}).get(key)
        return [n for n in (own, (doc.get("name") or "").rsplit(".", 1)[0]) if n]
    held = {n.casefold() for doc in docs for n in names(doc)}
    missing: dict[str, dict] = {}
    for doc in docs:
        for link in (doc.get("metadata") or {}).get("links") or []:
            if link["id"].casefold() in held:
                continue
            row = missing.setdefault(link["id"].casefold(), {"id": link["id"], "text": link["text"], "linked_from": 0,
                                                             "links": 0, "from": []})
            row["linked_from"] += 1
            row["links"] += link["count"]
            if len(row["from"]) < SAMPLE:
                row["from"].append((names(doc) or [doc["doc_id"][:12]])[0])
    return sorted(missing.values(), key=lambda r: (-r["linked_from"], r["id"]))
