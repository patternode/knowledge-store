"""What gold holds for one ontology version, read from the key listing: which documents were extracted, rejected
or left alone, and which are still waiting. `knowledge-store layers` reports it (docs/design/layers.md).
"""

from __future__ import annotations

import json
import re

from knowledge_store.platform_services import Store, get_if_present, layout

_SCOPE = re.compile(r'core#scope>\s+"([^"]*)"')


def gold_states(lake: Store, version: str) -> dict[str, str]:
    """document -> extracted, rejected or not_selected, at `version`. A document with no record is not listed."""
    prefix = layout.gold_prefix(version)

    def ids(sub: str, ext: str) -> set[str]:
        return {layout.doc_id_from_key(k) for k in lake.list(f"{prefix}/{sub}/") if k.endswith(ext)}
    graphs, rejected, records = ids("graph", ".nq"), ids("rejected", ".json"), ids("extractions", ".json")
    return {d: "extracted" if d in graphs else "rejected" if d in rejected else "not_selected"
            for d in graphs | rejected | records}


def gold_inventory(states: dict[str, str], silver_ids: set[str]) -> dict:
    """Counts for the gold candidate layer: a document in silver with no record at the version is pending."""
    counts = {s: sum(1 for v in states.values() if v == s) for s in ("extracted", "rejected", "not_selected")}
    return {**counts, "pending": len(silver_ids - set(states))}


def gold_record(lake: Store, version: str, doc_id: str) -> dict:
    """The extraction record without the model's result, the rejection if there is one, and the scope the graph carries."""
    def read(key: str):
        body = get_if_present(lake, key)
        return json.loads(body) if body is not None else None
    extraction = read(layout.extraction_key(version, doc_id))
    if extraction:
        extraction = {k: v for k, v in extraction.items() if k != "result"}
    graph = get_if_present(lake, layout.graph_key(version, doc_id))
    found = _SCOPE.search(graph.decode()) if graph is not None else None
    scope = found.group(1) if found else None
    return {"version": version, "extraction": extraction, "rejected": read(layout.rejected_key(version, doc_id)),
            "graph_scope": scope, "has_graph": graph is not None, "has_candidates": lake.exists(layout.candidates_key(version, doc_id))}
