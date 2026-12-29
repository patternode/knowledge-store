"""Run one stage again for chosen documents (docs/design/layers.md).

A rerun is the ordinary sweep of one collection with a request that names a stage and the documents it applies
to, so it takes the same lock, keeps the same records and runs the stages in the same order.

    reparse         parse and split the documents again; extract again only those whose facts could not follow
    extract         extract the documents again, in full, at the active version
    retry_rejected  extract again those whose extraction was rejected
    reproject       build what is served again, with no model call

plan() says what a request would touch and what tokens it would use, with no model call, before anything runs.
"""

from __future__ import annotations

import re

from knowledge_store.extraction import gold_states, mapped_doc_ids
from knowledge_store.extraction.slices.extract import average_usage, own_usage
from knowledge_store.ingestion import bronze_index, silver_index
from knowledge_store.ontology import versions
from knowledge_store.platform_services import Store, withdrawals

STAGES = ("reparse", "extract", "retry_rejected", "reproject")
MAX_DOCUMENTS = 500
DOC_ID = re.compile(r"[0-9a-f]{64}")
HIGH = 1.4   # a full extraction can use this much more than an earlier one: repairs, and an ontology that has grown


def documents(lake: Store, ids) -> list[str]:
    """The ids without repeats, once each is checked to be a document of the collection that is in use."""
    ids = list(dict.fromkeys(ids or []))
    if not ids:
        raise ValueError("name the documents by their ids")
    if len(ids) > MAX_DOCUMENTS:
        raise ValueError(f"a rerun takes at most {MAX_DOCUMENTS} documents")
    bad = [i for i in ids if not isinstance(i, str) or not DOC_ID.fullmatch(i)]
    if bad:
        raise ValueError(f"not a document id: {str(bad[0])[:80]!r}")
    unknown = set(ids) - set(bronze_index(lake))
    if unknown:
        raise ValueError(f"no bronze document {min(unknown)!r}")
    gone = set(ids) & set(withdrawals.ids(lake))
    if gone:
        raise ValueError(f"{min(gone)[:12]} is withdrawn: restore it before running a stage again")
    return ids


def request(lake: Store, stage: str, ids) -> dict:
    if stage not in STAGES:
        raise ValueError(f"stage is one of {', '.join(STAGES)}")
    if stage == "reproject":
        return {"stage": stage, "documents": []}
    return {"stage": stage, "documents": documents(lake, ids)}


def plan(lake: Store, stage: str, ids) -> dict:
    """What the stage would extract for these documents, and the tokens that is likely to use."""
    ids = request(lake, stage, ids)["documents"]
    version, mapped, silver = versions.active_version(lake), mapped_doc_ids(lake), silver_index(lake)[0]
    usable = [d for d in ids if d not in mapped]
    states = gold_states(lake, version) if version else {}
    refined = [d for d in usable if d in silver]
    affected = {"reparse": refined, "extract": refined, "reproject": [],
                "retry_rejected": [d for d in refined if states.get(d) == "rejected"]}[stage] if version else []
    chain = versions.chain(lake, version) if version else []
    average = average_usage(lake, version, sorted(silver)) if affected else {}
    usage, own_n = {"inputTokens": 0, "outputTokens": 0}, 0
    for d in affected:   # a document's own earlier extraction says more than the average of the others
        own = own_usage(lake, chain, d)
        own_n += bool(own)
        for k in usage:
            usage[k] += (own or average).get(k, 0)
    return {"stage": stage, "version": version, "selected": len(ids), "tables": len(ids) - len(usable),
            "extractions": len(affected), "upper_bound": stage == "reparse", "usage": usage,
            "usage_high": {k: round(v * HIGH) for k, v in usage.items()},
            "basis": {"own": own_n, "average": len(affected) - own_n if average else 0,
                      "unknown": 0 if average else len(affected) - own_n}}
