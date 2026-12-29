"""What is served at one ontology version, and whether each document's facts reach it: read from the index
summary, never from the graphs. `knowledge-store layers` reports it (docs/design/layers.md).
"""

from __future__ import annotations

import json

from knowledge_store.platform_services import Store, get_if_present, layout, withdrawals

COUNTS = ("documents", "entities", "facts", "passages")


def behind(lake: Store, summary: dict) -> bool:
    """Whether documents were withdrawn or restored since the projection was built."""
    return summary.get("withdrawn") != withdrawals.digest(lake)


def served_summary(lake: Store, version: str) -> dict:
    """The projection of `version`: whether it is built, what it holds and whether it is still current."""
    body = get_if_present(lake, layout.index_key(version, "summary"))
    gone = len(withdrawals.ids(lake))
    if body is None:
        return {"built": False, "version": version, "withdrawn": gone}
    s = json.loads(body)
    counts = s.get("counts") or {}
    return {"built": True, "version": version, **{k: counts.get(k) for k in COUNTS}, "built_at": s.get("built_at"),
            "withdrawn": gone, "stale": behind(lake, s)}


def projected_documents(lake: Store, version: str) -> list[str]:
    """The documents the projection of `version` holds, which is what is served."""
    body = get_if_present(lake, layout.index_key(version, "docs"))
    return sorted(json.loads(body)) if body is not None else []


def serving_state(lake: Store, version: str, doc_id: str) -> dict:
    """Whether one document is served, and why not when it is not."""
    gone, held = withdrawals.ids(lake).get(doc_id), doc_id in projected_documents(lake, version)
    if gone:
        why = f"withdrawn by {gone.get('by')}: {gone.get('reason')}"
        return ({"state": "leaving", "reason": f"{why}; the next run stops serving it"} if held
                else {"state": "withdrawn", "reason": why})
    if held:
        return {"state": "served", "reason": ""}
    if not lake.exists(layout.index_key(version, "summary")):
        return {"state": "not_built", "reason": "the graph for this version is not built yet"}
    return {"state": "not_served", "reason": "no facts of this document are in what is served"}
