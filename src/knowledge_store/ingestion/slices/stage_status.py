"""What bronze and silver hold, read from the key listing so that a view of a large collection does not read
every object. `knowledge-store layers` reports it (docs/design/layers.md); nothing here changes the lake.
"""

from __future__ import annotations

import json
from collections import Counter

from knowledge_store.kernel.parallel import fan_out
from knowledge_store.platform_services import Store, get_if_present, layout

PREVIEW_CHARS = 600


def bronze_index(lake: Store) -> dict[str, list[str]]:
    """doc_id -> the sources that hold the object, from the keys alone."""
    out: dict[str, list[str]] = {}
    for key in lake.list(layout.BRONZE + "/"):
        if key.startswith(layout.SEEN + "/") or not key.endswith("/meta.json"):
            continue
        parts = key.split("/")  # bronze/<source>/<hh>/<sha256>/meta.json
        if len(parts) == 5:
            out.setdefault(parts[3], []).append(parts[1])
    return out


def silver_index(lake: Store) -> tuple[set[str], set[str]]:
    """The documents that were refined, and the ones recorded as skipped."""
    docs = {layout.doc_id_from_key(k) for k in lake.list(layout.SILVER_DOCS + "/") if k.endswith(".json")}
    skipped = {layout.doc_id_from_key(k) for k in lake.list(layout.SILVER_SKIPPED + "/") if k.endswith(".json")}
    return docs, skipped


def skipped_records(lake: Store, doc_ids) -> dict[str, dict]:
    """Why each of these bronze objects has no silver document."""
    def read(d):
        body = get_if_present(lake, layout.skipped_key(d))
        return json.loads(body) if body is not None else None
    docs = list(doc_ids)
    return {d: r for d, r in zip(docs, fan_out(read, docs)) if r is not None}


def stage_inventory(index: dict[str, list[str]], docs: set[str], skipped: dict[str, dict]) -> dict:
    """Counts for the bronze and silver layers."""
    by_source = Counter(s for sources in index.values() for s in sources)
    reasons = Counter(r.get("status", "") for r in skipped.values())
    return {"bronze": {"objects": len(index), "sources": dict(sorted(by_source.items()))},
            "silver": {"documents": len(docs), "skipped": len(skipped), "skipped_by_status": dict(sorted(reasons.items())),
                       "unrefined": len(set(index) - docs - set(skipped))}}


def _effective_scope(metas: list[dict]) -> str:
    """The most restrictive scope any source gives the same bytes."""
    scopes = [m.get("scope", "public") for m in metas]
    return next((s for s in scopes if s != "public"), "public")


def bronze_summaries(lake: Store, index: dict[str, list[str]], doc_ids) -> dict[str, dict]:
    """The name, sources and scope of these documents, reading only their bronze metadata."""
    def read(d):
        metas = [json.loads(lake.get(layout.bronze_meta_key(s, d))) for s in index.get(d, ())]  # the index came from listing these keys
        first = metas[0] if metas else {}
        return {"name": first.get("name") or d[:12], "sources": sorted({m.get("source") or "" for m in metas}),
                "scope": _effective_scope(metas)}
    docs = list(doc_ids)
    return dict(zip(docs, fan_out(read, docs)))


def bronze_record(lake: Store, doc_id: str, sources: list[str]) -> dict:
    """The bronze metadata for each source that holds the object, and the scope that applies."""
    bodies = fan_out(lambda s: get_if_present(lake, layout.bronze_meta_key(s, doc_id)), sources)
    metas = [json.loads(b) for b in bodies if b is not None]
    return {"metas": metas, "scope": _effective_scope(metas)}


def silver_record(lake: Store, doc_id: str) -> dict:
    """The refined document without its full text, or the record of why there is none."""
    doc = None
    body = get_if_present(lake, layout.doc_key(doc_id))
    if body is not None:
        full = json.loads(body)
        text = full.pop("text", "") or ""
        doc = {**full, "text_preview": text[:PREVIEW_CHARS], "text_truncated": len(text) > PREVIEW_CHARS}
    return {"document": doc, "skipped": skipped_records(lake, [doc_id]).get(doc_id)}
