"""The layers of a collection (docs/design/layers.md): what bronze, silver, gold and the served view hold, what
stopped between them, and one document followed from its source to what is served.

It reads each context through its published names, mostly from key listings, and writes nothing.
"""

from __future__ import annotations

from knowledge_store.extraction import gold_inventory, gold_record, gold_states
from knowledge_store.ingestion import (
    bronze_index, bronze_record, bronze_summaries, silver_index, silver_record, skipped_records, stage_inventory)
from knowledge_store.knowledge_graph import served_summary, serving_state
from knowledge_store.ontology import versions
from knowledge_store.platform_services import Store, withdrawals
from knowledge_store.platform_services.slices import run_records

MIN_PREFIX = 12
MAX_STOPPED = 200
HISTORY_RUNS = 5   # the latest runs of each job searched for one document's rows


def chain_states(lake: Store, version: str) -> dict[str, str]:
    """document -> its state at the version. Facts held at a base version are served at this one too."""
    out: dict[str, str] = {}
    for v in reversed(versions.chain(lake, version)):
        for doc_id, state in gold_states(lake, v).items():
            if not (state == "not_selected" and out.get(doc_id) == "extracted"):
                out[doc_id] = state
    return out


def layers(lake: Store) -> dict:
    version = versions.active_version(lake)
    index = bronze_index(lake)
    docs, skipped_ids = silver_index(lake)
    skipped = skipped_records(lake, skipped_ids)
    states = chain_states(lake, version) if version else {}
    gone = set(withdrawals.ids(lake))
    stopped = [{"doc_id": d, "layer": "silver", "status": r.get("status"), "reason": r.get("reason")}
               for d, r in sorted(skipped.items()) if r.get("status") != "mapped"]
    stopped += [{"doc_id": d, "layer": "gold", "status": "rejected",
                 "reason": (gold_record(lake, version, d)["rejected"] or {}).get("error")}
                for d, s in sorted(states.items()) if s == "rejected" and d not in gone]
    names = bronze_summaries(lake, index, [r["doc_id"] for r in stopped[:MAX_STOPPED]])
    return {"version": version, **stage_inventory(index, docs, skipped),
            "gold": gold_inventory(states, docs - gone) if version else None,
            "served": served_summary(lake, version) if version else None,
            "stopped": [{**r, "name": names[r["doc_id"]]["name"]} for r in stopped[:MAX_STOPPED]],
            "stopped_total": len(stopped)}


def find(lake: Store, doc_id: str) -> str:
    """The full id of the one document that starts with doc_id."""
    if len(doc_id) < MIN_PREFIX:
        raise ValueError(f"give at least {MIN_PREFIX} characters of the document id")
    hits = [d for d in bronze_index(lake) if d.startswith(doc_id)]
    if len(hits) != 1:
        raise ValueError(f"{'no document starts' if not hits else 'several documents start'} with {doc_id[:64]!r}")
    return hits[0]


def _history(lake: Store, doc_id: str) -> list[dict]:
    rows = [r for job in run_records.JOBS for run in run_records.run_ids(lake, job)[:HISTORY_RUNS]
            for r in run_records.read_rows(lake, job, run) if r.get("doc_id") == doc_id]
    return sorted(rows, key=lambda r: r.get("at") or "", reverse=True)


def document(lake: Store, doc_id: str) -> dict:
    """One document in every layer, with the runs that touched it."""
    doc_id, version = find(lake, doc_id), versions.active_version(lake)
    held = [v for v in versions.chain(lake, version) if gold_record(lake, v, doc_id)["has_graph"]] if version else []
    return {"doc_id": doc_id, "bronze": bronze_record(lake, doc_id, bronze_index(lake)[doc_id]),
            "silver": silver_record(lake, doc_id), "gold": gold_record(lake, version, doc_id) if version else None,
            "facts_held_at": held, "served": serving_state(lake, version, doc_id) if version else None,
            "withdrawn": withdrawals.ids(lake).get(doc_id), "history": _history(lake, doc_id)}
